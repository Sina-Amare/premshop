#!/usr/bin/env python3
"""Deploy, roll back and restore the production stack (docs/runbooks/).

    python3 scripts/deploy.py deploy premshop:<commit> [--load <image archive>]
    python3 scripts/deploy.py backup
    python3 scripts/deploy.py rollback
    python3 scripts/deploy.py restore <dump> premshop:<commit> [--load <image archive>]
    python3 scripts/deploy.py start-workers

It runs on the server with the system Python and its standard library alone, and
drives deploy/compose.yaml through docker compose. A deploy fetches the image, tests
nginx's files, backs up the database, migrates with the new image, checks that the
encryption key reads what is stored, switches the workers and web to the image and
checks /healthz and the first page; when either fails it switches back to the image
that was running. Migrations only go
forward and the previous image runs on the new schema, so going back never needs a
down-migration, and nothing here runs one.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import http.client
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # shortcut: no lock on Windows, where only the tests run; the server is Linux
    fcntl = None  # type: ignore[assignment]

COMPOSE_FILE = Path(__file__).resolve().parent.parent / "deploy" / "compose.yaml"
# Makes and grants the role the site connects as; safe to repeat.
ROLES = COMPOSE_FILE.with_name("roles.sql")
# What the nginx service starts with: it writes the site's names into nginx's files first.
NGINX = ("sh", "/etc/nginx/conf.d/nginx.sh")
# pg_dump --format custom starts every archive with this; an error message, an empty
# file or a plain SQL dump does not. A restore checks it before starting anything.
DUMP_SIGNATURE = b"PGDMP"
HEALTH_POLL_SECONDS = 2
STORES = ("db", "redis")
WORKERS = ("worker", "supplier-worker")
# What an image's worker logs, with one traceback, for a waiting task only another image has.
UNKNOWN_TASK = "not found in TaskRegistry"
# Below these the last of the disk is what only root may write: the image or the backup fits, then
# the database stops and static files end up empty. An archive whose five images are all new takes
# up to 1.25 GB while it is loaded.
DEPLOY_BYTES, BACKUP_BYTES = 2 * 1024**3, 1024**3


class Failed(Exception):
    """A step failed; the message says what was left running."""


def say(message: str) -> None:
    print(f"deploy: {message}", flush=True)


def fetch_page(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 the operator's own URL
        return response.read()


def read_state(path: str) -> dict[str, Any]:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"current": None, "previous": None}


@contextlib.contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """One command at a time: a deploy during a restore would run on half a database."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failed(f"another command holds {path}; nothing was changed") from None
        yield


def write_state(path: str, current: str | None, previous: str | None, **more: bool) -> None:
    state = Path(path)
    state.parent.mkdir(parents=True, exist_ok=True)
    partial = state.with_name(state.name + ".partial")
    state_now = {"current": current, "previous": previous, **more}
    partial.write_text(json.dumps(state_now) + "\n", "utf-8")
    os.replace(partial, state)


