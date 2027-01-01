"""`deploy/server/setup.sh`: what a mistake in it would cost is noticed only on the server.

The script itself needs an empty Ubuntu. Here its functions run with stand-ins for the programs
they ask, and what it writes is read from its text.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings

ROOT = Path(settings.BASE_DIR)
SETUP = ROOT / "deploy" / "server" / "setup.sh"
TEXT = SETUP.read_text(encoding="utf-8")
SSHD = "port 22\n" + "x11forwarding no\n" * 9000

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="needs a Unix shell"
)


def written(path: str) -> str:
    """The text the script writes to this path."""
    [text] = re.findall(rf"(?ms)^ +put {re.escape(path)} <<'?END'?\n(.*?)^END$", TEXT)
    return text


def function(name: str, folder: Path, **programs: str) -> subprocess.CompletedProcess:
    """Runs one function, with a program of each given name that prints the given text."""
    for program, output in programs.items():
        (folder / f"{program}.txt").write_text(output, "utf-8")
        path = folder / program
        path.write_text(f"#!/bin/sh\ncat '{folder / program}.txt'\n", "utf-8")
        path.chmod(0o755)
    code = TEXT.removesuffix('setup "$@"\nexit\n')
    assert code != TEXT
    return subprocess.run(
        ["bash", "-s"],  # noqa: S607
        input=f"{code}\n{name}\n",
        env={"PATH": f"{folder}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("says", ["passwordauthentication yes\n", ""], ids=["yes", "no answer"])
def test_passwords_stay_on_until_a_key_has_let_somebody_in(tmp_path, says):
    stopped = function("key_was_used", tmp_path, sshd=says + SSHD, journalctl="")
    assert stopped.returncode == 1
    assert "no key has let root in yet" in stopped.stderr
    came = "Dec 25 10:00:00 main sshd[1]: Accepted publickey for root from 192.0.2.1 port 1 ssh2\n"
    assert function("key_was_used", tmp_path, journalctl=came).returncode == 0


def test_a_server_that_takes_keys_alone_is_set_up_again_after_its_log_is_gone(tmp_path):
    sshd = "passwordauthentication no\n" + SSHD
    assert function("key_was_used", tmp_path, sshd=sshd, journalctl="").returncode == 0


@pytest.mark.parametrize("mode", ["main_server", "relay_server"])
def test_nothing_changes_before_the_key_is_proven(mode):
    [body] = re.findall(rf"(?ms)^{mode}\(\) \{{\n(.*?)^\}}$", TEXT)
    before = body[: body.index("key_was_used")]
    assert not re.search(
        r"\b(put|packages|only_keys_open_ssh|firewall|install|systemctl)\b", before
    )


def test_the_firewall_stands_before_dockers_and_leaves_its_rules_alone():
    rules = written("$SETTINGS/firewall.new")
    # Docker leads its published ports on at the same hook, at priority dstnat, which is later.
    assert "type filter hook prerouting priority mangle; policy drop;" in rules
    assert "flush" not in rules
    assert set(re.findall(r"^\s*(?:delete )?table (.*?)(?: \{)?$", rules, re.M)) == {
        "inet premshop"
    }


def test_only_ssh_and_the_web_are_open_and_one_port_to_the_relay_alone():
    opened = [line.strip() for line in TEXT.splitlines() if re.search(r"dport .* accept", line)]
    assert opened == [
        "udp dport { 68, 546 } accept",
        "tcp dport { $ssh } accept",
        'relay="        ip saddr $1 tcp dport 8443 accept"',
        "ip version 4 tcp dport { 80, 443 } accept",
    ]


def test_the_relays_key_opens_one_address_on_the_shops_server_and_nothing_else():
    [port] = re.findall(r"^PROXY=(.+)$", TEXT, re.M)
    [key] = written("/home/road/.ssh/authorized_keys 600").splitlines()
    assert key.startswith('restrict,port-forwarding,permitlisten="$PROXY",from="127.0.0.1" ')
    account = written("/etc/ssh/sshd_config.d/90-premshop-road.conf").splitlines()
    assert account[0] == "Match User road" and account[-1] == "Match all"
    assert {"AllowTcpForwarding remote", "AllowStreamLocalForwarding no"} <= {
        line.strip() for line in account
    }
    # The site asks at the address where the relay listens.
    assert "HTTPS_PROXY=http://$PROXY|" in TEXT and port == "172.17.0.1:3128"
    assert "-R $PROXY:127.0.0.1:8888 " in written("/etc/systemd/system/premshop-road.service")


def test_rules_that_nft_refuses_never_replace_the_ones_in_use():
    checked = TEXT.index("nft --check --file $SETTINGS/firewall.new")
    assert checked < TEXT.index("mv $SETTINGS/firewall.new $SETTINGS/firewall.nft")


@pytest.mark.parametrize("address", ["relay.example", "10.9.0", "2001:db8::1", "''"])
def test_the_relay_is_named_by_its_address_alone(tmp_path, address):
    assert function(f"is_address {address}", tmp_path).returncode == 1
    assert function("is_address 192.0.2.1", tmp_path).returncode == 0


def test_the_shops_server_is_not_set_up_again_without_its_relay():
    [body] = re.findall(r"(?ms)^main_server\(\) \{\n(.*?)^\}$", TEXT)
    assert body.index("say its address and its key again") < body.index("key_was_used")


def test_the_relay_leads_to_what_the_site_calls_abroad_and_nowhere_near_sms():
    [listed] = re.findall(r"(?ms)^LEADS_TO=\(\n(.*?)^\)", TEXT)
    hosts = set(listed.split())
    core = [path.read_text("utf-8") for path in (ROOT / "apps" / "core").glob("*.py")]
    called = {
        re.findall(r'(?m)^HOST = "(.+)"$', text)[0]
        for text in core
        if "https.open_connection(" in text
    }
    assert "api.telegram.org" in called and called <= hosts
    assert not [host for host in hosts if "sms.ir" in host]


def test_the_scripts_find_every_setting_they_read():
    given = set(re.findall(r"^export (\w+)=", written("$SETTINGS/settings"), re.M))
    scripts = "\n".join(path.read_text("utf-8") for path in (ROOT / "scripts").glob("*.py"))
    # The ports are the rehearsals' alone, and deploy.py names the image itself.
    asked = set(re.findall(r'"(PREMSHOP_\w+)"', scripts))
    asked -= {"PREMSHOP_HTTP_PORT", "PREMSHOP_HTTPS_PORT", "PREMSHOP_IMAGE"}
    assert asked == given


def test_cron_runs_the_scripts_as_they_are_called():
    lines = [line for line in written("/etc/cron.d/premshop").splitlines() if " root " in line]
    ran = [re.findall(r"scripts/(\w+\.py)(?: ([a-z]+)\b)?", line) for line in lines]
    assert ran == [
        [("deploy.py", "backup"), ("offsite.py", "copy")],
        [("alarm.py", "")],
        [("certificate.py", "issue")],
    ]
    for line in lines:
        # cron ends a line at a bare percent sign, and mails what nobody reads.
        assert "%" not in line and re.search(r"2>&1 \| logger -t premshop-\w+$", line)
        assert all((ROOT / "scripts" / name).exists() for one in ran for name, _ in one)
