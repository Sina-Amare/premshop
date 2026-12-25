"""`scripts/environment.py`: what it writes once, and what it names before a first deploy."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from django.conf import settings

ROOT = Path(settings.BASE_DIR)
SCRIPTS = ROOT / "scripts"
FILLED = {
    "EMAIL_HOST_USER": "shop",
    "EMAIL_HOST_PASSWORD": "a-password",
    "SMS_IR_API_KEY": "a-key",
    "SMS_IR_LINE_NUMBER": "500000000000000",
}


def _module(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# environment.py finds the three beside itself, as Python does for a script.
_module("deploy")
_module("offsite")
alarm = _module("alarm")
environment = _module("environment")


def write(path: Path, **lines: str) -> None:
    text = path.read_text("utf-8")
    for name, value in lines.items():
        text = re.sub(rf"(?m)^(?:# )?{name}=.*$", lambda _: f"{name}={value}", text)  # noqa: B023
    path.write_text(text, "utf-8")


@pytest.fixture
def path(tmp_path):
    """A new file with the lines filled in that the shop needs."""
    made = tmp_path / "shop.env"
    assert environment.main(["--env-file", str(made), "new"]) == 0
    write(made, **FILLED)
    return made


def check(path, *image, run=None) -> int:
    return environment.main(["--env-file", str(path), "check", *image], run=run)


def test_a_new_file_has_its_secrets_and_none_twice(path, tmp_path):
    values = alarm.read_environment(path)
    made = [values[name] for name in environment.WRITTEN]
    assert all(made) and len(set(made)) == len(made)
    Fernet(values["FIELD_ENCRYPTION_KEY"])
    assert re.fullmatch(r"[0-9a-f]{16}/", values["ADMIN_PATH"])
    other = tmp_path / "other.env"
    environment.main(["--env-file", str(other), "new"])
    again = alarm.read_environment(other)
    fixed = {name for name in environment.WRITTEN if values[name] == again[name]}
    assert fixed == {"DJANGO_SETTINGS_MODULE", "SITE_URL", "PANEL_URL"}


def test_a_new_file_keeps_every_line_of_the_example_but_developments(path):
    name = re.compile(r"(?m)^(?:# )?([A-Z][A-Z0-9_]*)=")
    example = name.findall((ROOT / ".env.example").read_text("utf-8"))
    kept = name.findall(path.read_text("utf-8"))
    assert kept == [one for one in example if one not in environment.NOT_ON_A_SERVER]
    text = path.read_text("utf-8")
    # Their remarks go with them, and those of the lines around them stay.
    assert "Never true on a server" not in text and "# --- Redis" in text
    assert "The shop's own address, scheme and host only" in text


def test_the_file_that_holds_the_field_key_is_never_written_again(path, capsys):
    before = path.read_bytes()
    assert environment.main(["--env-file", str(path), "new"]) == 1
    assert path.read_bytes() == before
    assert "stays as it is" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="Windows keeps no Unix file mode")
def test_only_its_owner_can_read_the_file_and_a_wider_one_is_named(path, capsys):
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    assert check(path) == 1
    assert f"chmod 600 {path}" in capsys.readouterr().out


@pytest.mark.parametrize("blank", [*FILLED, "FIELD_ENCRYPTION_KEY", "POSTGRES_SITE_PASSWORD"])
def test_a_line_the_shop_needs_is_named_with_where_to_find_it(path, capsys, blank):
    write(path, **{blank: "<from the panel>"})
    assert check(path) == 1
    said = capsys.readouterr().out
    assert f"does not start without:\n  {blank}  {environment.NEEDED[blank]}\n" in said


def test_a_line_the_shop_can_do_without_is_named_and_stops_nothing(path, capsys):
    assert check(path) == 0
    said = capsys.readouterr().out
    assert "  HEARTBEAT_URL  nobody is told when the shop stops\n" in said
    assert "OFFSITE_PASSWORD" not in said, "`new` has written it"
    assert "does not start" not in said and "can start with this file" in said


def test_no_value_is_printed(path, capsys):
    write(path, TELEGRAM_BOT_TOKEN="7:the-token", EMAIL_HOST_PASSWORD="half$open")  # noqa: S106
    assert check(path) == 1
    said = capsys.readouterr().out
    assert "TELEGRAM_BOT_USERNAME" in said, "a token without its bot's name stops the shop"
    secrets = [value for value in alarm.read_environment(path).values() if len(value) > 7]
    assert len(secrets) > 10 and not [value for value in secrets if value in said]


@pytest.mark.parametrize(
    ("value", "named"),
    [("a$b", True), ("a #b", True), ('"a$b"', True), ("'a$b #c'", False), ("a#b", False)],
)
def test_a_value_that_compose_would_alter_is_named(path, capsys, value, named):
    write(path, EMAIL_HOST_PASSWORD=value)
    assert check(path) == int(named)
    assert ("single quotes:\n  EMAIL_HOST_PASSWORD" in capsys.readouterr().out) is named


@pytest.mark.parametrize(("days", "named"), [(1, True), (0, False), (-40, False), (None, True)])
def test_the_mail_counts_first_day_is_past_and_a_date(path, capsys, days, named):
    """SMTP2GO shows the next reset beside it: with that one all mail about orders stops."""
    day = "12/10/2026" if days is None else datetime.now(UTC).date() + timedelta(days=days)
    write(path, EMAIL_QUOTA_RESET_DATE=str(day))
    assert check(path) == int(named)
    assert ("EMAIL_QUOTA_RESET_DATE" in capsys.readouterr().out) is named


def test_both_templates_do_without_a_line_number(path):
    write(path, SMS_IR_LINE_NUMBER="", SMS_IR_TEMPLATE_ID="1")
    assert check(path) == 1
    write(path, SMS_IR_DELIVERY_TEMPLATE_ID="2")
    assert check(path) == 0


def test_the_paper_is_compared_line_by_line_and_never_shown(path, capsys, monkeypatch):
    opened = {"OFFSITE_REPOSITORY": "s3:https://storage.example/shop", "OFFSITE_KEY_ID": "an-id"}
    write(path, **opened, OFFSITE_SECRET_KEY="'half$open'")  # noqa: S106
    paper = {name: alarm.read_environment(path)[name] for name in environment.ON_PAPER}
    monkeypatch.setattr(environment, "getpass", lambda asked: f" {paper[asked.split(',')[0]]}")
    assert environment.main(["--env-file", str(path), "paper"]) == 0

    # The letter that is easiest to misread.
    paper["FIELD_ENCRYPTION_KEY"] = paper["FIELD_ENCRYPTION_KEY"].swapcase()
    capsys.readouterr()
    assert environment.main(["--env-file", str(path), "paper"]) == 1
    said = capsys.readouterr().out
    assert "FIELD_ENCRYPTION_KEY" in said and "OFFSITE" not in said
    assert not [value for value in paper.values() if value in said]


def test_a_line_that_is_blank_in_the_file_is_no_match_for_a_blank_paper(path, monkeypatch):
    paper = alarm.read_environment(path)
    monkeypatch.setattr(environment, "getpass", lambda asked: paper[asked.split(",")[0]])
    assert not paper["OFFSITE_KEY_ID"]
    assert environment.main(["--env-file", str(path), "paper"]) == 1


def test_with_an_image_the_site_itself_judges_the_values(path, capsys):
    refused = "django.core.exceptions.ImproperlyConfigured: SECURE_HSTS_SECONDS must be a number"

    def docker(args, **kwargs):
        assert args[-5:] == ["-T", "web", "python", "manage.py", "check"]
        assert kwargs["env"]["PREMSHOP_IMAGE"] == "premshop:aaaa111"
        return subprocess.CompletedProcess(args, 1, stderr=f"Traceback ...\n{refused}\n")

    assert check(path, "premshop:aaaa111", run=docker) == 1
    assert f"the site's own check failed: {refused}\n" in capsys.readouterr().out
    fine = lambda args, **kwargs: subprocess.CompletedProcess(args, 0)  # noqa: E731
    assert check(path, "premshop:aaaa111", run=fine) == 0


def test_every_line_that_stops_the_start_is_one_that_the_check_names():
    """What the settings and the stack refuse to be without."""
    production = "\n".join(
        (ROOT / "config" / "settings" / name).read_text("utf-8") for name in ("base.py", "prod.py")
    )
    required = set(re.findall(r'env\("(\w+)", required=True\)', production))
    required |= set(re.findall(r"\$\{(\w+):\?", (ROOT / "deploy" / "compose.yaml").read_text()))
    assert "SMS_IR_API_KEY" in required and "REDIS_PASSWORD" in required
    given = {name for name in required if name.startswith("PREMSHOP_")} | {"DATABASE_URL"}
    assert required - given <= set(environment.NEEDED)
