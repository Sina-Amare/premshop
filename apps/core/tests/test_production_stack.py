"""The production stack's files, read the way Docker, Compose and nginx read them.

CI builds the image and drives the stack (`deploy/smoke.sh`); these tests hold the
properties a smoke run would only notice once they were already broken: what
reaches the image, who publishes a port, where a secret comes from, and which
responses nginx compresses.
"""

from __future__ import annotations

import datetime
import fnmatch
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml
from django.conf import settings

from apps.core.support import TELEGRAM_HANDLE
from scripts.deploy import NGINX

ROOT = Path(settings.BASE_DIR)
DEPLOY = ROOT / "deploy"
SECRET_NAME = re.compile(r"PASSWORD|SECRET|KEY|TOKEN|DSN")
# A value Compose takes from the environment file outside the repository.
REFERENCE = re.compile(r"\$\{[A-Z_]+(?::\?[^}]*|:-)?\}")


def services() -> dict:
    return yaml.safe_load((DEPLOY / "compose.yaml").read_text(encoding="utf-8"))["services"]


def test_only_nginx_publishes_a_port():
    published = {name for name, service in services().items() if service.get("ports")}
    assert published == {"nginx"}
    assert not any(service.get("network_mode") == "host" for service in services().values())
    # On IPv6 Docker hands nginx its own gateway as every visitor's address, and the
    # limits that count by address would count them all as one person.
    assert all(port.startswith("0.0.0.0:") for port in services()["nginx"]["ports"])


def nginx_file(name: str) -> str:
    """A file of deploy/nginx/ with those it includes from the same directory."""
    text = (DEPLOY / "nginx" / name).read_text(encoding="utf-8")
    return re.sub(r"include /etc/nginx/conf\.d/([\w.]+);", lambda found: nginx_file(found[1]), text)


