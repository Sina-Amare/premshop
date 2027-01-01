"""`scripts/alarm.py`: each fault, the words it goes out in, and what never goes out.

Docker is a stand-in. The shop's address and the monitor are real servers on this machine, so
certificates, refused connections and the proxy are what Python really meets.
"""

from __future__ import annotations

import datetime
import http.server
import importlib.util
import json
import os
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.conf import settings

SCRIPTS = Path(settings.BASE_DIR) / "scripts"
IMAGE = "premshop:aaaa111"
NOW = datetime.datetime.now(datetime.UTC)


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# alarm.py finds both beside itself, as Python does for a script.
_module("deploy")
_module("offsite")
alarm = _module("alarm")


class Docker:
    def __init__(self):
        self.containers = {
            name: {
                "RestartCount": 0,
                "State": {"Status": "running", "StartedAt": "2026-12-01T00:00:00.123456789Z"},
                "Config": {"Labels": {"com.docker.compose.service": name}},
            }
            for name in ("web", "worker", "supplier-worker", "db", "redis", "nginx")
        }
        self.stopped_work, self.exec_code = "", 0
        self.hangs = False

    def run(self, args, *, timeout, check=False, env=None, **kwargs):
        if self.hangs:
            raise subprocess.TimeoutExpired(args, timeout)
        code, output = 0, ""
        if "ps" in args:
            output = "\n".join(self.containers)
        elif args[:2] == ["docker", "inspect"]:
            output = json.dumps([self.containers[name] for name in args[2:]])
        elif args[-2:] == ["manage.py", "check_automatic_work"]:
            self.asked = args
            code, output = self.exec_code, self.stopped_work
        if check and code:
            raise subprocess.CalledProcessError(code, args)
        return subprocess.CompletedProcess(args, code, stdout=output, stderr="")


def certificate(folder: Path, days: float) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - datetime.timedelta(days=60))
        .not_valid_after(NOW + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = folder / f"tls-{days}.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + made.public_bytes(serialization.Encoding.PEM)
    )
    return path


