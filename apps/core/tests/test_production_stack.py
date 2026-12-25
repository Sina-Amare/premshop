"""The production stack's files, read the way Docker, Compose and nginx read them.

CI builds the image and drives the stack (`deploy/smoke.sh`); these tests hold the
properties a smoke run would only notice once they were already broken: what
reaches the image, who publishes a port, where a secret comes from, and which
responses nginx compresses.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from django.conf import settings

from apps.core.support import TELEGRAM_HANDLE
from scripts.deploy import NGINX_CONF

ROOT = Path(settings.BASE_DIR)
DEPLOY = ROOT / "deploy"
SECRET_NAME = re.compile(r"PASSWORD|SECRET|KEY|TOKEN|DSN")
# A value Compose takes from the environment file outside the repository.
REFERENCE = re.compile(r"\$\{[A-Z_]+(?::\?[^}]*)?\}")


def services() -> dict:
    return yaml.safe_load((DEPLOY / "compose.yaml").read_text(encoding="utf-8"))["services"]


def test_only_nginx_publishes_a_port():
    published = {name for name, service in services().items() if service.get("ports")}
    assert published == {"nginx"}
    assert not any(service.get("network_mode") == "host" for service in services().values())
    # On IPv6 Docker hands nginx its own gateway as every visitor's address, and the
    # limits that count by address would count them all as one person.
    assert all(port.startswith("0.0.0.0:") for port in services()["nginx"]["ports"])


def test_nginx_starts_with_the_main_file_that_a_deploy_tests():
    """The image's own main file gives each process 1,024 connections, too few to stay open."""
    command = services()["nginx"]["command"]
    assert command[command.index("-c") + 1] == NGINX_CONF
    main = (DEPLOY / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert re.search(r"^\s*worker_connections 4096;", main, re.M)
    # A proxied connection holds two files.
    assert re.search(r"^worker_rlimit_nofile 8192;", main, re.M)
    assert "include /etc/nginx/conf.d/premshop.conf;" in main


def test_one_address_can_hold_only_so_many_requests_to_web():
    """nginx stores a body until it is complete, and waits a minute for each next byte."""
    shop = (DEPLOY / "nginx" / "premshop.conf").read_text(encoding="utf-8")
    assert re.search(r"^client_header_timeout 15s;", shop, re.M)
    assert "limit_conn_zone $binary_remote_addr zone=visitor:" in shop
    proxied = [
        block for block in re.findall(r"location [^{]+\{([^{}]*)\}", shop) if "proxy_pass" in block
    ]
    assert len(proxied) == shop.count("proxy_pass $web;") == 2
    assert all(re.search(r"limit_conn visitor \d+;", block) for block in proxied)
    # Or a request that is asked for and left at once is drawn by web and never counted.
    assert "proxy_ignore_client_abort on;" in shop
    assert "error_page 429 /maintenance.html;" in shop


def test_every_service_log_is_size_capped():
    for name, service in services().items():
        logging = service.get("logging", {})
        assert logging.get("driver") == "json-file", name
        assert {"max-size", "max-file"} <= set(logging.get("options", {})), name


def test_a_worker_is_given_the_time_its_longest_task_needs():
    """Docker kills a container ten seconds after asking it to stop. The worker's bot poll
    holds a thread for about a minute, and a supplier's refresh may take longer."""
    for name in ("worker", "supplier-worker"):
        assert services()[name]["stop_signal"] == "SIGINT"
        assert services()[name].get("stop_grace_period") == "2m", name


def test_redis_needs_its_password():
    stack = services()
    assert "--requirepass" in " ".join(stack["redis"]["command"])
    assert "$REDIS_PASSWORD" in " ".join(stack["redis"]["command"])
    for name in ("web", "worker", "supplier-worker"):
        url = urlsplit(stack[name]["environment"]["REDIS_URL"])
        assert url.password == "${REDIS_PASSWORD}"  # noqa: S105 — a Compose reference, not a value


def test_no_service_gets_a_secret_value_inline():
    for name, service in services().items():
        if "env_file" in service:
            assert REFERENCE.fullmatch(service["env_file"]), name
        for key, value in (service.get("environment") or {}).items():
            if SECRET_NAME.search(key):
                assert REFERENCE.fullmatch(str(value)), (name, key)
            if "://" in str(value):
                password = urlsplit(str(value)).password
                assert password is None or REFERENCE.fullmatch(password), (name, key)


def dockerignored(path: str) -> bool:
    """Docker's rule: the last pattern matching the path or a parent directory wins."""
    patterns = [
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    parts = path.split("/")
    prefixes = ["/".join(parts[:end]) for end in range(1, len(parts) + 1)]
    ignored = False
    for pattern in patterns:
        negated = pattern.startswith("!")
        glob = pattern.removeprefix("!").strip("/")
        if any(fnmatch.fnmatchcase(prefix, glob) for prefix in prefixes):
            ignored = not negated
    return ignored


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.production",
        "docs-local/progress.md",
        "backups/premshop.dump",
        "media/products/a.png",
        ".venv/Lib/site.py",
        "node_modules/tailwindcss/index.js",
        ".git/HEAD",
        ".pytest_cache/v/cache",
        ".mypy_cache/3.14/x.json",
        ".ruff_cache/x",
        "apps/core/__pycache__/views.cpython-314.pyc",
        "staticfiles/staticfiles.json",
        "static/css/app.css",
    ],
)
def test_private_and_built_paths_stay_out_of_the_image(path):
    assert dockerignored(path)


