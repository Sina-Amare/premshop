#!/usr/bin/env python3
"""Copy the shop's backups to a storage at another company, and bring them back.

    python3 scripts/offsite.py copy            the newest backup and the uploads (hourly, from cron)
    python3 scripts/offsite.py fetch [<copy>]  the last copy, or the one with that id
    python3 scripts/offsite.py restic <...>    any other command of restic, such as `snapshots`

restic encrypts on this server, so the company that keeps the copies reads none of them. Its
version is in deploy/compose.yaml, and four lines of the environment file say where to and with
what: OFFSITE_REPOSITORY, OFFSITE_PASSWORD, OFFSITE_KEY_ID and OFFSITE_SECRET_KEY.

Once, before the first copy: `offsite.py restic init`. Without OFFSITE_PASSWORD no copy opens
again, for anyone, so it goes into the offline escrow beside the field key, with the other
three lines. The environment file itself is never copied.

`copy` keeps one copy for each of the last 48 hours, 14 days, 8 weeks and 6 months.

`fetch` puts the backup into the backups' directory and the uploads into their volume, and
prints the command that restores the database. It needs this checkout, Docker, the images and
the environment file, and no shop: it is the first step on an empty machine
(docs/runbooks/restore.md). `restic snapshots` lists the copies, each with the time of its
backup in the name. Once a month `restic check --read-data` reads everything the storage holds.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from deploy import Compose, Failed, exclusive, read_state, setting

# Where the service `offsite` of deploy/compose.yaml sees both.
DATABASE, UPLOADS = "/copy/database", "/copy/media"
BACKUP_NAME = "premshop-%Y%m%dT%H%M%SZ.dump"
KEEP = {"hourly": 48, "daily": 14, "weekly": 8, "monthly": 6}
# Each copy holds a file of another name, and restic would call it a series of its own: it would
# read every upload again each hour and never drop an old copy.
ONE_SERIES = ("--group-by", "host")


def say(message: str) -> None:
    print(f"offsite: {message}", flush=True)


def record_of(state_file: str | Path) -> Path:
    """Holds the name of the last backup that left the server."""
    return Path(state_file).with_suffix(".offsite")


def taken_at(backup: str) -> datetime.datetime:
    return datetime.datetime.strptime(backup, BACKUP_NAME).replace(tzinfo=datetime.UTC)


def from_the_future(backup: str) -> bool:
    """Taken while the clock was ahead: it stays the newest however many real ones follow."""
    return taken_at(backup) > datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=5)


class Restic(Compose):
    def __init__(self, options: argparse.Namespace, run: Callable) -> None:
        super().__init__(options.env_file, run)
        self.directory = Path(options.backup_dir).resolve()
        # Compose wants an image for the shop's services too, and an empty machine has none.
        self.image = read_state(options.state_file).get("current") or "premshop"

    def __call__(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess:
        mount = f"{self.directory}:{DATABASE}"
        command = ["run", "--rm", "--no-deps", "--volume", mount, "offsite", *args]
        done = self.compose(self.image, *command, **{"check": False, **kwargs})
        if done.returncode:
            raise Failed(f"restic {args[0]} exited with {done.returncode}; its reason is above")
        return done


def copy(restic: Restic, options: argparse.Namespace) -> None:
    backups = sorted(path.name for path in restic.directory.glob("premshop-*.dump"))
    if not backups:
        raise Failed(f"{restic.directory} holds no backup; nothing was copied")
    newest = backups[-1]
    if from_the_future(newest):
        raise Failed(f"{newest} is dated in the future, since the clock was ahead; delete it")
    # A run that was cut off left its lock in the storage. Only locks that nobody holds go.
    restic("unlock")
    restic("backup", f"{DATABASE}/{newest}", UPLOADS, *ONE_SERIES)
    record = record_of(options.state_file)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(newest, "utf-8")
    say(f"{newest} and the uploads are off the server")
    kept = [word for unit, count in KEEP.items() for word in (f"--keep-{unit}", str(count))]
    restic("forget", *ONE_SERIES, *kept, "--prune")


def fetch(restic: Restic, options: argparse.Namespace) -> None:
    restic.directory.mkdir(parents=True, exist_ok=True)
    listed = restic("snapshots", options.copy, "--json", stdout=subprocess.PIPE, text=True).stdout
    held = [path for found in json.loads(listed) for path in found["paths"]]
    names = [Path(path).name for path in held if path.startswith(DATABASE)]
    if not names:
        raise Failed("the storage holds no copy of a backup under that name")
    restic("restore", options.copy, "--target", "/")
    backup = restic.directory / names[-1]
    # Its age is the backup's, and the hourly line deletes the old ones.
    os.utime(backup)
    say("the uploads are back in their volume; the database comes back with")
    say(f"python3 scripts/deploy.py restore {backup} premshop:<commit>")


def anything(restic: Restic, options: argparse.Namespace) -> None:
    restic(*options.arguments)


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    setting(parser, "--env-file", "PREMSHOP_ENV_FILE", "the environment file with the secrets")
    setting(parser, "--state-file", "PREMSHOP_STATE_FILE", "the record of the image running")
    setting(parser, "--backup-dir", "PREMSHOP_BACKUP_DIR", "where the backups are")
    commands = parser.add_subparsers(required=True, metavar="copy | fetch | restic")
    commands.add_parser("copy").set_defaults(action=copy)
    command = commands.add_parser("fetch")
    command.add_argument("copy", nargs="?", default="latest", help="its id in `restic snapshots`")
    command.set_defaults(action=fetch)
    command = commands.add_parser("restic", add_help=False)
    command.add_argument("arguments", nargs=argparse.REMAINDER)
    command.set_defaults(action=anything)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, run: Callable = subprocess.run) -> int:
    options = parse(argv)
    try:
        # Not the lock of scripts/deploy.py: the first copy may take an hour, and neither a
        # deploy nor the next backup waits for it.
        with exclusive(record_of(options.state_file).with_suffix(".offsite.lock")):
            options.action(Restic(options, run), options)
    except Failed as error:
        say(f"stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
