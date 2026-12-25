"""`scripts/certificate.py` with a certificate authority of its own and a stand-in for certbot.

Whether a browser takes a certificate is asked of Python's own TLS, as the script asks it.
"""

from __future__ import annotations

import datetime
import importlib.util
import inspect
import json
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from django.conf import settings

SCRIPTS = Path(settings.BASE_DIR) / "scripts"
NAMES = ["shop.test", "www.shop.test", "panel.shop.test"]
NOW = datetime.datetime.now(datetime.UTC)


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# certificate.py finds them beside itself, as Python does for a script.
_module("deploy")
_module("offsite")
_module("alarm")
certificate = _module("certificate")


class Signer:
    """A certificate, its key and what it signs."""

    def __init__(self, name: str, by: Signer | None = None, *, hosts=(), days: float = 90):
        self.key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        by = by or self
        made = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(by.cert.subject if by is not self else subject)
            .public_key(self.key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW - datetime.timedelta(days=100))
            .not_valid_after(NOW + datetime.timedelta(days=days))
            .add_extension(x509.BasicConstraints(ca=not hosts, path_length=None), critical=True)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(by.key.public_key()),
                critical=False,
            )
        )
        made = made.add_extension(
            x509.SubjectKeyIdentifier.from_public_key(self.key.public_key()), critical=False
        )
        if hosts:
            named = x509.SubjectAlternativeName([x509.DNSName(host) for host in hosts])
            made = made.add_extension(named, critical=False)
        else:
            use = dict.fromkeys(inspect.signature(x509.KeyUsage).parameters, False)
            use = x509.KeyUsage(**{**use, "key_cert_sign": True})
            made = made.add_extension(use, critical=True)
        self.cert = made.sign(by.key, hashes.SHA256())

    @property
    def pem(self) -> bytes:
        return self.cert.public_bytes(serialization.Encoding.PEM)

    @property
    def key_pem(self) -> bytes:
        return self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )


ROOT = Signer("root")
BETWEEN = Signer("between", ROOT)


@pytest.fixture
def server(tmp_path, monkeypatch):
    (tmp_path / "roots.pem").write_bytes(ROOT.pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "roots.pem"))
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    monkeypatch.setenv("PREMSHOP_HTTP_PORT", str(port))
    issued = tmp_path / "live" / "premshop"
    issued.mkdir(parents=True)
    monkeypatch.setattr(certificate, "ISSUED", issued)
    state, tls, env_file = tmp_path / "deploy.json", tmp_path / "tls", tmp_path / "shop.env"
    tls.mkdir()
    env_file.write_text(
        "SITE_URL=https://shop.test\nPANEL_URL=https://panel.shop.test\n"
        "HTTPS_PROXY=http://relay.test:3128\n"
    )
    this = SimpleNamespace(
        tls=tls, state=state, port=port, commands=[], proxy="", proof=None, certbot_ends=0
    )

    def fetch() -> str | None:
        address = f"http://127.0.0.1:{port}/.well-known/acme-challenge/proof"
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with direct.open(address, timeout=1) as answer:
                return answer.read().decode()
        except OSError:
            return None

    def run(command, *, env=None, check=False, **kwargs):
        this.commands.append(command)
        if command[0] == "certbot":
            this.proxy = (env or {}).get("HTTPS_PROXY", "")
            folder = Path(command[command.index("--webroot-path") + 1])
            (folder / ".well-known" / "acme-challenge").mkdir(parents=True, exist_ok=True)
            (folder / ".well-known" / "acme-challenge" / "proof").write_text("ours")
            this.proof = fetch()
            if not this.certbot_ends:
                leaf = Signer("shop", BETWEEN, hosts=NAMES)
                (issued / "fullchain.pem").write_bytes(leaf.pem + BETWEEN.pem)
                (issued / "privkey.pem").write_bytes(leaf.key_pem)
            return subprocess.CompletedProcess(command, this.certbot_ends)
        assert (tls / "fullchain.pem").exists(), "nginx is asked before the files are in place"
        return subprocess.CompletedProcess(command, 0)

    def main(*argv) -> int:
        options = ["--env-file", str(env_file), "--state-file", str(state), "--tls-dir", str(tls)]
        return certificate.main([*options, *map(str, argv)], run=run)

    this.main, this.fetch = main, fetch
    return this


