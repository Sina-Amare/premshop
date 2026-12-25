"""`scripts/deploy.py` against a stand-in for Docker that records every call.

The stand-in plays the stack: it remembers which image web runs, writes what
pg_dump would, and answers /healthz with the running image's commit, or not at
all for an image marked broken. CI runs the same script against the real stack
(`deploy/rehearse.sh`).
"""

from __future__ import annotations

import ast
import datetime
import http.client
import importlib.util
import json
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings

SCRIPT = Path(settings.BASE_DIR) / "scripts" / "deploy.py"
OLD, NEW = "premshop:aaaa111", "premshop:bbbb222"
DUMP = b"PGDMP custom-format dump"


def _module():
    spec = importlib.util.spec_from_file_location("deploy_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


deploy = _module()


class Docker:
    def __init__(
        self, running=None, broken=(), dump=DUMP, tables="0", decrypts=True, stores=None, nginx=True
    ):
        self.calls: list[list[str]] = []
        self.running, self.broken = running, set(broken)
        self.dump, self.tables, self.decrypts, self.nginx = dump, tables, decrypts, nginx
        self.restored = self.granted = b""
        # db and redis as the compose file defines them, and as their containers run.
        self.defined = "db 1111\nredis 2222\n"
        self.stores = self.defined if stores is None else stores
        # How a broken image's /healthz fails; the images whose worker restarts, whose
        # worker logs a traceback, or whose containers do not start; the commands
        # that exit 1.
        self.unanswered: Exception = urllib.error.URLError("connection refused")
        self.restarting: set[str] = set()
        self.tracing: set[str] = set()
        self.unstartable: set[str] = set()
        self.failing: set[str] = set()
        self.legacy_images: set[str] = set()
        self.probe_failures: dict[str, tuple[int, str]] = {}
        self.supplier_restarting: set[str] = set()
        self.supplier_tracing: set[str] = set()
        self.supplier_worker_running: bool = False
        # Images whose pages all answer with an error, and what each worker logs.
        self.pages_broken: set[str] = set()
        self.worker_log = "consumer started\n"
        self.copied = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            minutes=90, seconds=5
        )

    def run(self, args, *, check=False, env=None, stdin=None, stdout=None, **kwargs):
        args = list(args)
        self.calls.append(args)
        # A service of its own, which connects as the tables' owner.
        assert "migrate" not in args or args[-4:] == ["run", "--rm", "--no-deps", "migrate"], args
        returncode, output, errors = 0, "", ""
        if self.failing & set(args):
            returncode = 1
        elif "pg_dump" in args:
            stdout.write(self.dump)
        elif "pg_restore" in args and "/dev/null" in args:
            returncode = 0 if stdin.read() == DUMP else 1
        elif "pg_restore" in args and "--list" in args:
            # What it says against an archive, a newer Postgres for one, is for the operator.
            assert not kwargs.get("capture_output")
            output = (
                f";\n; Archive created at {self.copied:%Y-%m-%d %H:%M:%S} UTC\n;     dbname: x\n"
            )
        elif "pg_restore" in args:
            self.restored = stdin.read()
        elif "psql" in args and stdin:
            self.granted = stdin.read()
        elif "psql" in args:
            output = self.tables + "\n"
        elif "verify_decrypt" in args:
            returncode = 0 if self.decrypts else 1
        elif args[-3:] == [*deploy.NGINX, "-t"]:
            returncode = 0 if self.nginx else 1
        elif "--hash" in args:
            output = self.defined
        elif "ps" in args and "db" in args:
            output = self.stores
        elif args[-2:] == ["help", "run_supplier_huey"]:
            image_name = env["PREMSHOP_IMAGE"]
            if image_name in self.probe_failures:
                returncode, errors = self.probe_failures[image_name]
            elif image_name in self.legacy_images:
                returncode = 1
                errors = "Unknown command: 'run_supplier_huey'\nType 'manage.py help' for usage.\n"
            else:
                returncode = 0
        elif "ps" in args and "supplier-worker" in args:
            output = "supplier-worker-1\n" if self.supplier_worker_running else ""
        elif "rm" in args and "--stop" in args and "supplier-worker" in args:
            self.supplier_worker_running = False
        elif "ps" in args and "worker" in args:
            output = "worker-1\n"
        elif args[:2] == ["docker", "inspect"]:
            if "supplier-worker-1" in args:
                output = (
                    "running 2\n" if self.running in self.supplier_restarting else "running 0\n"
                )
            else:
                output = "running 3\n" if self.running in self.restarting else "running 0\n"
        elif "logs" in args:
            # Compose writes a container's stderr, where the app logs, to its own stderr.
            output = self.worker_log
            if "supplier-worker" in args and self.running in self.supplier_tracing:
                errors = "Traceback (most recent call last):\n"
            elif "worker" in args and self.running in self.tracing:
                errors = "Traceback (most recent call last):\n"
        elif "up" in args and "supplier-worker" in args:
            self.supplier_worker_running = True
        elif "up" in args and "web" in args:
            if env["PREMSHOP_IMAGE"] in self.unstartable:
                returncode = 1
            else:
                self.running = env["PREMSHOP_IMAGE"]
        if check and returncode:
            raise subprocess.CalledProcessError(returncode, args)
        return subprocess.CompletedProcess(args, returncode, stdout=output, stderr=errors)

    def fetch(self, url):
        self.calls.append(["health", url])
        if self.running is None or self.running in self.broken:
            raise self.unanswered
        if url.endswith("/healthz"):
            return json.dumps({"status": "ok", "commit": self.running.rpartition(":")[2]})
        if self.running in self.pages_broken:
            raise urllib.error.HTTPError(url, 500, "Server Error", None, None)
        return "<!doctype html>"

    def steps(self, image=NEW):
        """The calls as named steps, in order, each run of one step counted once."""
        names: list[str] = []
        for args in self.calls:
            if "pg_dump" in args or "/dev/null" in args:
                name = "backup"
            elif args[1] in ("load", "pull", "image") and image in args:
                name = "image"
            elif "pg_restore" in args:
                name = "restore"
            elif "psql" in args and "--command" not in args:
                name = "roles"
            elif "migrate" in args:
                name = "migrate"
            elif "verify_decrypt" in args:
                name = "decrypt"
            elif "up" in args and "web" in args:
                name = "switch"
            elif args[0] == "health":
                name = "health"
            else:
                continue
            if not names or names[-1] != name:
                names.append(name)
        return names


