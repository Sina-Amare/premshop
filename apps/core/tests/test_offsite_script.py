"""`scripts/offsite.py` against a stand-in for Docker that plays restic and its storage.

`deploy/rehearse.sh` runs the same script with the real restic and a storage that speaks S3.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from django.conf import settings

SCRIPTS = Path(settings.BASE_DIR) / "scripts"
OLDER, NEWEST = "premshop-20261225T090700Z.dump", "premshop-20261225T100700Z.dump"


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# offsite.py finds it beside itself, as Python does for a script.
_module("deploy")
offsite = _module("offsite")


class Restic:
    """Keeps what each command was asked, and what the storage holds."""

    def __init__(self, copies=(), **failing):
        self.commands: list[list[str]] = []
        self.copies, self.failing = list(copies), failing
        self.mounted: Path | None = None

    def run(self, args, *, check=False, env=None, **kwargs):
        args = list(args)
        asked = args[args.index("offsite") + 1 :]
        assert env["PREMSHOP_IMAGE"]
        self.mounted = Path(args[args.index("--volume") + 1].removesuffix(":/copy/database"))
        self.commands.append(asked)
        code, output = self.failing.get(asked[0], 0), ""
        if asked[0] == "backup" and not code:
            self.copies.append(asked[1])
        elif asked[0] == "snapshots":
            paths = [self.copies[-1], "/copy/media"] if self.copies else []
            output = json.dumps([{"time": "2026-12-25T10:08:00Z", "paths": paths}] if paths else [])
        elif asked[0] == "restore" and not code:
            name = self.copies[-1].removeprefix("/copy/database/")
            (self.mounted / name).write_bytes(b"PGDMP")
            long_ago = time.time() - 30 * 86400
            os.utime(self.mounted / name, (long_ago, long_ago))
        return subprocess.CompletedProcess(args, code, stdout=output)

    @property
    def names(self):
        return [command[0] for command in self.commands]


@pytest.fixture
def paths(tmp_path):
    (tmp_path / "backups").mkdir()
    return {"state": tmp_path / "state" / "deploy.json", "backups": tmp_path / "backups"}


def main(restic, paths, *args):
    options = ["--env-file", "premshop.env", "--state-file", str(paths["state"])]
    options += ["--backup-dir", str(paths["backups"])]
    return offsite.main([*options, *args], run=restic.run)


def back_up(paths, *names):
    for name in names:
        (paths["backups"] / name).write_bytes(b"PGDMP")


def test_a_copy_holds_the_newest_backup_and_the_uploads_alone(paths):
    """The backups' directory may hold other files; the environment file is never one to send."""
    back_up(paths, OLDER, NEWEST, f"{NEWEST}.partial")
    (paths["backups"] / "premshop.env").write_text("SECRET_KEY=never")
    restic = Restic()
    assert main(restic, paths, "copy") == 0
    [backup] = [command for command in restic.commands if command[0] == "backup"]
    assert [one for one in backup if one.startswith("/")] == [
        f"/copy/database/{NEWEST}",
        "/copy/media",
    ]


def test_old_copies_are_dropped_although_each_has_another_name(paths):
    """restic sorts copies by their paths first, so with a new file name each time it would find
    a single copy in every group and never drop one."""
    back_up(paths, NEWEST)
    restic = Restic()
    assert main(restic, paths, "copy") == 0
    [forget] = [command for command in restic.commands if command[0] == "forget"]
    assert forget[forget.index("--group-by") + 1] == "host"
    assert "--prune" in forget
    kept = {flag: int(forget[forget.index(flag) + 1]) for flag in forget if "--keep-" in flag}
    assert set(kept) == {"--keep-hourly", "--keep-daily", "--keep-weekly", "--keep-monthly"}
    assert all(kept.values())


def test_a_backup_dated_in_the_future_stops_the_copies_and_is_named(paths, capsys):
    """Taken while the clock was ahead, it would stay the newest and be sent again every hour."""
    ahead = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=400)
    name = ahead.strftime(offsite.BACKUP_NAME)
    back_up(paths, NEWEST, name)
    restic = Restic()
    assert main(restic, paths, "copy") == 1
    assert restic.commands == [] and not offsite.record_of(paths["state"]).exists()
    assert f"{name} is dated in the future" in capsys.readouterr().out