def bought(folder: Path, leaf: Signer, *chain: Signer, key: Signer | None = None):
    fullchain, private = folder / "bought.pem", folder / "bought-key.pem"
    fullchain.write_bytes(b"".join(one.pem for one in (leaf, *chain)))
    private.write_bytes((key or leaf).key_pem)
    return fullchain, private


def test_the_first_certificate_comes_before_the_shop_answers(server, capsys):
    """nginx does not start without one, so the proof is handed out by the script."""
    assert server.main("issue") == 0
    [certbot] = server.commands
    asked = [certbot[at + 1] for at, word in enumerate(certbot) if word == "--domain"]
    assert asked == NAMES
    assert server.proof == "ours" and server.fetch() is None, "the port is free again"
    assert server.proxy == "http://relay.test:3128"
    assert (server.tls / "fullchain.pem").read_bytes().count(b"BEGIN CERTIFICATE") == 2
    assert "lasts until" in capsys.readouterr().out


def test_a_renewal_leaves_the_port_to_nginx_and_has_it_take_the_new_one(server):
    server.state.write_text(json.dumps({"current": "premshop:aaaa111", "previous": None}))
    with socket.create_server(("", server.port)):
        assert server.main("issue") == 0
    certbot, nginx = server.commands
    # It may run every day: certbot asks for a new one only when the old one ends soon.
    assert "--keep-until-expiring" in certbot
    assert nginx[-5:] == ["-T", "nginx", "sh", "/etc/nginx/conf.d/nginx.sh", "reload"]


def test_a_dry_run_changes_nothing(server):
    assert server.main("issue", "--dry-run") == 0
    assert "--dry-run" in server.commands[0]
    assert not (server.tls / "fullchain.pem").exists()


def test_without_a_new_certificate_the_old_one_stays(server, capsys):
    server.main("issue")
    before = (server.tls / "fullchain.pem").read_bytes()
    server.certbot_ends = 1
    assert server.main("issue") == 1
    assert (server.tls / "fullchain.pem").read_bytes() == before
    assert "certbot got no certificate" in capsys.readouterr().out


def test_a_bought_certificate_takes_its_place(server, tmp_path):
    leaf = Signer("shop", BETWEEN, hosts=NAMES)
    assert server.main("install", *bought(tmp_path, leaf, BETWEEN)) == 0
    assert (server.tls / "privkey.pem").read_bytes() == leaf.key_pem
    if sys.platform != "win32":
        assert (server.tls / "privkey.pem").stat().st_mode & 0o777 == 0o600


LEAF = Signer("shop", BETWEEN, hosts=NAMES)


@pytest.mark.parametrize(
    ("chain", "key", "said"),
    [
        ([LEAF], LEAF, "browsers refuse it for shop.test: unable to get local issuer"),
        ([LEAF, BETWEEN], BETWEEN, "do not belong together"),
        (
            [Signer("shop", BETWEEN, hosts=NAMES[:2]), BETWEEN],
            None,
            "browsers refuse it for panel.shop.test",
        ),
        ([Signer("shop", BETWEEN, hosts=NAMES, days=-1), BETWEEN], None, "has expired"),
    ],
    ids=["no intermediate", "another key", "no panel", "ended"],
)
def test_a_certificate_that_browsers_would_refuse_never_reaches_nginx(
    server, tmp_path, capsys, chain, key, said
):
    server.state.write_text(json.dumps({"current": "premshop:aaaa111", "previous": None}))
    assert server.main("install", *bought(tmp_path, *chain, key=key)) == 1
    assert said in capsys.readouterr().out
    assert not list(server.tls.iterdir()) and not server.commands