@pytest.mark.parametrize(
    "path",
    ["manage.py", "uv.lock", "apps/core/views.py", "static/css/input.css", "templates/base.html"],
)
def test_the_application_reaches_the_image(path):
    assert not dockerignored(path)


def nginx_directives() -> list[tuple[tuple[str, ...], str]]:
    """Each directive of the nginx config with the blocks it sits in."""
    text = (DEPLOY / "nginx" / "premshop.conf").read_text(encoding="utf-8")
    directives, blocks, word, quote = [], [], "", ""
    for line in text.splitlines():
        for char in line:
            if quote:
                word += char
                quote = "" if char == quote else quote
            elif char in "\"'":
                word, quote = word + char, char
            elif char == "#":
                break
            elif char == "{":
                blocks.append(" ".join(word.split()))
                word = ""
            elif char == "}":
                blocks.pop()
            elif char == ";":
                directives.append((tuple(blocks), " ".join(word.split())))
                word = ""
            else:
                word += char
        word += " "
    return directives


def test_nginx_compresses_only_static_files():
    # Static files carry no secret and no text a visitor wrote, so their size leaks
    # nothing (BREACH). Pages are compressed by Django (ADR-0026): keeping a response
    # that carries a delivered credential out of that is the job of the step that
    # first puts one in a response, not of this file.
    gzip = [(blocks, line) for blocks, line in nginx_directives() if line.startswith("gzip")]
    assert "gzip on" in {line for _, line in gzip}, "the static location lost its compression"
    for blocks, line in gzip:
        assert any(block.startswith("location /static/") for block in blocks), line


def test_hashed_static_files_are_cached_as_immutable():
    assert any(
        "immutable" in line and any(block.startswith("location /static/") for block in blocks)
        for blocks, line in nginx_directives()
        if line.startswith("add_header Cache-Control")
    )


def test_every_static_file_answers_the_panels_preview_frame():
    # The preview frame has an opaque origin, and a browser fetches fonts in CORS mode.
    # A block with an add_header of its own inherits none from the block around it.
    headers: dict[tuple[str, ...], set[str]] = {}
    for blocks, line in nginx_directives():
        if line.startswith("add_header") and any(b.startswith("location /static/") for b in blocks):
            headers.setdefault(blocks, set()).add(line)
    assert headers
    for blocks, lines in headers.items():
        assert 'add_header Access-Control-Allow-Origin "*"' in lines, blocks


def test_the_proxy_overwrites_the_client_address_headers():
    # Appending would keep whatever the visitor wrote in front of the real address.
    lines = {line for _, line in nginx_directives()}
    assert "proxy_set_header X-Real-IP $remote_addr" in lines
    assert "proxy_set_header X-Forwarded-For $remote_addr" in lines
    assert not any("$proxy_add_x_forwarded_for" in line for line in lines)


def test_only_ciphers_with_forward_secrecy_are_offered():
    [ciphers] = [line for _, line in nginx_directives() if line.startswith("ssl_ciphers ")]
    assert all(name.startswith("ECDHE-") for name in ciphers.split()[1].split(":"))


def test_a_missing_application_answers_with_the_maintenance_page():
    lines = {line for _, line in nginx_directives()}
    assert "error_page 502 503 504 =503 /maintenance.html" in lines


def test_the_maintenance_page_stands_alone_in_written_persian():
    page = (DEPLOY / "nginx" / "maintenance.html").read_text(encoding="utf-8")
    assert '<html lang="fa" dir="rtl">' in page
    assert re.search(r"<h1>[^<]+</h1>", page)
    # nginx serves it while Django is down: nothing to fetch, nothing to render.
    for needed in ("http:", "https:", "//", "url(", "src=", "<link", "<script", "{%", "{{"):
        assert needed not in page, needed
    for banned in ("letter-spacing", "italic", "<i>", "<em>"):
        assert banned not in page, banned
    assert TELEGRAM_HANDLE in page
    assert "<h1>به‌زودی برمی‌گردیم</h1>" in page
    assert "<title>به‌زودی برمی‌گردیم</title>" in page
    assert "سفارش‌های ثبت‌شده را پس از باز شدن سایت در حساب کاربری می‌بینید." in page
    assert "دوباره پرداخت نکنید" in page