def test_nginx_starts_with_the_files_that_a_deploy_tests():
    """The image's own main file gives each process 1,024 connections, too few to stay open."""
    command = services()["nginx"]["command"]
    assert tuple(command[: len(NGINX)]) == NGINX
    script = (DEPLOY / "nginx" / Path(NGINX[-1]).name).read_text(encoding="utf-8")
    assert "exec nginx -c /etc/nginx/conf.d/nginx.conf" in script
    main = (DEPLOY / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    assert re.search(r"^\s*worker_connections 4096;", main, re.M)
    # A proxied connection holds two files.
    assert re.search(r"^worker_rlimit_nofile 8192;", main, re.M)
    # What the script makes of premshop.conf and the two addresses.
    assert "include /run/premshop.conf;" in main and "/run/premshop.conf" in script


def test_one_address_can_hold_only_so_many_requests_to_web():
    """nginx stores a body until it is complete, and waits a minute for each next byte."""
    shop = nginx_file("premshop.conf")
    assert re.search(r"^client_header_timeout 15s;", shop, re.M)
    assert "limit_conn_zone $binary_remote_addr zone=visitor:" in shop
    proxied = [
        block
        for block in re.findall(r"location [^{]+\{([^{}]*)\}", shop.replace("${", ""))
        if "proxy_pass" in block
    ]
    assert len(proxied) == shop.count("proxy_pass $web;") > 2
    assert all(re.search(r"limit_conn visitor \d+;", block) for block in proxied)
    # Few at a time where films come in, but a browser asks for all suppliers' pictures at once.
    limits = dict(
        re.findall(r"location (/\$\{ADMIN_PATH\}\S*) \{[^}]*limit_conn visitor (\d+);", shop)
    )
    films = "/${ADMIN_PATH}catalog/product/"
    assert limits == {"/${ADMIN_PATH}": "30", films: "8", f"{films}supplier/": "30"}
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


def test_the_site_connects_as_a_role_that_owns_no_table():
    """Migrations alone run as the owner; no other container of the site has its password."""
    stack = services()
    for name, service in stack.items():
        if "env_file" not in service:
            continue
        connects = urlsplit(service["environment"]["DATABASE_URL"])
        role = (connects.username, connects.password)
        if name == "migrate":
            assert role == ("premshop", "${POSTGRES_PASSWORD}")
        else:
            assert role == ("premshop_site", "${POSTGRES_SITE_PASSWORD}"), name
        # The environment file reaches these containers whole, but for this line of it.
        assert service["environment"]["POSTGRES_PASSWORD"] == "", name
    # Run by a deploy alone, never started by `up`.
    assert stack["migrate"]["profiles"] and stack["migrate"]["restart"] == "no"
    assert stack["migrate"]["command"] == ["python", "manage.py", "migrate", "--noinput"]


def test_the_site_cannot_open_the_copies_off_the_server():
    """It never needs to, and `env_file` would hand it what does."""
    stack = services()
    given = [
        re.sub(r"\W", "", str(value))
        for key, value in stack["offsite"]["environment"].items()
        if SECRET_NAME.search(key)
    ]
    assert set(given) == {"OFFSITE_PASSWORD", "OFFSITE_KEY_ID", "OFFSITE_SECRET_KEY"}
    for name, service in stack.items():
        if "env_file" in service:
            assert all(service["environment"][secret] == "" for secret in given), name


def test_only_the_alarm_can_tell_the_monitor_that_all_is_well():
    for name, service in services().items():
        if "env_file" in service:
            assert service["environment"]["HEARTBEAT_URL"] == "", name
            assert service["environment"]["ALARM_PHONE"] == "", name
            assert service["cap_drop"] == ["ALL"], name


def test_the_copy_off_the_server_never_sees_the_environment_file():
    """`scripts/offsite.py` adds the backups' directory and nothing else."""
    offsite = services()["offsite"]
    assert "env_file" not in offsite
    assert offsite["volumes"] == ["media:/copy/media", "restic:/root/.cache/restic"]
    # Started by the script alone, never by `up`.
    assert offsite["profiles"] and "restart" not in offsite


def test_no_service_gets_a_secret_value_inline():
    for name, service in services().items():
        if "env_file" in service:
            assert REFERENCE.fullmatch(service["env_file"]), name
        for key, value in (service.get("environment") or {}).items():
            if SECRET_NAME.search(key) and value != "":
                assert REFERENCE.fullmatch(str(value)), (name, key)
            if "://" in str(value):
                password = urlsplit(str(value)).password
                assert password is None or REFERENCE.fullmatch(password), (name, key)


def other_images() -> set[str]:
    return {one["image"] for one in services().values() if "PREMSHOP_IMAGE" not in one["image"]}


def test_the_archive_for_the_server_holds_every_image_of_the_stack():
    """`deploy/pack.sh` reads their names line by line, and the server can pull none."""
    lines = (DEPLOY / "compose.yaml").read_text(encoding="utf-8").splitlines()
    found = {line.partition("image: ")[2] for line in lines if re.match(r" *image: ", line)}
    assert {name for name in found if "PREMSHOP_IMAGE" not in name} == other_images()


def test_a_hole_that_waits_has_a_reason_and_a_last_day():
    text = (DEPLOY / "accepted-holes.yaml").read_text(encoding="utf-8")
    for hole in yaml.safe_load(text)["vulnerabilities"]:
        assert hole["statement"] and hole["purls"], hole["id"]
        assert isinstance(hole["expired_at"], datetime.date), hole["id"]
    # An entry counts for its packages in every image, and those reasons are about restic's.
    assert not any("alpine" in name for name in other_images())


def workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def test_only_main_leaves_an_archive_and_only_after_every_check_of_the_image():
    ci = workflow("ci.yml")
    # YAML reads the key `on` as true.
    assert ci[True]["push"] == {"branches": ["main"]}
    steps = ci["jobs"]["image"]["steps"]
    [upload] = [step for step in steps if "upload-artifact" in step.get("uses", "")]
    assert upload["if"] == "github.event_name == 'push'"
    assert steps[-1] is upload
    commands = [step.get("run", "") for step in steps[:-1]]
    [packed] = [i for i, command in enumerate(commands) if "deploy/pack.sh" in command]
    [rehearsed] = [i for i, command in enumerate(commands) if "deploy/rehearse.sh" in command]
    archive = "premshop-${{ github.sha }}.tar.gz"
    assert packed < rehearsed and archive in commands[packed] and archive in commands[rehearsed]
    assert upload["with"]["path"].endswith(archive)


def test_the_weekly_check_hands_the_scanner_no_token_and_can_write_nowhere():
    weekly = workflow("weekly.yml")
    assert weekly["permissions"] == {"contents": "read"}
    assert set(weekly["jobs"]["images"]["permissions"].values()) == {"read"}
    [scan] = [step for step in weekly["jobs"]["images"]["steps"] if "deploy/scan.sh" in str(step)]
    assert "env" not in scan
    script = (DEPLOY / "scan.sh").read_text(encoding="utf-8")
    assert re.search(r"^trivy=aquasec/trivy@sha256:[0-9a-f]{64}$", script, re.M)
    assert "docker.sock" not in script and "--env" not in script


@pytest.mark.parametrize(
    "name", sorted(path.name for path in (ROOT / ".github" / "workflows").iterdir())
)
def test_every_action_is_one_that_cannot_be_changed_under_its_name(name):
    text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    used = re.findall(r"uses: ([^\s#]+)", text)
    assert used
    for action in used:
        assert action.startswith("./") or re.search(r"@[0-9a-f]{40}$", action), action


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


def nginx_directives(text: str = "") -> list[tuple[tuple[str, ...], str]]:
    """Each directive of the nginx config with the blocks it sits in."""
    # A name that nginx.sh writes in is one word to nginx.
    text = re.sub(r"\$\{(\w+)\}", r"<\1>", text or nginx_file("premshop.conf"))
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


def nginx_servers() -> dict[str, dict[str, set[str]]]:
    """Each server by its name and port: the directives of each location, and its own under
    an empty name."""
    servers = {}
    for text in re.split(r"(?m)^(?=server \{)", nginx_file("premshop.conf"))[1:]:
        found: dict[str, set[str]] = {}
        for blocks, line in nginx_directives(text):
            found.setdefault(" ".join(blocks[1:]), set()).add(line)
        name = next((line for line in found[""] if line.startswith("server_name")), "any name")
        port = "443" if any(line.startswith("listen 443") for line in found[""]) else "80"
        servers[f"{name.removeprefix('server_name ')} {port}"] = found
    return servers


def test_the_panels_name_passes_only_the_panel():
    """Everything else there leads on to the shop, whose pages so never run on that name."""
    panel = nginx_servers()["<PANEL_HOST> 443"]
    passed = {place for place, lines in panel.items() if "proxy_pass $web" in lines}
    assert passed == {
        "location = /healthz",
        "location /<ADMIN_PATH>",
        "location /<ADMIN_PATH>catalog/product/",
        "location /<ADMIN_PATH>catalog/product/supplier/",
    }
    assert panel["location /"] == {"return 302 <SITE_URL>$request_uri"}
    # Product pictures and the panel's own styles are files on its own name.
    assert {"location /static/", "location /media/"} <= set(panel)


def test_only_two_places_take_a_large_body():
    large = {
        (server, place, line)
        for server, places in nginx_servers().items()
        for place, lines in places.items()
        for line in lines
        if place and line.startswith("client_max_body_size")
    }
    assert large == {
        ("<PANEL_HOST> 443", "location /<ADMIN_PATH>catalog/product/", "client_max_body_size 40m"),
        ("<SHOP_HOST> 443", "location /catalogue/", "client_max_body_size 13m"),
    }


def test_a_name_that_is_not_the_sites_gets_no_page():
    servers = nginx_servers()
    unknown = servers["any name 443"][""]
    # Not even a certificate, which names the site to whoever tries addresses in turn.
    assert "ssl_reject_handshake on" in unknown and "return 444" in unknown
    assert {"listen 80 default_server", "listen 443 ssl default_server"} <= unknown


def test_a_certificate_authority_finds_its_proof_and_plain_http_nothing_else():
    """Where scripts/certificate.py puts it, for each name of the certificate."""
    plain = nginx_servers()["<SHOP_HOST> www.<SHOP_HOST> <PANEL_HOST> 80"]
    assert plain.pop("") == {
        "listen 80",
        "server_name <SHOP_HOST> www.<SHOP_HOST> <PANEL_HOST>",
    }
    assert plain == {
        "location /.well-known/acme-challenge/": {"root /etc/nginx/tls/webroot"},
        "location /": {"return 301 https://$host$request_uri"},
    }


def test_the_sites_two_names_are_written_in_the_environment_file_alone():
    environment = services()["nginx"]["environment"]
    assert set(environment) == {"SITE_URL", "PANEL_URL", "ADMIN_PATH"}
    assert all(REFERENCE.fullmatch(value) for value in environment.values())
    for path in (*(DEPLOY / "nginx").iterdir(), DEPLOY / "compose.yaml"):
        assert "premshop.ir" not in path.read_text(encoding="utf-8"), path.name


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
