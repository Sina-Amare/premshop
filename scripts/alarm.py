#!/usr/bin/env python3
"""Look at what makes the shop quietly dead, and tell a monitor outside the server.

    python3 scripts/alarm.py

Root's crontab runs it every five minutes. It asks whether

- every container runs, and none keeps ending and being started again;
- the workers do their work, email leaves and SMS credit is left, by the panel's own facts;
- the last backup that left the server is younger than two hours;
- the disk is at most 80% full, and a tenth of the memory is free;
- a time server has set the clock, by which the shop cancels and deletes;
- the shop and the panel answer at their own addresses, over a certificate that browsers take and
  that lasts another two weeks.

HEARTBEAT_URL in the environment file is the address of one check at healthchecks.io, or of
anything that takes the same calls. It gets "all is well", or at <address>/fail each fault in
plain words, without a customer, an address of the site or the panel's path. The monitor raises the
alarm at a fault and also at silence, so a server that died is noticed too: give the check a
period of 5 minutes and a grace time of 15. While the line is blank nobody is told, and the
faults are only printed.

With HTTPS_PROXY in the file the message goes through that proxy. The shop is asked directly.
When a fault can't be told that way, a text message goes to ALARM_PHONE through SMS.ir, which is
in Iran and reached directly: one in six hours.
A fault is told when it is still there a minute later: a deploy replaces the containers.
"""

from __future__ import annotations

import argparse
import datetime
import http.client
import json
import os
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from offsite import from_the_future, record_of, taken_at

from deploy import COMPOSE_FILE, STORES, WORKERS, Compose, read_state, setting

SERVICES = ("web", *WORKERS, *STORES, "nginx")
MEMINFO = Path("/proc/meminfo")
# systemd-timesyncd's own folder; it holds a file `synchronized` from the first answer on.
TIMESYNC = Path("/run/systemd/timesync")
# Seconds for a command of Docker's, and for an answer from the network. A daemon that hangs
# answers nothing, ever.
DOCKER_WAIT, WAIT = 60, 10
NO_ANSWER = (OSError, http.client.HTTPException)
RESTARTED_LATELY = datetime.timedelta(minutes=10)
OLDEST_COPY = datetime.timedelta(hours=2)
FULLEST_DISK, LEAST_MEMORY = 80, 0.1
CERTIFICATE_DAYS = 14
SMS_IR = "https://api.sms.ir/v1/send/bulk"
TEXT_AGAIN = datetime.timedelta(hours=6)
# What `manage.py check_automatic_work` names.
STOPPED = {
    "worker": "the worker does nothing: order messages and the end of unpaid orders wait",
    "unpaid-orders": "unpaid orders are no longer cancelled",
    "supplier-worker": "the supplier worker does nothing: the suppliers' lists grow old",
    "sms-credit": "the credit at SMS.ir is low or gone: without it no new customer can sign in",
    "sms-refused": "SMS.ir refused the last three codes: nobody can sign in by SMS",
    "mail": "no email leaves: the mail server has refused or not answered for over an hour",
}


def say(message: str) -> None:
    print(f"alarm: {message}", flush=True)


def read_environment(path: str | Path) -> dict[str, str]:
    """The environment file as Compose reads it."""
    found = {}
    for line in Path(path).read_text("utf-8").splitlines():
        name, equals, value = line.strip().partition("=")
        if equals and not name.startswith("#"):
            value = value.strip()
            quoted = value[:1] in ("'", '"') and value.endswith(value[0]) and len(value) > 1
            found[name.strip()] = value[1:-1] if quoted else value.partition(" #")[0].rstrip()
    return found


class Server(Compose):
    def __init__(self, options: argparse.Namespace, run: Callable) -> None:
        super().__init__(options.env_file, run)
        self.state_file = options.state_file
        self.environment = read_environment(options.env_file)

    def output(self, *args: str) -> str:
        """What a command of Compose prints, without its errors, which may quote a value."""
        image = read_state(self.state_file).get("current") or "premshop"
        quiet = {"capture_output": True, "text": True, "timeout": DOCKER_WAIT}
        return self.compose(image, *args, **quiet).stdout