class Compose:
    def __init__(self, env_file: str, run: Callable) -> None:
        self.env_file, self.run = str(Path(env_file).resolve()), run

    def compose(self, image: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess:
        command = ["docker", "compose", "--env-file", self.env_file, "--file", str(COMPOSE_FILE)]
        env = {**os.environ, "PREMSHOP_IMAGE": image, "PREMSHOP_ENV_FILE": self.env_file}
        return self.run([*command, *args], env=env, **{"check": True, **kwargs})


class Stack(Compose):
    def __init__(self, options: argparse.Namespace, run: Callable, fetch: Callable) -> None:
        super().__init__(options.env_file, run)
        self.health_url, self.health_timeout = options.health_url, options.health_timeout
        self.fetch = fetch
        self.quiet = False
        self._supplier_worker_support: dict[str, bool] = {}

    def database(self, image: str, program: str, *args: str, **kwargs: Any) -> Any:
        """One of Postgres's programs inside the db container, on the shop's database."""
        connect = ["--username", "premshop", "--dbname", "premshop"]
        return self.compose(image, "exec", "-T", "db", program, *connect, *args, **kwargs)

    def manage(self, image: str, *args: str, **kwargs: Any) -> subprocess.CompletedProcess:
        """A one-off container from the image, beside whatever web is running."""
        command = ["run", "--rm", "--no-deps", "web", "python", "manage.py", *args]
        return self.compose(image, *command, **kwargs)

    def migrate(self, image: str) -> None:
        """As the tables' owner. The site's role comes first: its grants cover the tables that
        are there and, by default, the ones the migrations add."""
        with ROLES.open("rb") as file:
            self.database(image, "psql", "--quiet", stdin=file)
        self.compose(image, "run", "--rm", "--no-deps", "migrate")

    def require(self, image: str, reason: str) -> None:
        inspect = ["docker", "image", "inspect", image]
        if self.run(inspect, check=False, capture_output=True).returncode:
            raise Failed(f"{image} is not on this machine, and {reason}")

    def fetch_image(self, image: str, archive: str | None) -> None:
        if archive:
            self.run(["docker", "load", "--input", archive], check=True)
        inspect = ["docker", "image", "inspect", image]
        if self.run(inspect, check=False, capture_output=True).returncode:
            self.run(["docker", "pull", image], check=True)

    def start_stores(self, image: str) -> None:
        """Start db and redis as they run now: a deploy never recreates either."""
        # Recreating the database on its old data directory under a changed
        # definition (a new Postgres version) may leave it unable to start.
        output = {"capture_output": True, "text": True}
        defined = self.compose(image, "config", "--hash", ",".join(STORES), **output)
        label = '{{.Service}} {{.Label "com.docker.compose.config-hash"}}'
        running = self.compose(image, "ps", "--all", "--format", label, *STORES, **output)
        if not set(running.stdout.splitlines()) <= set(defined.stdout.splitlines()):
            raise Failed(
                "the compose file, or a password in the environment file, changes the db or "
                "redis service, which a deploy never recreates; nothing was changed "
                "(docs/runbooks/deploy.md)"
            )
        self.compose(image, "up", "--detach", "--wait", "--no-recreate", *STORES)

    def check_nginx(self, image: str) -> None:
        # nginx reads deploy/nginx/ from this checkout: a file it refuses stops the
        # command before it changes anything, rather than at nginx's next restart.
        # Never inside a switch, where a Docker error read as a refusal would keep a
        # failed image up instead of returning to the one before it. Pulled apart from
        # the test, so a registry that cannot be reached does not read as a bad file.
        self.compose(image, "pull", "--policy", "missing", "nginx")
        test = ["run", "--rm", "--no-deps", "nginx", *NGINX, "-t"]
        if self.compose(image, *test, check=False).returncode:
            raise Failed("nginx refuses the files in deploy/nginx/; nothing was changed")

    def has_supplier_worker(self, image: str) -> bool:
        """True when the image ships the isolated supplier queue consumer.

        Only an explicit Django `Unknown command: 'run_supplier_huey'` exit 1 marks a
        pre-feature image; any Docker or runtime failure raises so deployment never
        silently reports healthy without the supplier worker.
        """
        cached = self._supplier_worker_support.get(image)
        if cached is not None:
            return cached
        probe = self.manage(
            image, "help", "run_supplier_huey", check=False, capture_output=True, text=True
        )
        if probe.returncode == 0:
            self._supplier_worker_support[image] = True
            return True
        stdout_text = (
            probe.stdout.decode("utf-8", "replace")
            if isinstance(probe.stdout, bytes)
            else (probe.stdout or "")
        )
        stderr_text = (
            probe.stderr.decode("utf-8", "replace")
            if isinstance(probe.stderr, bytes)
            else (probe.stderr or "")
        )
        combined = f"{stdout_text}\n{stderr_text}"
        if probe.returncode == 1 and "Unknown command: 'run_supplier_huey'" in combined:
            self._supplier_worker_support[image] = False
            return False
        raise subprocess.CalledProcessError(
            probe.returncode, probe.args, output=stdout_text, stderr=stderr_text
        )

    def workers(self, image: str) -> tuple[str, ...]:
        """None after a restore: they would write to the customers in the backup."""
        if self.quiet:
            return ()
        return WORKERS if self.has_supplier_worker(image) else WORKERS[:1]

    def switch(self, image: str, *, back: bool = False) -> None:
        # Static files are copied beside the ones already there, so a page loaded
        # before the switch still finds its stylesheet.
        self.compose(image, "run", "--rm", "--no-deps", "static")
        workers = self.workers(image)
        # A switch that was cut off leaves containers that `up` replaces but never starts.
        self.compose(image, "rm", "--force", "web", *WORKERS)
        if workers == WORKERS[:1]:
            existing = ["ps", "--all", "--quiet", "supplier-worker"]
            if self.compose(image, *existing, capture_output=True, text=True).stdout.split():
                self.compose(image, "rm", "--stop", "--force", "supplier-worker")
        # The workers first: each may take two minutes to finish its task, and the old
        # web serves meanwhile. While web is replaced, nginx shows the maintenance page.
        # On the way back the web that would serve may be the broken one, so it goes first.
        steps = [workers, ("web", "nginx")]
        for services in reversed(steps) if back else steps:
            if services == workers:
                self.start_workers(image)
            else:
                self.compose(image, "up", "--detach", "--no-deps", *services)
        # From inside: a signal sent with `docker kill` marks the container as stopped by
        # hand, and Docker would not start it again after a crash or a reboot.
        self.compose(image, "exec", "-T", "nginx", *NGINX, "reload")

    def start_workers(self, image: str) -> None:
        # New containers also for the image they run: `worker_running` reads their whole log,
        # and a reboot leaves tracebacks in it, because Redis stops before they do.
        if workers := self.workers(image):
            up = ["up", "--detach", "--force-recreate", "--no-deps"]
            self.compose(image, *up, *workers)

    def worker_running(self, image: str) -> bool:
        # A crash-looping worker is "running" between its restarts, and one that
        # cannot reach Redis may stay up and only log the error.
        output: dict[str, Any] = {"capture_output": True, "text": True}
        for service in self.workers(image):
            container = self.compose(
                image, "ps", "--all", "--quiet", service, **output
            ).stdout.split()
            inspect = ["docker", "inspect", "--format", "{{.State.Status}} {{.RestartCount}}"]
            state = self.run([*inspect, *container], check=False, **output).stdout.split()
            # Compose writes a container's stderr, where the app logs, to its own stderr.
            logs = self.compose(image, "logs", "--no-color", service, **output)
            log = logs.stdout + logs.stderr
            # At the end of a line only: each such traceback quotes the text once more.
            unknown = sum(line.rstrip().endswith(UNKNOWN_TASK) for line in log.splitlines())
            faults = log.count("Traceback") - unknown
            if state != ["running", "0"] or faults > 0:
                say(
                    f"the {service} on {image} is not running cleanly: "
                    f"{' '.join(state) or 'missing'}"
                )
                return False
        return True

    def healthy(self, image: str) -> bool:
        commit = image.rpartition(":")[2]
        deadline = time.monotonic() + self.health_timeout
        while True:
            asked = "/healthz"
            try:
                report = json.loads(self.fetch(self.health_url))
                if isinstance(report, dict) and report.get("status") == "ok":
                    if report.get("commit") == commit:
                        # /healthz asks only the database and Redis.
                        asked = "the shop's first page"
                        self.fetch(urllib.parse.urljoin(self.health_url, "/"))
                        return self.worker_running(image)
            except (OSError, ValueError, http.client.HTTPException) as error:
                report = {"status": f"unreachable ({type(error).__name__}: {error})"}
            if time.monotonic() >= deadline:
                say(f"{asked} never reported {commit} healthy; last answer: {report}")
                return False
            time.sleep(HEALTH_POLL_SECONDS)

    def switch_or_return(self, image: str, previous: str | None, *, back: bool = False) -> bool:
        try:
            self.switch(image, back=back)
            if self.healthy(image):
                return True
        except subprocess.CalledProcessError as error:
            say(f"switching to {image} failed: {error}")
        if previous is None:
            say(f"no previous image to return to; {image} is left as it is")
            return False
        say(f"returning to {previous}")
        try:
            self.switch(previous, back=True)
            back = self.healthy(previous)
        except subprocess.CalledProcessError as error:
            say(f"switching to {previous} failed: {error}")
            back = False
        say(f"back on {previous}" if back else f"{previous} is not healthy either")
        return False


def require_space(needed: int) -> None:
    # shortcut: the disk of this checkout, the server's only one; ask Docker once it has its own.
    free = shutil.disk_usage(COMPOSE_FILE).free
    if free < needed:
        raise Failed(f"only {free // 1024**2} MB free on the disk; nothing was changed")


def backup(stack: Stack, image: str, directory: str) -> Path:
    # Here too: hourly copies made by root would fill what is left, and the database stops first.
    require_space(BACKUP_BYTES)
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    path = folder / f"premshop-{stamp}.dump"
    if path.exists():
        raise Failed(f"{path} already exists; nothing was changed")
    # It gets its name once it is whole: scripts/offsite.py copies the newest one, and one that a
    # power cut left half written must not look like a backup.
    partial = path.with_name(f"{path.name}.partial")
    # The dump holds personal data and ciphertext: readable by its owner alone.
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    kept = False
    try:
        with open(descriptor, "wb") as file:
            # A session row is a sign-in as it stands, so a copy holds none: after a
            # restore everyone signs in again.
            no_sessions = "--exclude-table-data=django_session"
            stack.database(image, "pg_dump", "--format", "custom", no_sessions, stdout=file)
        # pg_restore reads the whole archive, so one cut short fails here too.
        with partial.open("rb") as file:
            whole = ["exec", "-T", "db", "pg_restore", "--file", "/dev/null"]
            kept = not stack.compose(image, *whole, stdin=file, check=False).returncode
    finally:
        if not kept:
            partial.unlink(missing_ok=True)
    if not kept:
        raise Failed("the backup came out empty, cut short or not a pg_dump archive")
    return partial.rename(path)


def take_backup(stack: Stack, options: argparse.Namespace) -> int:
    current = read_state(options.state_file).get("current")
    if not current:
        raise Failed("no image is recorded as running, so there is no database to back up")
    say(f"database backed up to {backup(stack, current, options.backup_dir)}")
    return 0


def check_key(stack: Stack, image: str, options: argparse.Namespace) -> None:
    # Under another key /healthz stays green while no delivery opens and new values are
    # written that the right key cannot read. A new shop has nothing encrypted yet.
    unread = stack.manage(image, "verify_decrypt", "--allow-empty", check=False).returncode
    if unread and not options.accept_unreadable:
        raise Failed(
            "the encryption key does not read every stored value, or the check could not run, "
            "so nothing was switched; read what manage.py verify_decrypt printed above"
        )


def deploy(stack: Stack, options: argparse.Namespace) -> int:
    state = read_state(options.state_file)
    image, current = options.image, state.get("current")
    if state.get("workers_wait"):
        raise Failed("a restored shop's workers still wait; finish docs/runbooks/restore.md first")
    if image == current:
        raise Failed(f"{image} is already the running image")
    require_space(DEPLOY_BYTES)
    if current:
        stack.require(current, "a failed health check would have nothing to return to")
    # First, since the archive may also hold the images of nginx and the stores.
    stack.fetch_image(image, options.load)
    stack.check_nginx(image)
    stack.start_stores(image)
    say(f"database backed up to {backup(stack, image, options.backup_dir)}")
    stack.migrate(image)
    check_key(stack, image, options)
    if not stack.switch_or_return(image, current):
        return 1
    write_state(options.state_file, image, current)
    say(f"{image} is running and healthy")
    return 0


def rollback(stack: Stack, options: argparse.Namespace) -> int:
    state = read_state(options.state_file)
    current, previous = state.get("current"), state.get("previous")
    if not previous:
        raise Failed("no previous image is recorded, so there is nothing to roll back to")
    stack.require(previous, "rollback runs it")
    stack.check_nginx(previous)
    check_key(stack, previous, options)
    if not stack.switch_or_return(previous, current, back=True):
        return 1
    write_state(options.state_file, previous, current)
    say(f"{previous} is running and healthy")
    return 0


def copy_age(stack: Stack, image: str, dump: Path) -> datetime.timedelta:
    """How much of the shop's life the archive does not hold; pg_dump writes its time in it."""
    with dump.open("rb") as file:
        contents = ["exec", "-T", "db", "pg_restore", "--list"]
        # Not its errors: they say what is wrong with an archive.
        listing = stack.compose(
            image, *contents, stdin=file, stdout=subprocess.PIPE, text=True
        ).stdout
    made = listing.partition("Archive created at ")[2].partition(" UTC")[0]
    return datetime.datetime.now(datetime.UTC) - datetime.datetime.fromisoformat(f"{made}+00:00")


def restore(stack: Stack, options: argparse.Namespace) -> int:
    image, dump = options.image, Path(options.dump)
    stack.quiet = True
    with dump.open("rb") as file:
        if file.read(len(DUMP_SIGNATURE)) != DUMP_SIGNATURE:
            raise Failed(f"{dump} is not a pg_dump archive")
    stack.fetch_image(image, options.load)
    stack.check_nginx(image)
    stack.start_stores(image)
    count = "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
    tables = stack.database(
        image,
        "psql",
        "--tuples-only",
        "--no-align",
        "--command",
        count,
        capture_output=True,
        text=True,
    )
    if tables.stdout.strip() != "0":
        raise Failed("the database already holds tables; a restore goes into a fresh volume")
    age = copy_age(stack, image, dump)
    # From here until `start-workers` a deploy is refused, also when this is cut off halfway:
    # it would start the workers. With no image named, only another restore goes on.
    write_state(options.state_file, None, None, workers_wait=True)
    with dump.open("rb") as file:
        # Its grants name a role that a new volume doesn't have; `migrate` gives them again.
        once = ["--no-owner", "--no-privileges", "--exit-on-error", "--single-transaction"]
        stack.database(image, "pg_restore", *once, stdin=file)
    stack.migrate(image)
    # Before the site opens: under the wrong key it would also write new values
    # that the right key cannot read. A backup with no encrypted value proves no
    # key, so it fails too unless the operator says it holds none.
    decrypt = ["verify_decrypt", *(["--allow-empty"] if options.allow_empty else [])]
    unread = stack.manage(image, *decrypt, check=False).returncode
    if unread and not options.accept_unreadable:
        raise Failed("the restored data does not prove this key decrypts it: a failed restore")
    # The numbers given since the copy are in customers' messages and bank transfers. One for each
    # minute since then, so a second restore of the same copy passes the first one's orders too.
    # shortcut: fewer than one order a minute; ask for the last number once the shop sells more.
    unused = f"nextval('orders_order_number_seq') + 100 + {max(0, int(age.total_seconds() // 60))}"
    move = f"SELECT setval('orders_order_number_seq', {unused})"
    stack.database(image, "psql", "--command", move, capture_output=True)
    # Before the switch: a shop that opened and then failed its check stays open.
    write_state(options.state_file, image, None, workers_wait=True)
    if not stack.switch_or_return(image, None):
        return 1
    say(f"restored {dump.name}; {image} is running and healthy")
    say(
        f"the copy is {str(age).partition('.')[0]} old and knows nothing since; no worker runs, so "
        "nothing is cancelled and nobody is written to. After a real loss enter what happened "
        "since (docs/runbooks/restore.md), then run start-workers"
    )
    return 0


def start_workers(stack: Stack, options: argparse.Namespace) -> int:
    state = read_state(options.state_file)
    image = state.get("current")
    if not image:
        raise Failed("no image is recorded as running, so there are no workers to start")
    stack.start_workers(image)
    # Before the check: when it fails, a deploy of the repair has to be able to run.
    write_state(options.state_file, image, state.get("previous"))
    if not stack.healthy(image):
        return 1
    say("the workers are running")
    return 0


def setting(parser: argparse.ArgumentParser, flag: str, name: str, help: str) -> None:
    parser.add_argument(
        flag,
        default=os.environ.get(name),
        required=name not in os.environ,
        help=f"{help} (default: ${name})",
    )


def parse(argv: list[str] | None) -> argparse.Namespace:
    shared = argparse.ArgumentParser(add_help=False)
    setting(shared, "--env-file", "PREMSHOP_ENV_FILE", "the environment file with the secrets")
    setting(shared, "--state-file", "PREMSHOP_STATE_FILE", "the record of the image running")
    setting(shared, "--health-url", "PREMSHOP_HEALTH_URL", "the /healthz address to check")
    shared.add_argument("--health-timeout", type=float, default=90, help="seconds to wait")
    key = argparse.ArgumentParser(add_help=False)
    key.add_argument(
        "--accept-unreadable",
        action="store_true",
        help="go on although the key does not read every stored value: they are damaged",
    )
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    commands = parser.add_subparsers(required=True)

    command = commands.add_parser("deploy", parents=[shared, key], help="deploy an image")
    command.add_argument("image", help="premshop:<commit>")
    command.add_argument("--load", help="an image archive to load first")
    setting(command, "--backup-dir", "PREMSHOP_BACKUP_DIR", "where the database backup goes")
    command.set_defaults(action=deploy)

    command = commands.add_parser("backup", parents=[shared], help="back up the database now")
    setting(command, "--backup-dir", "PREMSHOP_BACKUP_DIR", "where the database backup goes")
    command.set_defaults(action=take_backup)

    command = commands.add_parser("rollback", parents=[shared, key], help="run the previous image")
    command.set_defaults(action=rollback)

    command = commands.add_parser("restore", parents=[shared, key], help="restore a database dump")
    command.add_argument("dump", help="a pg_dump archive")
    command.add_argument("image", help="premshop:<commit>")
    command.add_argument("--load", help="an image archive to load first")
    command.add_argument(
        "--allow-empty", action="store_true", help="accept a backup with no encrypted value"
    )
    command.set_defaults(action=restore)

    command = commands.add_parser(
        "start-workers", parents=[shared], help="after a restore, once the shop is up to date"
    )
    command.set_defaults(action=start_workers)
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    run: Callable = subprocess.run,
    fetch: Callable = fetch_page,
) -> int:
    options = parse(argv)
    try:
        with exclusive(Path(options.state_file).with_suffix(".lock")):
            return options.action(Stack(options, run, fetch), options)
    except Failed as error:
        say(f"stopped: {error}")
    except subprocess.CalledProcessError as error:
        say(f"stopped: {' '.join(map(str, error.cmd))} exited with {error.returncode}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