@pytest.fixture
def serve():
    """Starts a server that writes down each request and answers with the status of its path."""
    started = []

    def start(statuses=None, tls: Path | None = None):
        asked: list[tuple[str, str]] = []
        statuses = statuses if statuses is not None else {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                asked.append((f"{self.command} {self.path}", body.decode()))
                self.send_response(statuses.get(self.path, 200))
                self.send_header("Content-Length", "0")
                self.end_headers()

            do_GET = do_POST = do_CONNECT = answer  # noqa: N815

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(tls)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        started.append(server)
        return SimpleNamespace(port=server.server_port, asked=asked, statuses=statuses)

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


@pytest.fixture
def server(tmp_path, monkeypatch, serve):
    """A shop where all is well, and the monitor that hears of it."""
    good = certificate(tmp_path, 60)
    monkeypatch.setenv("SSL_CERT_FILE", str(good))
    monkeypatch.setattr(alarm.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(
        alarm.shutil, "disk_usage", lambda path: SimpleNamespace(used=50, free=50, total=100)
    )
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:  4000000 kB\nMemFree:  100000 kB\nMemAvailable:  2000000 kB\n")
    monkeypatch.setattr(alarm, "MEMINFO", meminfo)
    timesync = tmp_path / "timesync"
    timesync.mkdir()
    (timesync / "synchronized").touch()
    monkeypatch.setattr(alarm, "TIMESYNC", timesync)
    state = tmp_path / "deploy.json"
    state.write_text(json.dumps({"current": IMAGE, "previous": None}))
    copied = NOW - datetime.timedelta(minutes=70)
    (tmp_path / "deploy.offsite").write_text(copied.strftime("premshop-%Y%m%dT%H%M%SZ.dump"))
    shop, panel, monitor = serve(tls=good), serve(tls=good), serve()
    env_file = tmp_path / "premshop.env"
    values = {
        "SITE_URL": f"https://localhost:{shop.port}",
        "PANEL_URL": f"https://localhost:{panel.port}",
        "ADMIN_PATH": "hidden-panel/",
        "OFFSITE_REPOSITORY": "s3:https://storage.example/copies",
        "HEARTBEAT_URL": f"http://127.0.0.1:{monitor.port}/ping/check",
    }
    this = SimpleNamespace(
        docker=Docker(), shop=shop, panel=panel, monitor=monitor, values=values, folder=tmp_path
    )

    def run(**changes):
        lines = {**values, **changes}
        env_file.write_text("".join(f"{name}={value}\n" for name, value in lines.items()))
        monitor.asked.clear()
        options = ["--env-file", str(env_file), "--state-file", str(state)]
        return alarm.main(options, run=this.docker.run)

    this.run = run
    return this


def heard(server) -> str:
    [(request, body)] = server.monitor.asked
    assert request == "POST /ping/check/fail"
    return body


def test_all_is_well_goes_out_when_all_is_well(server):
    assert server.run() == 0
    assert server.monitor.asked == [("POST /ping/check", "all is well")]
    # /healthz asks the database and Redis alone, so the shop's first page is asked too.
    assert [request for request, _ in server.shop.asked] == ["GET /healthz", "GET /"]
    assert [request for request, _ in server.panel.asked] == ["GET /healthz"]


@pytest.mark.parametrize("status", ["exited", "restarting", "created", "paused"])
def test_a_container_that_does_not_run_is_named(server, status):
    server.docker.containers["worker"]["State"]["Status"] = status
    assert server.run() == 1
    assert heard(server) == "worker is not running"


def test_a_container_that_is_gone_is_named(server):
    del server.docker.containers["redis"]
    server.run()
    assert heard(server) == "redis is not running"


def test_a_container_of_one_command_is_no_service(server):
    """`docker compose run` leaves one behind when it is cut off."""
    server.docker.containers["left"] = {
        "RestartCount": 0,
        "State": {"Status": "exited", "StartedAt": "2026-12-01T00:00:00Z"},
        "Config": {
            "Labels": {"com.docker.compose.service": "web", "com.docker.compose.oneoff": "True"}
        },
    }
    assert server.run() == 0


def test_a_container_that_keeps_ending_is_named_though_it_runs_this_moment(server):
    web = server.docker.containers["web"]
    web["RestartCount"] = 7
    # Once, long ago: it has run well since.
    assert server.run() == 0
    web["State"]["StartedAt"] = (NOW - datetime.timedelta(minutes=2)).strftime(
        "%Y-%m-%dT%H:%M:%S.123456789Z"
    )
    server.run()
    assert heard(server) == "web keeps ending: Docker has started it again 7 times"
    # One end that Docker made good is no dead shop.
    web["RestartCount"] = 1
    assert server.run() == 0


def test_a_database_that_docker_finds_unhealthy_is_named(server):
    server.docker.containers["db"]["State"]["Health"] = {"Status": "unhealthy"}
    server.run()
    assert heard(server) == "db runs but does not answer"


@pytest.mark.parametrize(
    ("named", "said"),
    [
        ("worker\nsupplier-worker\n", ["order messages", "the suppliers' lists"]),
        ("unpaid-orders\n", ["unpaid orders are no longer cancelled"]),
        ("sms-credit\nmail\n", ["SMS.ir", "no email"]),
    ],
)
def test_work_that_the_panel_calls_stopped_goes_out(server, named, said):
    server.docker.stopped_work = named
    server.run()
    lines = heard(server).splitlines()
    assert len(lines) == len(said)
    assert all(words in line for words, line in zip(said, lines, strict=True))


def test_a_shop_that_cannot_say_whether_it_works_is_a_fault(server):
    server.docker.exec_code = 1
    server.run()
    assert heard(server) == "the automatic work could not be looked at (CalledProcessError)"


def test_a_question_that_the_shop_never_answers_ends_inside_its_container(server):
    """Giving up on `docker exec` leaves the command running, and the next one comes in minutes."""
    server.run()
    ends = server.docker.asked[server.docker.asked.index("web") + 1 :]
    assert ends[0] == "timeout" and int(ends[1]) < alarm.DOCKER_WAIT


def test_a_docker_that_hangs_is_a_fault_and_holds_up_nothing_else(server):
    server.docker.hangs = True
    server.shop.statuses["/healthz"] = 503
    server.run()
    assert heard(server).splitlines() == [
        "the containers could not be looked at (TimeoutExpired)",
        "the automatic work could not be looked at (TimeoutExpired)",
        "the shop answers 503",
    ]


def test_a_copy_off_the_server_counts_from_the_time_of_its_backup(server):
    record = server.folder / "deploy.offsite"
    taken = NOW - datetime.timedelta(hours=5, minutes=1)
    record.write_text(taken.strftime("premshop-%Y%m%dT%H%M%SZ.dump"))
    server.run()
    assert heard(server) == "the last backup that left the server is 5 hours old"
    # The clock was ahead and has been set right: every later backup counts as older than this one.
    ahead = NOW + datetime.timedelta(days=400)
    record.write_text(ahead.strftime("premshop-%Y%m%dT%H%M%SZ.dump"))
    server.run()
    assert "is dated in the future" in heard(server)
    record.unlink()
    server.run()
    assert heard(server) == "no backup has left the server yet"


def test_a_shop_without_a_storage_says_that_no_copy_leaves(server, capsys):
    (server.folder / "deploy.offsite").unlink()
    assert server.run(OFFSITE_REPOSITORY="") == 0
    said = "no copy leaves the server: OFFSITE_REPOSITORY is blank"
    assert server.monitor.asked == [("POST /ping/check", f"all is well\n{said}")]
    assert said in capsys.readouterr().out


def test_a_disk_that_fills_up_is_a_fault_before_it_is_full(server, monkeypatch):
    def disk(used):
        usage = SimpleNamespace(used=used, free=100 - used, total=110)
        monkeypatch.setattr(alarm.shutil, "disk_usage", lambda path: usage)

    disk(80)
    assert server.run() == 0
    disk(83)
    server.run()
    assert heard(server) == "the disk is 83% full"


def test_memory_that_runs_out_is_a_fault(server):
    alarm.MEMINFO.write_text("MemTotal:  4000000 kB\nMemAvailable:  300000 kB\n")
    server.run()
    assert heard(server) == "only 292 MB of memory is left"


def test_a_clock_that_no_time_server_has_set_is_a_fault(server):
    (alarm.TIMESYNC / "synchronized").unlink()
    server.run()
    assert heard(server) == "no time server has set the clock since the last start"
    # A machine that keeps its clock in another way has no such folder.
    alarm.TIMESYNC.rmdir()
    assert server.run() == 0


@pytest.mark.parametrize(
    ("side", "path", "said"),
    [
        ("shop", "/healthz", "the shop answers 503"),
        ("shop", "/", "the shop answers 503"),
        ("panel", "/healthz", "the panel answers 503"),
    ],
)
def test_an_address_that_answers_with_an_error_is_a_fault(server, side, path, said):
    getattr(server, side).statuses[path] = 503
    server.run()
    assert heard(server) == said


def test_a_certificate_is_a_fault_two_weeks_before_its_end(server, serve, monkeypatch):
    soon = certificate(server.folder, 13.5)
    monkeypatch.setenv("SSL_CERT_FILE", str(soon))
    old = serve(tls=soon)
    url = f"https://localhost:{old.port}"
    server.run(SITE_URL=url, PANEL_URL=url)
    assert heard(server).splitlines() == [
        "the certificate of the shop ends in 13 days",
        "the certificate of the panel ends in 13 days",
    ]


def test_a_certificate_that_a_browser_refuses_is_a_fault(server, serve, monkeypatch):
    ended = certificate(server.folder, -1)
    monkeypatch.setenv("SSL_CERT_FILE", str(ended))
    old = serve(tls=ended)
    server.run(SITE_URL=f"https://localhost:{old.port}", PANEL_URL=f"https://127.0.0.1:{old.port}")
    assert heard(server).splitlines() == [
        "browsers refuse the certificate of the shop",
        "browsers refuse the certificate of the panel",
    ]


def test_what_goes_out_names_neither_address_nor_the_panels_path(server, serve):
    """Every fault at once, with the panel at an address that answers nothing."""
    server.docker.hangs = True
    server.run(SITE_URL="https://shop.invalid", PANEL_URL="https://hidden-name.invalid")
    said = heard(server)
    assert "the panel does not answer" in said and "the shop does not answer" in said
    for private in ("invalid", "hidden", "storage.example", "premshop"):
        assert private not in said


def test_a_fault_that_passes_within_a_minute_is_not_told(server, monkeypatch):
    """A deploy replaces the containers, and a lost packet is no outage."""
    waited = []

    def wait(seconds):
        waited.append(seconds)
        server.docker.containers["web"]["State"]["Status"] = "running"

    monkeypatch.setattr(alarm.time, "sleep", wait)
    server.docker.containers["web"]["State"]["Status"] = "exited"
    assert server.run() == 0
    assert waited == [60]
    assert server.monitor.asked == [("POST /ping/check", "all is well")]


def test_without_an_address_nobody_is_told_and_it_says_so(server, capsys):
    server.docker.containers["web"]["State"]["Status"] = "exited"
    assert server.run(HEARTBEAT_URL="") == 1
    printed = capsys.readouterr().out
    assert "web is not running" in printed and "HEARTBEAT_URL is blank" in printed


def test_a_message_that_is_lost_is_sent_again_and_then_fails_aloud(server, capsys):
    server.monitor.statuses["/ping/check"] = 502
    assert server.run() == 1
    assert len(server.monitor.asked) == 3
    assert "the monitor was not told" in capsys.readouterr().out


def test_the_monitor_is_reached_through_the_relay_and_the_shop_is_not(server, serve):
    relay = serve(statuses={"monitor.example:443": 502})
    proxy = f"http://127.0.0.1:{relay.port}"
    assert server.run(HEARTBEAT_URL="https://monitor.example/ping", HTTPS_PROXY=proxy) == 1
    assert {request for request, _ in relay.asked} == {"CONNECT monitor.example:443"}
    assert server.shop.asked


@pytest.fixture
def phone(server, serve, monkeypatch):
    """SMS.ir, and a monitor that can't be told. The proxy is down: no text goes through it."""
    sms = serve()
    monkeypatch.setattr(alarm, "SMS_IR", f"http://127.0.0.1:{sms.port}/v1/send/bulk")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setattr(alarm.json, "load", lambda answer: sms.says)
    sms.says = {"status": 1}
    sms.settings = {
        "ALARM_PHONE": "09120000000",
        "SMS_IR_API_KEY": "k",
        "SMS_IR_LINE_NUMBER": "3000",
    }
    server.monitor.statuses.update({"/ping/check": 502, "/ping/check/fail": 502})
    return sms


def test_a_fault_that_the_monitor_cannot_hear_goes_out_as_one_text_message(server, phone):
    server.run(**phone.settings)
    assert phone.asked == []  # all is well: the monitor's own silence says the rest

    server.docker.containers["web"]["State"]["Status"] = "exited"
    server.run()
    assert phone.asked == []  # no phone is set

    for _ in range(3):
        server.run(**phone.settings)
    [(request, body)] = phone.asked
    assert request == "POST /v1/send/bulk"
    assert json.loads(body) == {
        "lineNumber": 3000,
        "messageText": "PremShop: web is not running",
        "mobiles": ["09120000000"],
    }

    mark = server.folder / "alarm-texted"
    for hours, sent in ((-7, 2), (300, 3)):  # long ago, and a clock that was ahead
        then = (NOW + datetime.timedelta(hours=hours)).timestamp()
        os.utime(mark, (then, then))
        server.run(**phone.settings)
        assert len(phone.asked) == sent

    mark.unlink()
    server.monitor.statuses.clear()
    server.run(**phone.settings)
    assert len(phone.asked) == 3  # the monitor heard it


@pytest.mark.parametrize(
    ("status", "says", "sent"),
    [
        (200, {"status": 1}, 1),
        (200, {"status": 13}, 3),  # refused, so nothing was paid
        (401, None, 3),
        (504, None, 1),  # it may have left
        (200, None, 1),
        (200, [], 1),
    ],
)
def test_a_text_message_that_may_have_left_is_not_sent_again(server, phone, status, says, sent):
    server.docker.containers["web"]["State"]["Status"] = "exited"
    phone.statuses["/v1/send/bulk"], phone.says = status, says
    for _ in range(3):
        assert server.run(**phone.settings) == 1
    assert len(phone.asked) == sent


def test_a_server_without_a_shop_says_so(server):
    (server.folder / "deploy.json").unlink()
    assert server.run() == 1
    assert "no image is recorded as running" in heard(server)


def test_the_environment_file_reads_as_compose_reads_it(tmp_path):
    path = tmp_path / "premshop.env"
    path.write_text(
        "# HEARTBEAT_URL=commented\n\nA=plain\nB='has $ and # inside'\nC=\"two words\"\n"
        "D=value # a remark\nE=\nF=https://x.example/a=b\n"
    )
    assert alarm.read_environment(path) == {
        "A": "plain",
        "B": "has $ and # inside",
        "C": "two words",
        "D": "value",
        "E": "",
        "F": "https://x.example/a=b",
    }