def containers(server: Server) -> list[str]:
    if not read_state(server.state_file).get("current"):
        return ["no image is recorded as running: the shop was never deployed, or a restore waits"]
    listed = server.output("ps", "--all", "--quiet").split()
    inspect = ["docker", "inspect", *listed]
    # One that a deploy removed since is missing here, and its service with it.
    answer = server.run(
        inspect, check=False, capture_output=True, text=True, timeout=DOCKER_WAIT
    ).stdout
    found = {}
    for one in json.loads(answer or "[]"):
        labels = one["Config"]["Labels"]
        if labels.get("com.docker.compose.oneoff") != "True":
            found[labels["com.docker.compose.service"]] = one
    faults = []
    now = datetime.datetime.now(datetime.UTC)
    for service in SERVICES:
        state = found.get(service, {}).get("State", {})
        if state.get("Status") != "running":
            faults.append(f"{service} is not running")
            continue
        # To the second: Docker writes nine digits after it.
        started = datetime.datetime.fromisoformat(f"{state['StartedAt'][:19]}+00:00")
        times = found[service]["RestartCount"]
        if times > 1 and now - started < RESTARTED_LATELY:
            faults.append(f"{service} keeps ending: Docker has started it again {times} times")
        elif state.get("Health", {}).get("Status") == "unhealthy":
            faults.append(f"{service} runs but does not answer")
    return faults


def automatic_work(server: Server) -> list[str]:
    # Docker leaves a command running when nobody waits for it any more, so this one ends itself.
    ends = ["timeout", str(DOCKER_WAIT - 10)]
    asked = ["exec", "-T", "web", *ends, "python", "manage.py", "check_automatic_work"]
    stopped = server.output(*asked).split()
    return [said for name, said in STOPPED.items() if name in stopped]


def last_copy(server: Server) -> list[str]:
    if not server.environment.get("OFFSITE_REPOSITORY"):
        return []
    try:
        copied = record_of(server.state_file).read_text("utf-8")
    except FileNotFoundError:
        return ["no backup has left the server yet"]
    if from_the_future(copied):
        return ["the last backup that left the server is dated in the future: the clock was ahead"]
    age = datetime.datetime.now(datetime.UTC) - taken_at(copied)
    if age <= OLDEST_COPY:
        return []
    hours = age // datetime.timedelta(hours=1)
    return [f"the last backup that left the server is {hours} hours old"]


def disk(server: Server) -> list[str]:
    # shortcut: the disk of this checkout, the server's only one; ask Docker once it has its own.
    usage = shutil.disk_usage(COMPOSE_FILE)
    # As `df` counts: what only root may still write is not free.
    full = 100 * usage.used / (usage.used + usage.free)
    return [f"the disk is {full:.0f}% full"] if full > FULLEST_DISK else []


def memory(server: Server) -> list[str]:
    lines = [line.split() for line in MEMINFO.read_text("ascii").splitlines()]
    kilobytes = {words[0]: int(words[1]) for words in lines if len(words) > 1}
    free = kilobytes["MemAvailable:"]
    if free >= LEAST_MEMORY * kilobytes["MemTotal:"]:
        return []
    return [f"only {free // 1024} MB of memory is left"]


def clock(server: Server) -> list[str]:
    if not TIMESYNC.is_dir() or (TIMESYNC / "synchronized").exists():
        return []
    return ["no time server has set the clock since the last start"]