@pytest.fixture
def paths(tmp_path):
    return {
        "state": tmp_path / "state" / "deploy.json",
        "backups": tmp_path / "backups",
        "dump": tmp_path / "premshop.dump",
    }


def main(docker, paths, *args):
    options = [
        "--env-file",
        "premshop.env",
        "--state-file",
        str(paths["state"]),
        "--health-url",
        "https://localhost/healthz",
        "--health-timeout",
        "0",
    ]
    if args[0] in ("deploy", "backup"):
        options += ["--backup-dir", str(paths["backups"])]
    return deploy.main([*args, *options], run=docker.run, fetch=docker.fetch)


def record(paths, current, previous=None):
    paths["state"].parent.mkdir(parents=True, exist_ok=True)
    paths["state"].write_text(json.dumps({"current": current, "previous": previous}))


def recorded(paths):
    return json.loads(paths["state"].read_text())


def test_a_deploy_fetches_backs_up_migrates_switches_then_checks_health(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    assert docker.steps() == ["image", "backup", "roles", "migrate", "decrypt", "switch", "health"]
    assert docker.running == NEW
    assert recorded(paths) == {"current": NEW, "previous": OLD}
    [backup] = paths["backups"].iterdir()
    assert backup.read_bytes() == DUMP


def test_a_first_deploy_needs_no_previous_image(paths):
    docker = Docker()
    assert main(docker, paths, "deploy", NEW) == 0
    # A new shop has nothing encrypted yet, which the check would refuse.
    [check] = [args for args in docker.calls if "verify_decrypt" in args]
    assert check[-2:] == ["verify_decrypt", "--allow-empty"]
    assert docker.running == NEW
    assert recorded(paths) == {"current": NEW, "previous": None}


def test_a_failed_health_check_returns_to_the_previous_image_and_fails(paths):
    record(paths, OLD)
    docker = Docker(running=OLD, broken={NEW})
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == [
        "image",
        "backup",
        "roles",
        "migrate",
        "decrypt",
        "switch",
        "health",
        "switch",
        "health",
    ]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_health_answer_cut_short_returns_to_the_previous_image(paths):
    record(paths, OLD)
    docker = Docker(running=OLD, broken={NEW})
    docker.unanswered = http.client.IncompleteRead(b'{"status": "o')
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_worker_that_restarts_fails_the_deploy(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.restarting = {NEW}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_worker_that_stays_up_but_logs_a_traceback_fails_the_deploy(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.tracing = {NEW}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_supplier_worker_that_restarts_or_traces_fails_the_deploy(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.supplier_restarting = {NEW}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD

    docker2 = Docker(running=OLD)
    docker2.supplier_tracing = {NEW}
    assert main(docker2, paths, "deploy", NEW) != 0
    assert docker2.running == OLD


def test_rollback_to_a_legacy_image_stops_the_supplier_worker(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW)
    docker.supplier_worker_running = True
    docker.legacy_images = {OLD}
    assert main(docker, paths, "rollback") == 0
    assert docker.running == OLD
    assert docker.supplier_worker_running is False
    assert any("rm" in args and "supplier-worker" in args for args in docker.calls)
    assert not any("up" in args and "supplier-worker" in args for args in docker.calls)


def test_a_deploy_starts_the_supplier_worker(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    assert docker.supplier_worker_running is True
    ups = [args[args.index("--no-deps") + 1 :] for args in docker.calls if "--no-deps" in args]
    # The workers finish their tasks while the old web still serves.
    assert ups[-2:] == [["worker", "supplier-worker"], ["web", "nginx"]]


@pytest.mark.parametrize(
    "exit_code,stderr_msg",
    [
        (125, "docker: Error response from daemon: container failed\n"),
        (1, "Traceback (most recent call last): ImportError\n"),
    ],
)
def test_a_failed_supplier_worker_probe_fails_deploy_and_returns_to_previous(
    paths, exit_code, stderr_msg
):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.supplier_worker_running = True
    docker.probe_failures = {NEW: (exit_code, stderr_msg)}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD
    assert docker.supplier_worker_running is True
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_failed_migration_stops_the_deploy_before_the_switch(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.failing = {"migrate"}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image", "backup", "roles", "migrate"]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_key_that_does_not_read_the_stored_values_stops_the_deploy_before_the_switch(
    paths, capsys
):
    record(paths, OLD)
    docker = Docker(running=OLD, decrypts=False)
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image", "backup", "roles", "migrate", "decrypt"]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}
    assert "verify_decrypt" in capsys.readouterr().out


def test_a_damaged_value_holds_up_an_urgent_deploy_only_until_it_is_accepted(paths):
    record(paths, OLD)
    docker = Docker(running=OLD, decrypts=False)
    assert main(docker, paths, "deploy", NEW, "--accept-unreadable") == 0
    assert docker.running == NEW


def test_a_switch_that_fails_returns_to_the_previous_image(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.unstartable = {NEW}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image", "backup", "roles", "migrate", "decrypt", "switch", "health"]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


@pytest.mark.parametrize("dump", [b"", b"pg_dump: error: connection refused\n", DUMP[:12]])
def test_a_backup_that_is_not_a_dump_stops_before_anything_changes(paths, dump):
    record(paths, OLD)
    docker = Docker(running=OLD, dump=dump)
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image", "backup"]
    assert docker.running == OLD
    assert not list(paths["backups"].iterdir())
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_deploy_starts_db_and_redis_without_recreating_them(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    [start] = [args for args in docker.calls if "up" in args and "db" in args]
    assert "--no-recreate" in start


def test_a_compose_file_that_changes_db_or_redis_stops_before_anything_changes(paths):
    record(paths, OLD)
    docker = Docker(running=OLD, stores="db 0000\nredis 2222\n")
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image"]
    assert not any("up" in args for args in docker.calls)
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_a_deploy_tests_the_nginx_files_once_before_its_backup_and_reloads_nginx_after(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    tests = [i for i, args in enumerate(docker.calls) if args[-3:] == [*deploy.NGINX, "-t"]]
    dump, switch, reload = (
        next(i for i, args in enumerate(docker.calls) if found(args))
        for found in (
            lambda args: "pg_dump" in args,
            lambda args: "up" in args and "web" in args,
            lambda args: args[-6:] == ["exec", "-T", "nginx", *deploy.NGINX, "reload"],
        )
    )
    assert len(tests) == 1
    assert tests[0] < dump < switch < reload
    # A signal sent by Docker marks nginx as stopped by hand: it stays down after a reboot.
    assert not any(args[-4:-1] == ["kill", "--signal", "HUP"] for args in docker.calls)


def test_nginx_files_that_fail_their_test_stop_the_deploy_before_its_backup(paths):
    record(paths, OLD)
    docker = Docker(running=OLD, nginx=False)
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == ["image"]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_nginx_files_that_fail_their_test_stop_a_rollback_before_it_switches(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW, nginx=False)
    assert main(docker, paths, "rollback") != 0
    assert "switch" not in docker.steps()
    assert docker.running == NEW
    assert recorded(paths) == {"current": NEW, "previous": OLD}


def test_nginx_files_that_fail_their_test_stop_a_restore_before_it_restores(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker(nginx=False)
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) != 0
    assert docker.restored == b""
    assert docker.running is None


class FullDisk(Docker):
    """A disk that fills once web is switched: every nginx test after that fails."""

    def run(self, args, **kwargs):
        if "up" in args and "web" in args:
            self.nginx = False
        return super().run(args, **kwargs)


def test_the_return_to_the_previous_image_runs_no_nginx_test_that_could_stop_it(paths):
    record(paths, OLD)
    docker = FullDisk(running=OLD, broken={NEW})
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.steps() == [
        "image",
        "backup",
        "roles",
        "migrate",
        "decrypt",
        "switch",
        "health",
        "switch",
        "health",
    ]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": None}


@pytest.mark.skipif(sys.platform == "win32", reason="flock is Linux's, where the script runs")
def test_a_command_is_refused_while_another_one_runs(paths):
    import fcntl

    record(paths, NEW, OLD)
    with paths["state"].with_suffix(".lock").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        docker = Docker(running=NEW)
        assert main(docker, paths, "rollback") != 0
        assert docker.calls == []
    assert main(docker, paths, "rollback") == 0


def test_a_backup_never_removes_a_file_already_at_its_name(paths, monkeypatch):
    class Midnight(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 4, tzinfo=tz)

    monkeypatch.setattr(deploy, "datetime", SimpleNamespace(datetime=Midnight, UTC=datetime.UTC))
    record(paths, OLD)
    paths["backups"].mkdir()
    other = paths["backups"] / "premshop-20261104T000000Z.dump"
    other.write_bytes(DUMP)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) != 0
    assert other.read_bytes() == DUMP
    assert docker.running == OLD


def test_a_backup_has_its_name_only_once_it_is_whole(paths):
    """`scripts/offsite.py` copies the newest one off the server while a deploy may be writing the
    next, and one that a power cut left half written must not look like a backup."""
    record(paths, OLD)
    docker = Docker(running=OLD)
    seen = []

    def run(args, **kwargs):
        if "pg_dump" in args or "/dev/null" in args:
            seen.append(sorted(paths["backups"].glob("premshop-*.dump")))
        return Docker.run(docker, args, **kwargs)

    docker.run = run
    assert main(docker, paths, "backup") == 0
    assert seen == [[], []]
    [backup] = paths["backups"].iterdir()
    assert backup.name.endswith(".dump")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps no Unix file mode")
def test_a_backup_is_readable_by_its_owner_alone(paths):
    assert main(Docker(), paths, "deploy", NEW) == 0
    [backup] = paths["backups"].iterdir()
    assert backup.stat().st_mode & 0o777 == 0o600


def test_backup_alone_writes_a_checked_dump_and_changes_nothing_else(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "backup") == 0
    assert docker.steps() == ["backup"]
    assert any("/dev/null" in args for args in docker.calls)
    [dump] = [args for args in docker.calls if "pg_dump" in args]
    assert "--exclude-table-data=django_session" in dump
    [backup] = paths["backups"].iterdir()
    assert backup.read_bytes() == DUMP
    assert recorded(paths) == {"current": OLD, "previous": None}


def test_deploying_the_running_image_again_is_refused(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW)
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.calls == []


def test_rollback_switches_to_the_recorded_previous_image(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW)
    assert main(docker, paths, "rollback") == 0
    assert docker.steps() == ["decrypt", "switch", "health"]
    assert docker.running == OLD
    assert recorded(paths) == {"current": OLD, "previous": NEW}
    assert not any("migrate" in args or "pg_dump" in args for args in docker.calls)


def test_a_rollback_too_stops_at_a_key_that_does_not_read_the_stored_values(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW, decrypts=False)
    assert main(docker, paths, "rollback") != 0
    assert docker.steps() == ["decrypt"]
    assert docker.running == NEW
    assert main(docker, paths, "rollback", "--accept-unreadable") == 0
    assert docker.running == OLD


def test_a_rollback_that_fails_its_health_check_returns_to_the_image_it_left(paths):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW, broken={OLD})
    assert main(docker, paths, "rollback") != 0
    assert docker.running == NEW
    assert recorded(paths) == {"current": NEW, "previous": OLD}


def test_rollback_without_a_recorded_previous_image_changes_nothing(paths):
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "rollback") != 0
    assert docker.calls == []


def test_a_restore_checks_decryption_before_the_site_opens(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) == 0
    assert docker.restored == DUMP
    assert docker.steps() == ["image", "restore", "roles", "migrate", "decrypt", "switch", "health"]
    assert recorded(paths) == {"current": NEW, "previous": None, "workers_wait": True}


def test_a_deploy_and_a_restore_give_the_sites_role_its_grants_before_migrating(paths):
    """They cover the tables that are there and, by default, those that a migration adds."""
    paths["dump"].write_bytes(DUMP)
    roles = (SCRIPT.parent.parent / "deploy" / "roles.sql").read_bytes()
    for command in (["deploy", OLD], ["restore", str(paths["dump"]), NEW]):
        docker = Docker()
        assert main(docker, paths, *command) == 0
        assert docker.granted == roles
        # This script prints a command line that fails, so none carries a password.
        assert not any("PASSWORD" in part for args in docker.calls for part in args)
    [restored] = [args for args in docker.calls if "--single-transaction" in args]
    # The copy's own grants name a role that a new volume doesn't have yet.
    assert "--no-privileges" in restored


def test_a_restore_that_cannot_decrypt_fails_and_the_site_stays_closed(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker(decrypts=False)
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) != 0
    assert "switch" not in docker.steps()
    assert docker.running is None
    assert recorded(paths)["current"] is None


def test_a_restore_accepts_a_backup_with_no_encrypted_value_only_when_asked(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) == 0
    assert not any("--allow-empty" in args for args in docker.calls)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW, "--allow-empty") == 0
    [check] = [args for args in docker.calls if "verify_decrypt" in args]
    assert check[-2:] == ["verify_decrypt", "--allow-empty"]


def test_a_restore_refuses_a_database_that_already_holds_tables(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker(tables="42")
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) != 0
    assert not any("pg_restore" in args for args in docker.calls)


def test_a_restore_refuses_a_file_that_is_not_a_dump(paths):
    paths["dump"].write_bytes(b"")
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) != 0
    assert docker.calls == []


def test_a_switch_clears_what_an_interrupted_one_left_before_it_starts_anything(paths):
    """`up` replaces a container that was created and never started, and starts nothing."""
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    clear = docker.calls.index(
        next(args for args in docker.calls if args[-5:-1] == ["rm", "--force", "web", "worker"])
    )
    assert clear < min(
        i for i, args in enumerate(docker.calls) if "up" in args and "db" not in args
    )


def test_an_image_whose_pages_fail_is_not_healthy(paths, capsys):
    """/healthz asks only the database and Redis."""
    record(paths, OLD)
    docker = Docker(running=OLD)
    docker.pages_broken = {NEW}
    assert main(docker, paths, "deploy", NEW) != 0
    assert docker.running == OLD
    assert "first page" in capsys.readouterr().out


UNKNOWN_TASK = (
    "Traceback (most recent call last):\n"
    "    raise HueyException('%s not found in TaskRegistry' % task_str)\n"
    "huey.exceptions.HueyException: apps.orders.tasks.new_job not found in TaskRegistry\n"
)


@pytest.mark.parametrize(
    "log, status",
    [(UNKNOWN_TASK * 2, 0), (UNKNOWN_TASK + "Traceback (most recent call last):\n", 1)],
)
def test_a_rollback_survives_the_waiting_tasks_of_the_newer_image(paths, log, status):
    record(paths, NEW, OLD)
    docker = Docker(running=NEW)
    docker.worker_log = log
    assert main(docker, paths, "rollback") == status


def test_the_way_back_opens_the_shop_before_it_waits_for_the_workers(paths):
    """A worker may take two minutes to stop, and the web it would wait for may be the broken one."""
    record(paths, NEW, OLD)
    docker = Docker(running=NEW)
    assert main(docker, paths, "rollback") == 0
    started = [args for args in docker.calls if "up" in args and "db" not in args]
    assert "web" in started[0] and "worker" in started[1]


@pytest.mark.parametrize(
    ("asked", "needed"), [(["deploy", NEW], deploy.DEPLOY_BYTES), (["backup"], deploy.BACKUP_BYTES)]
)
def test_nothing_fills_an_almost_full_disk(paths, monkeypatch, capsys, asked, needed):
    """What root still writes there, no service may: the database stops and files end empty."""
    record(paths, OLD)
    docker = Docker(running=OLD)
    almost_full = SimpleNamespace(free=needed - 1)
    monkeypatch.setattr(deploy.shutil, "disk_usage", lambda path: almost_full)
    assert main(docker, paths, *asked) != 0
    assert docker.calls == [] and docker.running == OLD
    assert "free on the disk; nothing was changed" in capsys.readouterr().out


def test_a_restore_starts_no_worker_until_the_operator_says_so(paths, capsys):
    """One would cancel the orders paid since the copy, and tell their customers."""
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) == 0
    assert docker.running == NEW
    assert not any("up" in args and "worker" in args for args in docker.calls)
    assert "the copy is 1:30:0" in capsys.readouterr().out
    assert main(docker, paths, "start-workers") == 0
    last_up = [args for args in docker.calls if "up" in args][-1]
    assert last_up[-2:] == ["worker", "supplier-worker"]


@pytest.mark.parametrize("before", [None, OLD], ids=["new machine", "old server"])
def test_the_workers_wait_also_when_the_shop_opened_but_its_address_does_not_answer(paths, before):
    if before:
        record(paths, before)
    paths["dump"].write_bytes(DUMP)
    docker = Docker(broken={NEW})
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) == 1
    assert docker.running == NEW, "the shop is left open"
    docker.broken.clear()
    assert main(docker, paths, "deploy", "premshop:cccc333") != 0
    assert not any("up" in args and "worker" in args for args in docker.calls)
    assert main(docker, paths, "start-workers") == 0


@pytest.mark.parametrize("step", ["--single-transaction", "migrate", "verify_decrypt", "static"])
def test_a_restore_that_was_cut_off_is_not_finished_by_a_deploy(paths, step):
    record(paths, OLD)
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    docker.failing = {step}
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) != 0
    docker.failing.clear()
    assert main(docker, paths, "deploy", NEW) != 0
    assert not any("up" in args and "worker" in args for args in docker.calls)