def test_a_run_that_was_cut_off_does_not_stop_the_later_ones(paths):
    """It leaves its lock in the storage; `unlock` drops only those that nobody holds."""
    back_up(paths, NEWEST)
    restic = Restic()
    assert main(restic, paths, "copy") == 0
    assert restic.names == ["unlock", "backup", "forget"]
    assert restic.commands[0] == ["unlock"]


def test_the_record_names_the_backup_that_left_so_an_old_one_counts_as_old(paths):
    """`scripts/alarm.py` reads it: with backups failing, the same file would go out each hour."""
    back_up(paths, NEWEST)
    assert main(Restic(), paths, "copy") == 0
    record = offsite.record_of(paths["state"])
    assert record.read_text() == NEWEST
    assert offsite.taken_at(record.read_text()) == datetime.datetime(
        2026, 12, 25, 10, 7, tzinfo=datetime.UTC
    )


@pytest.mark.parametrize("step", ["unlock", "backup"])
def test_a_copy_that_did_not_leave_fails_and_is_not_recorded(paths, capsys, step):
    back_up(paths, NEWEST)
    # 3 is restic's word for a copy that lacks some of its files.
    assert main(Restic(**{step: 3}), paths, "copy") == 1
    assert not offsite.record_of(paths["state"]).exists()
    assert f"restic {step} exited with 3" in capsys.readouterr().out


def test_a_copy_that_left_is_recorded_although_the_old_ones_stay(paths):
    back_up(paths, NEWEST)
    assert main(Restic(forget=1), paths, "copy") == 1
    assert offsite.record_of(paths["state"]).read_text() == NEWEST


def test_without_a_backup_nothing_is_sent(paths, capsys):
    restic = Restic()
    assert main(restic, paths, "copy") == 1
    assert restic.commands == []
    assert "holds no backup" in capsys.readouterr().out


def test_fetching_brings_the_last_copy_and_names_the_next_command(paths, capsys):
    """On a machine with neither a record nor the directory."""
    paths["backups"].rmdir()
    restic = Restic(copies=[f"/copy/database/{NEWEST}"])
    assert main(restic, paths, "fetch") == 0
    assert restic.commands[-1] == ["restore", "latest", "--target", "/"]
    fetched = paths["backups"] / NEWEST
    assert f"scripts/deploy.py restore {fetched} " in capsys.readouterr().out
    # The hourly line deletes backups by their age: this one would be gone within the hour.
    assert time.time() - fetched.stat().st_mtime < 60


def test_an_older_copy_can_be_fetched(paths):
    restic = Restic(copies=[f"/copy/database/{OLDER}"])
    assert main(restic, paths, "fetch", "4f3c2b1a") == 0
    assert [command[1] for command in restic.commands] == ["4f3c2b1a", "4f3c2b1a"]


def test_fetching_from_an_empty_storage_says_so(paths, capsys):
    restic = Restic()
    assert main(restic, paths, "fetch") == 1
    assert "restore" not in restic.names
    assert "holds no copy" in capsys.readouterr().out


def test_any_other_command_goes_to_restic_as_it_is(paths):
    restic = Restic(check=1)
    assert main(restic, paths, "restic", "init") == 0
    assert main(restic, paths, "restic", "check", "--read-data") == 1
    assert restic.commands == [["init"], ["check", "--read-data"]]


@pytest.mark.skipif(sys.platform == "win32", reason="fcntl exists on Unix; the server is Linux")
def test_one_copy_at_a_time_and_never_in_the_way_of_a_deploy(paths, capsys):
    """The first copy may take an hour, and a deploy or the next backup must not wait for it."""
    import fcntl

    back_up(paths, NEWEST)
    held = offsite.record_of(paths["state"]).with_suffix(".offsite.lock")
    assert held != paths["state"].with_suffix(".lock")
    held.parent.mkdir(parents=True)
    with held.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        restic = Restic()
        assert main(restic, paths, "copy") == 1
        assert restic.commands == []
        assert "another command holds" in capsys.readouterr().out
    assert main(restic, paths, "copy") == 0