def address(name: str, url: str, *paths: str) -> list[str]:
    """Asked by its name, so DNS, the certificate and nginx all have to be right."""
    asked = urlsplit(url)
    port = asked.port or int(os.environ.get("PREMSHOP_HTTPS_PORT") or 443)
    for path in paths:
        connection = http.client.HTTPSConnection(asked.hostname or "", port, timeout=WAIT)
        try:
            connection.request("GET", path)
            ends = ssl.cert_time_to_seconds(connection.sock.getpeercert()["notAfter"])
            status = connection.getresponse().status
        except ssl.SSLCertVerificationError:
            return [f"browsers refuse the certificate of {name}"]
        except NO_ANSWER:
            return [f"{name} does not answer"]
        finally:
            connection.close()
        if status != 200:
            return [f"{name} answers {status}"]
    days = int((ends - time.time()) // 86400)
    return [f"the certificate of {name} ends in {days} days"] if days < CERTIFICATE_DAYS else []


def shop(server: Server) -> list[str]:
    # /healthz asks only the database and Redis.
    return address("the shop", server.environment["SITE_URL"], "/healthz", "/")


def panel(server: Server) -> list[str]:
    return address("the panel", server.environment["PANEL_URL"], "/healthz")


LOOKS: dict[str, Callable[[Server], list[str]]] = {
    "the containers": containers,
    "the automatic work": automatic_work,
    "the copy off the server": last_copy,
    "the disk": disk,
    "the memory": memory,
    "the clock": clock,
    "the shop": shop,
    "the panel": panel,
}


def look(server: Server) -> list[str]:
    faults = []
    for name, ask in LOOKS.items():
        try:
            faults += ask(server)
        except Exception as error:  # noqa: BLE001 - one that fails hides none of the others
            # Its text may name an address or quote a value.
            faults.append(f"{name} could not be looked at ({type(error).__name__})")
    return faults


def tell(server: Server, faults: list[str], text: str) -> bool:
    url = server.environment.get("HEARTBEAT_URL")
    if not url:
        say("HEARTBEAT_URL is blank: nobody outside the server is told")
        return True
    proxy = server.environment.get("HTTPS_PROXY")
    relay = urllib.request.ProxyHandler({"https": proxy} if proxy else {})
    opener = urllib.request.build_opener(relay)
    where = url.rstrip("/") + ("/fail" if faults else "")
    for attempt in range(3):
        if attempt:
            time.sleep(5)
        try:
            with opener.open(where, data=text.encode(), timeout=WAIT):
                return True
        except NO_ANSWER as error:
            lost = f"{type(error).__name__}: {error}"
    say(f"the monitor was not told ({lost})")
    return False


def text(server: Server, faults: list[str]) -> None:
    """The second road, for when the relay or the world outside is cut off."""
    names = ("ALARM_PHONE", "SMS_IR_API_KEY", "SMS_IR_LINE_NUMBER")
    phone, key, line = (server.environment.get(name) for name in names)
    last = Path(server.state_file).with_name("alarm-texted")
    # A time in the future is a clock that was ahead, and holds nothing back.
    lately = last.exists() and 0 <= time.time() - last.stat().st_mtime < TEXT_AGAIN.total_seconds()
    if not (phone and key and line) or lately:
        return
    said = f"PremShop: {'; '.join(faults)}"[:300]
    body = {"lineNumber": int(line), "messageText": said, "mobiles": [phone]}
    headers = {"X-API-KEY": key, "Content-Type": "application/json"}
    asked = urllib.request.Request(SMS_IR, json.dumps(body).encode(), headers)  # noqa: S310
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # Each one costs money. The mark comes first and goes only when none can have left: a lost
    # answer must not send another every five minutes.
    last.touch()
    try:
        with direct.open(asked, timeout=WAIT) as answer:
            refused = json.load(answer)["status"] != 1
        said = "SMS.ir refused the text message" if refused else "a text message went out"
    except (*NO_ANSWER, ValueError, TypeError, KeyError) as error:
        # urllib's own error is from before the answer: no connection, or a refusal with a number.
        refused = isinstance(error, urllib.error.URLError) and getattr(error, "code", 0) < 500
        said = f"the text message may not have left ({type(error).__name__})"
    if refused:
        last.unlink()
    say(said)


def main(argv: list[str] | None = None, run: Callable = subprocess.run) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    setting(parser, "--env-file", "PREMSHOP_ENV_FILE", "the environment file with the secrets")
    setting(parser, "--state-file", "PREMSHOP_STATE_FILE", "the record of the image running")
    server = Server(parser.parse_args(argv), run)
    faults = look(server)
    if faults:
        time.sleep(60)
        faults = look(server)
    lines = faults or ["all is well"]
    if not server.environment.get("OFFSITE_REPOSITORY"):
        lines = [*lines, "no copy leaves the server: OFFSITE_REPOSITORY is blank"]
    for line in lines:
        say(line)
    told = tell(server, faults, "\n".join(lines))
    if faults and not told:
        text(server, faults)
    return 0 if told and not faults else 1


if __name__ == "__main__":
    sys.exit(main())