def test_a_backup_with_a_damaged_value_can_be_restored_once_that_is_accepted(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker(decrypts=False)
    restore = ("restore", str(paths["dump"]), NEW, "--accept-unreadable")
    assert main(docker, paths, *restore) == 0
    assert docker.running == NEW and recorded(paths)["workers_wait"]


def test_the_workers_start_with_an_empty_log(paths):
    """The check reads all of it, and a reboot leaves tracebacks: Redis stops before they do."""
    record(paths, OLD)
    docker = Docker(running=OLD)
    assert main(docker, paths, "deploy", NEW) == 0
    assert main(docker, paths, "start-workers") == 0
    ups = [args for args in docker.calls if "up" in args and "worker" in args]
    assert len(ups) == 2 and all("--force-recreate" in args for args in ups)


def test_nothing_else_starts_the_workers_of_a_restored_shop(paths, capsys):
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), OLD) == 0
    before = len(docker.calls)
    assert main(docker, paths, "deploy", NEW) != 0
    assert len(docker.calls) == before and "workers still wait" in capsys.readouterr().out
    assert main(docker, paths, "start-workers") == 0
    assert main(docker, paths, "deploy", NEW) == 0
    # Asked for on a shop that runs, it keeps the image a rollback returns to.
    assert main(docker, paths, "start-workers") == 0
    assert recorded(paths) == {"current": NEW, "previous": OLD}


def test_start_workers_needs_a_running_image(paths):
    docker = Docker()
    assert main(docker, paths, "start-workers") != 0
    assert docker.calls == []


def test_a_restore_goes_past_every_order_number_given_since_the_copy(paths):
    paths["dump"].write_bytes(DUMP)
    docker = Docker()
    assert main(docker, paths, "restore", str(paths["dump"]), NEW) == 0
    [move] = [args[-1] for args in docker.calls if "setval" in args[-1]]
    assert move.endswith("nextval('orders_order_number_seq') + 100 + 90)")
    opened = next(i for i, args in enumerate(docker.calls) if "up" in args and "web" in args)
    assert docker.calls.index(next(a for a in docker.calls if "setval" in a[-1])) < opened


@pytest.mark.parametrize("script", ["deploy", "offsite", "alarm", "certificate", "environment"])
def test_the_scripts_run_on_the_servers_python_with_its_standard_library_alone(script):
    """Ubuntu 24.04's system Python is 3.12; the project's interpreter is newer."""
    source = SCRIPT.with_name(f"{script}.py").read_text(encoding="utf-8")
    tree = ast.parse(source, feature_version=(3, 12))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imported <= sys.stdlib_module_names | {"__future__", "deploy", "offsite", "alarm"}
