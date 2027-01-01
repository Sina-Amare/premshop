#!/usr/bin/env python3
"""Make the server's environment file, and say what it still lacks.

    python3 scripts/environment.py new                         writes the file, once
    python3 scripts/environment.py check [premshop:<commit>]   before the first deploy
    python3 scripts/environment.py paper                       once the escrow's copy is written

`new` copies .env.example without the lines that only development reads, and fills in what nobody
has to know: the passwords, the keys and the panel's path. It never touches a file that is there,
because the field key in it opens every stored delivery.

`check` names each line that is still blank with what does not work without it, and each value
that Compose would alter. It prints no value. With an image that is on this machine it also runs
the site's own checks, which refuse a value of the wrong kind. Status 1: the shop would not start.

`paper` asks for each line of the escrow's copy, shows nothing, and names the one that differs: a
letter misread there is found on the day the server is lost.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from getpass import getpass
from pathlib import Path

from alarm import read_environment

from deploy import Compose, setting

EXAMPLE = Path(__file__).resolve().parent.parent / ".env.example"
# Development's alone, or written by deploy/compose.yaml.
NOT_ON_A_SERVER = ("DEBUG", "DEMO_CATALOG", "ALLOWED_HOSTS", "DATABASE_URL", "REDIS_URL")
WRITTEN: dict[str, Callable[[], str]] = {
    "DJANGO_SETTINGS_MODULE": lambda: "config.settings.prod",
    "SITE_URL": lambda: "https://premshop.ir",
    "PANEL_URL": lambda: "https://panel.premshop.ir",
    "ADMIN_PATH": lambda: f"{secrets.token_hex(8)}/",
    "SECRET_KEY": lambda: secrets.token_urlsafe(50),
    "FIELD_ENCRYPTION_KEY": lambda: base64.urlsafe_b64encode(os.urandom(32)).decode(),
    "POSTGRES_PASSWORD": lambda: secrets.token_hex(24),
    "POSTGRES_SITE_PASSWORD": lambda: secrets.token_hex(24),
    "REDIS_PASSWORD": lambda: secrets.token_hex(24),
    "OFFSITE_PASSWORD": lambda: secrets.token_hex(24),
}
NO_COPY = "no copy leaves the server"
# What the shop does not start without, and what it does without the rest.
NEEDED = {
    **{name: "`new` writes it" for name in WRITTEN if name != "OFFSITE_PASSWORD"},
    "EMAIL_HOST_USER": "SMTP2GO, SMTP Users: the user's name",
    "EMAIL_HOST_PASSWORD": "SMTP2GO, SMTP Users: that user's password",
    "SMS_IR_API_KEY": "SMS.ir, the list of API keys",
    "SMS_IR_LINE_NUMBER": "SMS.ir, the sending line; or the ids of both templates instead",
}
MISSED = {
    "EMAIL_QUOTA_RESET_DATE": "only sign-in and security mail is sent",
    "SMTP2GO_API_KEY": "the panel cannot compare its mail count with SMTP2GO's",
    "OPERATOR_ALERT_EMAIL": "no alert reaches the operator by email",
    "TELEGRAM_BOT_TOKEN": "Telegram is off",
    "OPERATOR_TELEGRAM_CHAT_ID": "no alert reaches the operator's channel",
    "SUPPLIER_SLOTS": "no supplier's list is read",
    "HTTPS_PROXY": "Telegram, the suppliers and the monitor are called without the relay",
    "OFFSITE_REPOSITORY": NO_COPY,
    "OFFSITE_PASSWORD": NO_COPY,
    "OFFSITE_KEY_ID": NO_COPY,
    "OFFSITE_SECRET_KEY": NO_COPY,
    "HEARTBEAT_URL": "nobody is told when the shop stops",
    "ALARM_PHONE": "no text message while the relay or the world outside is cut off",
}

# What an empty machine needs to open a copy (ADR-0007).
ON_PAPER = (
    "FIELD_ENCRYPTION_KEY",
    "OFFSITE_REPOSITORY",
    "OFFSITE_PASSWORD",
    "OFFSITE_KEY_ID",
    "OFFSITE_SECRET_KEY",
)


def say(message: str) -> None:
    print(f"environment: {message}", flush=True)


def new(options: argparse.Namespace, run: Callable) -> int:
    text = EXAMPLE.read_text("utf-8")
    for name in NOT_ON_A_SERVER:
        # With the remark above it, up to the line before or the section's title.
        text = re.sub(rf"(?m)^(?:# (?!---).*\n)*{name}=.*\n", "", text)
    for name, value in WRITTEN.items():
        text = re.sub(rf"(?m)^{name}=.*$", f"{name}={value()}", text)
    try:
        # Readable by its owner alone from its first byte on.
        file = os.open(options.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        say(f"{options.env_file} is there and stays as it is")
        return 1
    with open(file, "w", encoding="utf-8", newline="\n") as made:
        made.write(text)
    say(f"{options.env_file} is made; `check` names the lines that are left")
    return 0


def altered(path: str) -> list[str]:
    """The lines that Compose does not hand on as they are written."""
    found = re.findall(r"(?m)^([A-Z][A-Z0-9_]*)=(?!')(.*)$", Path(path).read_text("utf-8"))
    return [name for name, value in found if "$" in value or (value[:1] != '"' and " #" in value)]


def began(day: str) -> bool:
    try:
        return date.fromisoformat(day) <= datetime.now(UTC).date()
    except ValueError:
        return False


def tell(title: str, lines: dict[str, str]) -> None:
    if lines:
        say(f"{title}:")
        for name, why in lines.items():
            print(f"  {name}  {why}")


def check(options: argparse.Namespace, run: Callable) -> int:
    values = read_environment(options.env_file)
    # `<like this>` was meant to be replaced.
    filled = {name for name, value in values.items() if not re.fullmatch(r"(?:<.*>)?", value)}
    needed, missed = dict(NEEDED), dict(MISSED)
    if {"SMS_IR_TEMPLATE_ID", "SMS_IR_DELIVERY_TEMPLATE_ID"} <= filled:
        del needed["SMS_IR_LINE_NUMBER"]
    if "TELEGRAM_BOT_TOKEN" in filled:
        needed["TELEGRAM_BOT_USERNAME"] = "the name of that bot, without @"
    if "SUPPLIER_PRODUCTS_URL" in filled:
        del missed["SUPPLIER_SLOTS"]
    faults = {name: why for name, why in needed.items() if name not in filled}
    tell("the shop does not start without", faults)
    changed = dict.fromkeys(altered(options.env_file), "")
    tell("Compose would alter these; put each value in single quotes", changed)
    misread = {}
    if "EMAIL_QUOTA_RESET_DATE" in filled and not began(values["EMAIL_QUOTA_RESET_DATE"]):
        misread["EMAIL_QUOTA_RESET_DATE"] = (
            "SMTP2GO's last reset, already past, as YYYY-MM-DD: any other stops all mail about orders"
        )
    tell("this is not what the line asks for", misread)
    tell(
        "the shop starts without these, but",
        {name: why for name, why in missed.items() if name not in filled},
    )
    # shortcut: Windows, where only the tests run, keeps no such mode.
    shared = os.name == "posix" and Path(options.env_file).stat().st_mode & 0o077
    if shared:
        say(f"others can read this file: chmod 600 {options.env_file}")
    if faults or changed or misread or shared:
        return 1
    if options.image:
        asked = ["run", "--rm", "--no-deps", "-T", "web", "python", "manage.py", "check"]
        quiet = {"check": False, "capture_output": True, "text": True}
        answer = Compose(options.env_file, run).compose(options.image, *asked, **quiet)
        if answer.returncode:
            # A traceback's last line says which setting it is and what it should be.
            say(f"the site's own check failed: {answer.stderr.strip().rpartition(chr(10))[2]}")
            return 1
    say("the shop can start with this file")
    return 0


def paper(options: argparse.Namespace, run: Callable) -> int:
    values = read_environment(options.env_file)
    wrong = 0
    for name in ON_PAPER:
        typed = getpass(f"{name}, as the paper has it: ").strip()
        if not typed or typed != values.get(name):
            say(f"{name} is not what the file has")
            wrong = 1
    if not wrong:
        say("the paper is right")
    return wrong


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    setting(parser, "--env-file", "PREMSHOP_ENV_FILE", "the environment file with the secrets")
    commands = parser.add_subparsers(required=True, metavar="new | check | paper")
    commands.add_parser("new").set_defaults(action=new)
    command = commands.add_parser("check")
    command.add_argument("image", nargs="?", help="premshop:<commit>, already on this machine")
    command.set_defaults(action=check)
    commands.add_parser("paper").set_defaults(action=paper)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, run: Callable = subprocess.run) -> int:
    options = parse(argv)
    return options.action(options, run)


if __name__ == "__main__":
    sys.exit(main())
