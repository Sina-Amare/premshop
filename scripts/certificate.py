#!/usr/bin/env python3
"""Get the certificate for the shop's names, and put it where nginx reads it.

    python3 scripts/certificate.py issue                 from Let's Encrypt (daily, from cron)
    python3 scripts/certificate.py issue --dry-run       asks its test server, changes nothing
    python3 scripts/certificate.py install <fullchain.pem> <privkey.pem>   one bought elsewhere

The names are the hosts of SITE_URL and PANEL_URL and the shop's `www.`. All three have to lead to
this server, and port 80 has to be open: Let's Encrypt fetches a proof from each over plain HTTP.
nginx hands it out, or this script does while the shop was never deployed.

`issue` may run every day. certbot asks for a new certificate only when the one at hand ends
within 30 days, through HTTPS_PROXY when the environment file has it.

`install` takes a certificate that a browser would take for all three names, with its key, and has
nginx use it. It is the way out when Let's Encrypt stays out of reach, as in an international cut:

    openssl req -new -newkey rsa:2048 -nodes -keyout privkey.pem -out request.csr -subj /CN=<shop>
        -addext "subjectAltName=DNS:<shop>,DNS:www.<shop>,DNS:<panel>"

makes the key and the request a seller asks for. fullchain.pem is the seller's certificate with the
intermediate ones after it. From the next day on `issue` would replace it again, once it can.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import http.server
import os
import ssl
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlsplit

from alarm import read_environment

from deploy import NGINX, Compose, Failed, read_state, setting

# certbot's own folder for the certificate of this name.
ISSUED = Path("/etc/letsencrypt/live/premshop")


def say(message: str) -> None:
    print(f"certificate: {message}", flush=True)


def names(environment: dict[str, str]) -> list[str]:
    shop, panel = (urlsplit(environment[name]).hostname for name in ("SITE_URL", "PANEL_URL"))
    return [str(shop), f"www.{shop}", str(panel)]


@contextlib.contextmanager
def handing_out(folder: Path) -> Iterator[None]:
    """nginx serves this folder once the shop runs, and then its port is taken."""
    pages = functools.partial(http.server.SimpleHTTPRequestHandler, directory=folder)
    port = int(os.environ.get("PREMSHOP_HTTP_PORT") or 80)
    try:
        server = http.server.ThreadingHTTPServer(("", port), pages)
    except OSError:
        yield
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield
    finally:
        server.shutdown()
        server.server_close()


def issue(options: argparse.Namespace, run: Callable) -> None:
    environment = read_environment(options.env_file)
    webroot = Path(options.tls_dir) / "webroot"
    webroot.mkdir(parents=True, exist_ok=True)
    # nginx reads it as a user of its own.
    webroot.chmod(0o755)
    command = ["certbot", "certonly", "--non-interactive", "--agree-tos"]
    # Let's Encrypt writes to nobody any more; scripts/alarm.py watches the last day.
    command += ["--register-unsafely-without-email", "--keep-until-expiring"]
    command += ["--cert-name", ISSUED.name, "--webroot", "--webroot-path", str(webroot)]
    for name in names(environment):
        command += ["--domain", name]
    if options.dry_run:
        command.append("--dry-run")
    proxy = environment.get("HTTPS_PROXY")
    relayed = {**os.environ, "HTTPS_PROXY": proxy} if proxy else None
    with handing_out(webroot):
        if run(command, env=relayed, check=False).returncode:
            raise Failed("certbot got no certificate; its reason is above, and nothing changed")
    if not options.dry_run:
        put(options, run, ISSUED / "fullchain.pem", ISSUED / "privkey.pem")


def last_day(fullchain: Path, key: Path, hosts: list[str]) -> str:
    """Shows the certificate to a browser of our own, for each name: no network is asked."""
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        server.load_cert_chain(fullchain, key)
    except ssl.SSLError as error:
        raise Failed(f"certificate and key do not belong together ({error.reason})") from None
    for host in hosts:
        asked, answered = ssl.MemoryBIO(), ssl.MemoryBIO()
        browser = ssl.create_default_context().wrap_bio(answered, asked, server_hostname=host)
        shop = server.wrap_bio(asked, answered, server_side=True)
        with contextlib.suppress(ssl.SSLWantReadError):
            browser.do_handshake()
        with contextlib.suppress(ssl.SSLWantReadError):
            shop.do_handshake()
        try:
            browser.do_handshake()
        except ssl.SSLCertVerificationError as error:
            raise Failed(f"browsers refuse it for {host}: {error.verify_message}") from None
    return str((browser.getpeercert() or {})["notAfter"])


def put(options: argparse.Namespace, run: Callable, fullchain: Path, key: Path) -> None:
    until = last_day(fullchain, key, names(read_environment(options.env_file)))
    folder = Path(options.tls_dir)
    for source, name in ((key, "privkey.pem"), (fullchain, "fullchain.pem")):
        # Copies: certbot's own are links out of the folder that nginx sees.
        partial = folder / f"{name}.partial"
        partial.touch(mode=0o600)
        partial.write_bytes(source.read_bytes())
        partial.replace(folder / name)
    say(f"in place, and it lasts until {until}")
    image = read_state(options.state_file).get("current")
    if not image:
        say("the first deploy starts nginx with it")
    elif (
        Compose(options.env_file, run)
        .compose(image, "exec", "-T", "nginx", *NGINX, "reload", check=False)
        .returncode
    ):
        raise Failed("nginx did not take it up and serves the one before")


def install(options: argparse.Namespace, run: Callable) -> None:
    put(options, run, Path(options.fullchain), Path(options.key))


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    setting(parser, "--env-file", "PREMSHOP_ENV_FILE", "the environment file with the secrets")
    setting(parser, "--state-file", "PREMSHOP_STATE_FILE", "the record of the image running")
    setting(parser, "--tls-dir", "PREMSHOP_TLS_DIR", "where nginx reads both files")
    commands = parser.add_subparsers(required=True, metavar="issue | install")
    command = commands.add_parser("issue")
    command.add_argument("--dry-run", action="store_true")
    command.set_defaults(action=issue)
    command = commands.add_parser("install")
    command.add_argument("fullchain")
    command.add_argument("key")
    command.set_defaults(action=install)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, run: Callable = subprocess.run) -> int:
    options = parse(argv)
    try:
        options.action(options, run)
    except Failed as error:
        say(f"stopped: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
