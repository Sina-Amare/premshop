import json
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead
from io import BytesIO

import pytest
from django.urls import reverse
from time_machine import travel

from apps.accounts.models import User
from apps.core import email_log, mail_cycle
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.email import send_templated_email
from apps.core.models import MailCycleReading
from apps.core.views import EMAIL_PREVIEWS

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def config(settings):
    settings.SMTP2GO_API_KEY = "local-key-marker"  # noqa: S105
    settings.EMAIL_QUOTA_RESET_DATE = "2026-12-02"
    settings.EMAIL_QUOTA_STARTING_USAGE = 22
    with travel(NOW, tick=False):
        yield


def respond(monkeypatch, *, start="2026-12-02 00:00:00+00:00", used=22, **data):
    body = {"cycle_start": start, "cycle_used": used, "cycle_max": 1000, **data}

    def open_cycle(request, *, timeout):
        assert request.full_url == "https://api.smtp2go.com/v3/stats/email_cycle"
        assert request.get_method() == "POST"
        assert request.get_header("X-smtp2go-api-key") == "local-key-marker"
        assert timeout <= 10
        return BytesIO(json.dumps({"data": body}).encode())

    monkeypatch.setattr(mail_cycle, "urlopen", open_cycle)


def test_a_successful_poll_records_the_snapshot(monkeypatch):
    respond(monkeypatch)
    mail_cycle.poll()
    row = MailCycleReading.objects.get()
    assert row.read_at == NOW
    assert row.used == row.local_used == 22
    assert row.cycle_start == datetime(2026, 12, 2, tzinfo=UTC)
    assert email_log.usage()["provider_error"] == ""


@pytest.mark.parametrize("failure", ["invalid", "timeout", "cut"])
def test_failed_poll_records_no_key_or_raw_response(monkeypatch, caplog, failure):
    if failure == "invalid":
        respond(monkeypatch, used="raw-reply-marker local-key-marker")
    else:
        # A reply cut mid-body raises http.client's own error, which is not an OSError.
        error = (
            TimeoutError("raw-reply-marker local-key-marker")
            if failure == "timeout"
            else IncompleteRead(b"raw-reply-marker local-key-marker")
        )

        def broken(*args, **kwargs):
            raise error

        monkeypatch.setattr(mail_cycle, "urlopen", broken)
    mail_cycle.poll()
    stored = repr(list(MailCycleReading.objects.values()))
    for marker in ("raw-reply-marker", "local-key-marker"):
        assert marker not in stored and marker not in caplog.text
    assert email_log.usage()["provider_error"] == "failed"


@pytest.mark.parametrize(
    "start, used, elapsed, error",
    [
        ("2026-12-02 00:00:00+00:00", 27, 0, ""),
        ("2026-12-02 00:00:00+00:00", 28, 0, "gap"),
        ("2026-12-02 00:00:00+00:00", 22, 15, "stale"),
        ("2026-12-01 00:00:00+00:00", 22, 0, "cycle"),
        # A new cycle before its first send: SMTP2GO gives the reading's own time.
        ("2026-12-02 09:53:40+00:00", 22, 0, ""),
    ],
)
def test_independent_provider_error_states(client, monkeypatch, start, used, elapsed, error):
    respond(monkeypatch, start=start, used=used)
    mail_cycle.poll()
    with travel(NOW + timedelta(minutes=elapsed), tick=False):
        assert email_log.usage()["provider_error"] == error
        staff = User.objects.create_superuser("quota-owner@example.test")
        client.force_login(staff, backend=PASSWORD_BACKEND)
        response = client.get(reverse("admin:core_mailattempt_changelist"))
        assert response.status_code == 200
        assert response.context["mail_quota"]["error"] is bool(error)
        expected = "error" if error else "info"
        assert f'data-mail-quota data-panel-notice="{expected}"' in response.content.decode()


def send(name):
    return send_templated_email(name, to=["buyer@example.test"], context=EMAIL_PREVIEWS[name])


def test_provider_brakes_ordinary_mail_and_protected_mail_bypasses_it(monkeypatch):
    respond(monkeypatch, used=899)
    mail_cycle.poll()
    assert send("payment_confirmed") == 1
    with pytest.raises(email_log.MailQuotaExceeded):
        send("payment_confirmed")
    assert send("delivery_code") == 1


def test_local_count_wins_and_previous_cycle_does_not_carry(monkeypatch, settings):
    settings.EMAIL_QUOTA_STARTING_USAGE = 900
    respond(monkeypatch, used=900)
    mail_cycle.poll()
    respond(monkeypatch, used=10)
    mail_cycle.poll()
    with pytest.raises(email_log.MailQuotaExceeded):
        send("payment_confirmed")
    with travel(datetime(2027, 1, 2, tzinfo=UTC), tick=False):
        assert send("payment_confirmed") == 1


def test_the_provider_count_keeps_its_place_after_the_latin_name():
    # Persian digits right after "SMTP2GO:" join its left-to-right run and land on the
    # wrong side of the name and its colon; isolated, the count reads after them.
    from django.template.loader import render_to_string

    now = datetime.now(UTC)
    quota = {
        **dict.fromkeys(("daily", "monthly"), 0),
        **dict.fromkeys(("daily_reset", "monthly_reset", "provider_read_at"), now),
        "daily_limit": 200,
        "monthly_limit": 1000,
        "provider_enabled": True,
        "provider_used": 28,
        "provider_allowance": 1000,
    }
    html = render_to_string("admin/mail_quota_notice.html", {"tone": "info", "mail_quota": quota})
    assert '<th scope="col">SMTP2GO</th>' in html and "<bdi>۲۸</bdi>" in html
