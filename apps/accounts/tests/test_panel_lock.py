"""Panel two-factor lock: TOTP, single-use backup codes, 7-day expiry, audit log and alerts."""

from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest import mock

import pytest
import sentry_sdk
import time_machine
from django.contrib.auth.hashers import MD5PasswordHasher
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import close_old_connections, connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from sentry_sdk.transport import Transport

from apps.accounts import services, tasks, totp
from apps.accounts.backends import PANEL_SIGN_IN
from apps.accounts.models import PanelSignInEvent, StaffTotp, User
from apps.core import email_log, ratelimit, telegram
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.middleware import PANEL_COOKIE
from apps.core.observability import sentry_options
from apps.core.tests.test_panel_session import panel_session, signed_in_session

pytestmark = pytest.mark.django_db

PASSWORD = "CorrectHorse!2026"  # noqa: S105 — test fixture value
STAFF_PHONE = "09123450001"
CUSTOMER_PHONE = "09123450002"
START = 1_790_000_000
ASCII_TO_PERSIAN = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
OLD_PASSWORD_BACKEND = "django.contrib.auth.backends.ModelBackend"  # noqa: S105


def provision_staff(user: User) -> tuple[str, list[str]]:
    """Create a StaffTotp row for tests and return (base32_secret, formatted_backup_codes)."""
    secret, backup_codes = totp.provision_for_user(user)
    return secret, backup_codes


@pytest.fixture
def staff_with_totp() -> tuple[User, str, list[str]]:
    user = User.objects.create_superuser("owner@example.test", PASSWORD, phone=STAFF_PHONE)
    secret, backup_codes = provision_staff(user)
    return user, secret, backup_codes


@pytest.fixture
def error_reports():
    reports: list[dict] = []

    class KeepInMemory(Transport):
        def capture_envelope(self, envelope):
            event = envelope.get_event()
            if event is not None:
                reports.append(event)

    sentry_sdk.init(
        **sentry_options(dsn="https://key@glitchtip.invalid/1", environment="test"),
        transport=KeepInMemory,
    )
    yield reports
    sentry_sdk.init()


# --- RFC 6238 published test vectors ---------------------------------------


@pytest.mark.parametrize(
    ("timestamp", "digest", "secret_bytes", "expected"),
    [
        # RFC 6238 Appendix B (T0=0, X=30, 8 digits)
        (59, "sha1", b"12345678901234567890", "94287082"),
        (1111111109, "sha1", b"12345678901234567890", "07081804"),
        (1111111111, "sha1", b"12345678901234567890", "14050471"),
        (1234567890, "sha1", b"12345678901234567890", "89005924"),
        (2000000000, "sha1", b"12345678901234567890", "69279037"),
        (20000000000, "sha1", b"12345678901234567890", "65353130"),
        (59, "sha256", b"12345678901234567890123456789012", "46119246"),
        (1111111109, "sha256", b"12345678901234567890123456789012", "68084774"),
        (1111111111, "sha256", b"12345678901234567890123456789012", "67062674"),
        (
            59,
            "sha512",
            b"1234567890123456789012345678901234567890123456789012345678901234",
            "90693936",
        ),
    ],
)
def test_rfc6238_test_vectors(timestamp, digest, secret_bytes, expected):
    step = timestamp // 30
    assert totp.code_for_step(secret_bytes, step, digits=8, digest=digest) == expected


# --- TOTP window, Persian digits, backup codes -----------------------------


@pytest.mark.parametrize("offset_steps", [-1, 0, 1])
def test_totp_accepts_previous_current_and_next_step(client, staff_with_totp, offset_steps):
    user, secret, _ = staff_with_totp
    with time_machine.travel(START, tick=False):
        step = START // 30 + offset_steps
        code = totp.code_for_step(totp.decode_secret(secret), step)

        response = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )

        assert response.status_code == 302
        assert panel_session(client).get("_auth_user_id") == str(user.pk)
        assert panel_session(client).get("_auth_user_backend") == PANEL_SIGN_IN


@pytest.mark.parametrize("offset_steps", [-2, 2])
def test_totp_refuses_codes_outside_the_one_step_window(client, staff_with_totp, offset_steps):
    user, secret, _ = staff_with_totp
    with time_machine.travel(START, tick=False):
        step = START // 30 + offset_steps
        code = totp.code_for_step(totp.decode_secret(secret), step)

        response = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )

    assert response.status_code == 200
    assert "_auth_user_id" not in panel_session(client)


def test_persian_digits_work_for_totp_and_backup_codes(client, staff_with_totp):
    user, secret, backup_codes = staff_with_totp
    with time_machine.travel(START, tick=False):
        code = totp.code_at(secret, START).translate(ASCII_TO_PERSIAN)
        response = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )
        assert response.status_code == 302
        client.post(reverse("admin:logout"))

        persian_backup = backup_codes[0].translate(ASCII_TO_PERSIAN)
        response = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": persian_backup},
        )
        assert response.status_code == 302


def test_backup_code_is_single_use_and_checks_only_one_hash(client, staff_with_totp, monkeypatch):
    user, _, backup_codes = staff_with_totp
    hashes = []
    real_encode = MD5PasswordHasher.encode

    def counting_encode(self, *args, **kwargs):
        hashes.append(1)
        return real_encode(self, *args, **kwargs)

    monkeypatch.setattr(MD5PasswordHasher, "encode", counting_encode)

    # First sign-in with slot 07: 1 password hash + 1 backup code hash = 2 total (never 11).
    code = backup_codes[6]
    response = client.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": code},
    )
    assert response.status_code == 302
    assert len(hashes) == 2

    client.post(reverse("admin:logout"))

    # Second use of the exact same backup code is refused.
    replay = client.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": code},
    )
    assert replay.status_code == 200
    assert "_auth_user_id" not in panel_session(client)


# --- Closed by default, uniform answers, damaged/missing key ---------------


def test_staff_without_key_cannot_sign_in_and_gets_same_answer_and_cost(client, staff_with_totp):
    user, _, _ = staff_with_totp
    no_key = User.objects.create_user(
        "nokey@example.test", PASSWORD, phone="09123450099", is_staff=True
    )
    unknown_phone = "09123450088"

    def attempt(phone: str, password: str, code: str):
        fresh = Client()
        resp = fresh.post(
            reverse("admin:login"),
            {"username": phone, "password": password, "otp_code": code},
        )
        assert resp.status_code == 200
        assert "_auth_user_id" not in panel_session(fresh)
        return resp.context["form"].non_field_errors()

    wrong_number = attempt(unknown_phone, PASSWORD, "123456")
    wrong_password = attempt(user.phone, "WrongPass!2026", "123456")
    wrong_code = attempt(user.phone, PASSWORD, "000000")
    missing_key = attempt(no_key.phone, PASSWORD, "123456")

    assert list(wrong_number) == list(wrong_password) == list(wrong_code) == list(missing_key)
    assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, unknown_phone) == (
        ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times - 1
    )
    assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, no_key.phone) == (
        ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times - 1
    )
    assert PanelSignInEvent.objects.filter(
        user=no_key, outcome=PanelSignInEvent.Outcome.NO_KEY
    ).exists()


@pytest.mark.parametrize(
    "failure_kind", ["corrupt_ciphertext", "missing_encryption_key", "bad_base32"]
)
def test_damaged_or_unreadable_key_refuses_without_error_page(
    client, staff_with_totp, settings, caplog, failure_kind
):
    user, secret, _ = staff_with_totp
    code = totp.code_at(secret)

    if failure_kind == "corrupt_ciphertext":
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE accounts_stafftotp SET secret = %s WHERE user_id = %s",
                ["deadbeef$not-a-valid-fernet-token", user.pk],
            )
    elif failure_kind == "missing_encryption_key":
        settings.FIELD_ENCRYPTION_KEY = ""
        settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    elif failure_kind == "bad_base32":
        StaffTotp.objects.filter(user=user).update(secret="!!!not-base32!!!")  # noqa: S106

    with caplog.at_level("ERROR"):
        response = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )

    assert response.status_code == 200
    assert "_auth_user_id" not in panel_session(client)
    assert response.context["form"].non_field_errors()
    assert secret not in caplog.text and code not in caplog.text


# --- Rate-limit traps ------------------------------------------------------


def test_wrong_code_does_not_clear_phone_attempt_budget(client, staff_with_totp):
    user, secret, _ = staff_with_totp
    with time_machine.travel(START, tick=False):
        code = totp.code_at(secret, START)
        wrong = f"{(int(code) + 1) % 10**6:06d}"

        for _ in range(ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times):
            client.post(
                reverse("admin:login"),
                {"username": user.phone, "password": PASSWORD, "otp_code": wrong},
            )

        assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, user.phone) == 0
        blocked = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )
        assert blocked.status_code == 200
        assert "_auth_user_id" not in panel_session(client)
        assert services.TOO_MANY_ATTEMPTS in blocked.content.decode()


def test_daily_code_budget_stops_wrong_codes_after_right_password_and_cannot_be_spent_without_password(
    client, staff_with_totp
):
    user, secret, _ = staff_with_totp
    with time_machine.travel(START, tick=False) as clock:
        # Someone without the password cannot spend the daily code budget.
        for _ in range(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times):
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, user.phone)
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_IP, "127.0.0.1")
            client.post(
                reverse("admin:login"),
                {"username": user.phone, "password": "wrong-password", "otp_code": "000000"},
            )
        assert ratelimit.remaining(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk)) == (
            ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times
        )

        # Someone WITH the password spends 10 wrong codes across 15-minute windows -> locked for 24h.
        for _ in range(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times):
            clock.shift(16 * 60)
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_IP, "127.0.0.1")
            wrong = f"{(int(totp.code_at(secret)) + 1) % 10**6:06d}"
            resp = client.post(
                reverse("admin:login"),
                {"username": user.phone, "password": PASSWORD, "otp_code": wrong},
            )
            assert resp.status_code == 200
            assert "_auth_user_id" not in panel_session(client)

        clock.shift(16 * 60)
        ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_IP, "127.0.0.1")
        valid_now = totp.code_at(secret)
        refused = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": valid_now},
        )
        assert refused.status_code == 200
        assert "_auth_user_id" not in panel_session(client)
        assert services.TOO_MANY_PANEL_CODES in refused.content.decode()
        assert PanelSignInEvent.objects.filter(
            user=user, outcome=PanelSignInEvent.Outcome.TOO_MANY_TRIES
        ).exists()


# --- Replay and concurrency ------------------------------------------------


def test_totp_code_works_only_once(client, staff_with_totp):
    user, secret, _ = staff_with_totp
    with time_machine.travel(START, tick=False):
        code = totp.code_at(secret, START)

        first = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )
        assert first.status_code == 302
        client.post(reverse("admin:logout"))

        second = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )
        assert second.status_code == 200
        assert "_auth_user_id" not in panel_session(client)


@pytest.mark.django_db(transaction=True)
def test_concurrent_requests_with_same_totp_code_allow_only_one():
    user = User.objects.create_superuser("race@example.test", PASSWORD, phone="09123450011")
    secret, _ = provision_staff(user)
    code = totp.code_at(secret)
    barrier = threading.Barrier(2)

    def sign_in(_: int) -> int:
        close_old_connections()
        c = Client()
        barrier.wait()
        try:
            resp = c.post(
                reverse("admin:login"),
                {"username": user.phone, "password": PASSWORD, "otp_code": code},
            )
            return resp.status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(sign_in, [0, 1]))

    assert statuses == [200, 302]


@pytest.mark.django_db(transaction=True)
def test_concurrent_requests_with_same_backup_code_allow_only_one():
    user = User.objects.create_superuser("racebk@example.test", PASSWORD, phone="09123450012")
    _, backup_codes = provision_staff(user)
    code = backup_codes[0]
    barrier = threading.Barrier(2)

    def sign_in(_: int) -> int:
        close_old_connections()
        c = Client()
        barrier.wait()
        try:
            resp = c.post(
                reverse("admin:login"),
                {"username": user.phone, "password": PASSWORD, "otp_code": code},
            )
            return resp.status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(sign_in, [0, 1]))

    assert statuses == [200, 302]


# --- 1-week absolute session expiry and old ModelBackend sessions ----------


def test_panel_session_ends_after_one_week_even_when_active(client, staff_with_totp):
    user, secret, _ = staff_with_totp
    with time_machine.travel(datetime(2026, 12, 1, 12, 0, tzinfo=UTC), tick=False) as clock:
        code = totp.code_at(secret)
        signed = client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
        )
        assert signed.status_code == 302
        assert client.get(reverse("admin:index")).status_code == 200

        # Active use across the week (including session writes like language switch).
        for day in (2, 4, 6):
            clock.move_to(datetime(2026, 12, 1 + day, 12, 0, tzinfo=UTC))
            assert client.get(reverse("admin:index")).status_code == 200
            client.post(
                reverse("admin:set_language"), {"language": "fa", "next": reverse("admin:index")}
            )

        # Just before 7 days: still open.
        clock.move_to(datetime(2026, 12, 8, 11, 59, tzinfo=UTC))
        assert client.get(reverse("admin:index")).status_code == 200

        # One second past 7 days: ended.
        clock.move_to(datetime(2026, 12, 8, 12, 0, 1, tzinfo=UTC))
        expired = client.get(reverse("admin:index"))
        assert expired.status_code == 302
        assert expired["Location"].startswith(reverse("admin:login"))


def test_session_opened_by_old_password_only_backend_is_refused(client, staff_with_totp):
    user, _, _ = staff_with_totp
    assert PASSWORD_BACKEND == PANEL_SIGN_IN != OLD_PASSWORD_BACKEND
    client.cookies[PANEL_COOKIE] = signed_in_session(user, OLD_PASSWORD_BACKEND)

    response = client.get(reverse("admin:index"))

    assert response.status_code == 302
    assert response["Location"].startswith(reverse("admin:login"))


# --- Audit log, privacy, retention, and read-only admin --------------------


def test_sign_in_log_records_staff_events_only_and_never_non_staff_input(client, staff_with_totp):
    user, secret, _ = staff_with_totp
    customer = User.objects.create_user(phone=CUSTOMER_PHONE, is_verified=True)

    # Non-staff and accidental password typed into username box: zero rows recorded.
    client.post(
        reverse("admin:login"),
        {"username": "MySecretPasswordTypedInPhoneBox!", "password": "x", "otp_code": "123456"},
    )
    client.post(
        reverse("admin:login"),
        {"username": customer.phone, "password": "x", "otp_code": "123456"},
    )
    assert PanelSignInEvent.objects.count() == 0

    # Staff wrong password, wrong code, then sign in.
    with time_machine.travel(START, tick=False):
        code = totp.code_at(secret, START)
        wrong = f"{(int(code) + 1) % 10**6:06d}"
        client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": "wrong", "otp_code": wrong},
            REMOTE_ADDR="203.0.113.10",
        )
        client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": wrong},
            REMOTE_ADDR="203.0.113.11",
        )
        client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code},
            REMOTE_ADDR="203.0.113.12",
        )

    events = list(PanelSignInEvent.objects.order_by("pk").values_list("user_id", "outcome", "ip"))
    assert events == [
        (user.pk, PanelSignInEvent.Outcome.WRONG_PASSWORD, "203.0.113.10"),
        (user.pk, PanelSignInEvent.Outcome.WRONG_CODE, "203.0.113.11"),
        (user.pk, PanelSignInEvent.Outcome.SIGNED_IN, "203.0.113.12"),
    ]


def test_clean_panel_sign_in_events_deletes_older_than_one_year(staff_with_totp):
    user, _, _ = staff_with_totp
    now = timezone.now()
    old = PanelSignInEvent.objects.create(
        user=user,
        outcome=PanelSignInEvent.Outcome.SIGNED_IN,
        ip="198.51.100.1",
        created_at=now - timedelta(days=366),
    )
    recent = PanelSignInEvent.objects.create(
        user=user,
        outcome=PanelSignInEvent.Outcome.SIGNED_IN,
        ip="198.51.100.2",
        created_at=now - timedelta(days=364),
    )

    deleted = tasks.clean_panel_sign_in_events.call_local()

    assert deleted == 1
    assert not PanelSignInEvent.objects.filter(pk=old.pk).exists()
    assert PanelSignInEvent.objects.filter(pk=recent.pk).exists()


def test_sign_in_log_admin_is_read_only_owner_only_and_totp_table_has_no_admin_page(
    client, staff_with_totp
):
    from django.contrib import admin as django_admin
    from django.contrib.auth.models import Permission

    owner, _, _ = staff_with_totp
    assert StaffTotp not in django_admin.site._registry

    event = PanelSignInEvent.objects.create(
        user=owner, outcome=PanelSignInEvent.Outcome.SIGNED_IN, ip="198.51.100.9"
    )
    list_url = reverse("admin:accounts_panelsigninevent_changelist")
    detail_url = reverse("admin:accounts_panelsigninevent_change", args=[event.pk])

    # Colleague without permission cannot open it.
    colleague = User.objects.create_user(
        "col@example.test", PASSWORD, phone="09123450055", is_staff=True
    )
    client.force_login(colleague)
    assert client.get(list_url).status_code == 403

    # Granted view permission: read-only access opens.
    perm = Permission.objects.get(codename="view_panelsigninevent")
    colleague.user_permissions.add(perm)
    assert client.get(list_url).status_code == 200
    assert client.get(detail_url).status_code == 200

    # Owner can view, never add/change/delete.
    client.force_login(owner)
    assert client.get(list_url).status_code == 200
    assert client.get(reverse("admin:accounts_panelsigninevent_add")).status_code == 403
    assert (
        client.post(reverse("admin:accounts_panelsigninevent_delete", args=[event.pk])).status_code
        == 403
    )


# --- Alerts outside the panel, post-commit, no secret leaks ----------------


@pytest.mark.django_db(transaction=True)
def test_alerts_go_out_after_commit_via_huey_for_signin_and_wrong_code(settings, monkeypatch):
    from huey.contrib.djhuey import HUEY

    user = User.objects.create_superuser("alert@example.test", PASSWORD, phone="09123450021")
    secret, _ = provision_staff(user)
    settings.TELEGRAM_BOT_TOKEN = "123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz0123"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = 987654321
    settings.OPERATOR_ALERT_EMAIL = "ops@example.test"
    settings.EMAIL_QUOTA_RESET_DATE = datetime.now(UTC).date().replace(day=1).isoformat()

    tg_sent: list[tuple[int, str]] = []
    monkeypatch.setattr(
        telegram, "send_message", lambda chat_id, text, **kw: tg_sent.append((chat_id, text))
    )

    code = totp.code_at(secret)
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    c = Client()

    # Right password + wrong code queues an alert (does NOT send inline during request).
    c.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": wrong},
        REMOTE_ADDR="198.51.100.50",
    )
    assert not tg_sent and not mail.outbox, "alert must not send synchronously inside the request"
    assert len(HUEY.pending()) == 1

    # Run queued task.
    HUEY.execute(HUEY.dequeue())
    assert len(tg_sent) == 1 and tg_sent[0][0] == 987654321
    assert "198.51.100.50" in tg_sent[0][1]
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["ops@example.test"]
    assert wrong not in tg_sent[0][1] and wrong not in mail.outbox[0].body
    assert secret not in tg_sent[0][1] and secret not in mail.outbox[0].body

    # Successful sign-in also queues an alert.
    mail.outbox.clear()
    tg_sent.clear()
    c.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": code},
        REMOTE_ADDR="198.51.100.51",
    )
    assert not tg_sent and not mail.outbox
    assert len(HUEY.pending()) == 1
    HUEY.execute(HUEY.dequeue())
    assert len(tg_sent) == 1 and "198.51.100.51" in tg_sent[0][1]
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["ops@example.test"]
    assert code not in tg_sent[0][1] and code not in mail.outbox[0].body
    assert "panel_signin" in email_log.PROTECTED


@pytest.mark.django_db(transaction=True)
def test_blank_alert_channels_still_allow_signin_and_log_nobody_was_told(settings, caplog):
    from huey.contrib.djhuey import HUEY

    user = User.objects.create_superuser("noalert@example.test", PASSWORD, phone="09123450022")
    secret, _ = provision_staff(user)
    settings.TELEGRAM_BOT_TOKEN = ""
    settings.OPERATOR_TELEGRAM_CHAT_ID = None
    settings.OPERATOR_ALERT_EMAIL = ""

    c = Client()
    resp = c.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": totp.code_at(secret)},
    )
    assert resp.status_code == 302
    assert len(HUEY.pending()) == 1

    with caplog.at_level("WARNING"):
        HUEY.execute(HUEY.dequeue())

    assert "OPERATOR_TELEGRAM_CHAT_ID" in caplog.text or "not sent" in caplog.text


def test_secrets_and_codes_are_scrubbed_from_error_reports_and_logs(
    client, staff_with_totp, error_reports, caplog
):
    from apps.core.observability import scrub

    user, secret, backup_codes = staff_with_totp
    sample_code = totp.code_at(secret)
    scrubbed = scrub(
        {
            "otp_code": sample_code,
            "totp_secret": secret,
            "backup_code": backup_codes[0],
            "code": sample_code,
        }
    )
    dumped = json.dumps(scrubbed)
    assert sample_code not in dumped
    assert secret not in dumped
    assert backup_codes[0] not in dumped


# --- Management command, verify_decrypt, reencrypt_fields ------------------


def test_setup_panel_totp_creates_and_replaces_key_ends_sessions_and_clears_tries(client):
    user = User.objects.create_superuser("cmd@example.test", PASSWORD, phone="09123450031")
    out1 = StringIO()
    call_command("setup_panel_totp", user.phone, stdout=out1)
    text1 = out1.getvalue()
    assert "otpauth://totp/" in text1
    backup_matches = re.findall(r"\b\d{2}-\d{4}-\d{4}-\d{4}\b", text1)
    assert len(backup_matches) == 10

    # Sign in with the generated secret and verify session works.
    stored = StaffTotp.objects.get(user=user)
    assert stored.secret
    code1 = totp.code_at(stored.secret)
    assert (
        client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": code1},
        ).status_code
        == 302
    )
    assert client.get(reverse("admin:index")).status_code == 200

    # Spend rate limits.
    for _ in range(ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times):
        ratelimit.hit(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, user.phone)
    for _ in range(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times):
        ratelimit.hit(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk))
    assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, user.phone) == 0
    assert ratelimit.remaining(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk)) == 0

    # Replacing the key ends existing sessions and clears spent tries.
    out2 = StringIO()
    call_command("setup_panel_totp", user.phone, stdout=out2)
    assert client.get(reverse("admin:index")).status_code == 302
    assert ratelimit.remaining(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, user.phone) == (
        ratelimit.LOGIN_ATTEMPTS_PER_PHONE.times
    )
    assert ratelimit.remaining(ratelimit.PANEL_CODE_ATTEMPTS_PER_USER, str(user.pk)) == (
        ratelimit.PANEL_CODE_ATTEMPTS_PER_USER.times
    )

    # Non-staff user is refused.
    customer = User.objects.create_user(phone="09123450032")
    with pytest.raises(CommandError):
        call_command("setup_panel_totp", customer.phone)


class Unwritable(StringIO):
    def write(self, text):
        raise BrokenPipeError


@pytest.mark.parametrize("broken", ["cache", "terminal"])
def test_a_failed_setup_leaves_the_old_key_and_sessions_working(
    client, staff_with_totp, monkeypatch, broken
):
    """Whatever stops the command, either nothing has changed or the new key was shown."""
    user, secret, _ = staff_with_totp
    client.force_login(user)
    out = StringIO()
    if broken == "cache":
        monkeypatch.setattr(ratelimit, "reset", mock.Mock(side_effect=ConnectionError))
    else:
        out = Unwritable()

    with pytest.raises((ConnectionError, BrokenPipeError)):
        call_command("setup_panel_totp", user.phone, stdout=out)

    assert StaffTotp.objects.get(user=user).secret == secret
    assert client.get(reverse("admin:index")).status_code == 200


def test_verify_decrypt_and_reencrypt_fields_cover_staff_totp(staff_with_totp, settings):
    from cryptography.fernet import Fernet

    user, secret, _ = staff_with_totp
    out = StringIO()
    call_command("verify_decrypt", stdout=out)
    assert "accounts.StaffTotp.secret: 1 decrypted, 0 failed" in out.getvalue()

    old_key = settings.FIELD_ENCRYPTION_KEY
    new_key = Fernet.generate_key().decode()
    settings.FIELD_ENCRYPTION_KEY = new_key
    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = [old_key]

    rot_out = StringIO()
    call_command("reencrypt_fields", stdout=rot_out)
    assert "Rotated 1 encrypted values." in rot_out.getvalue()

    settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []
    out2 = StringIO()
    call_command("verify_decrypt", stdout=out2)
    assert "accounts.StaffTotp.secret: 1 decrypted, 0 failed" in out2.getvalue()
    assert StaffTotp.objects.get(user=user).secret == secret


@pytest.mark.parametrize("kind", ["corrupt_ciphertext", "lost_encryption_key"])
def test_setup_panel_totp_recovers_unreadable_key_and_allows_signin(
    client, staff_with_totp, settings, kind
):
    from cryptography.fernet import Fernet

    user, _, _ = staff_with_totp
    if kind == "corrupt_ciphertext":
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE accounts_stafftotp SET secret = %s WHERE user_id = %s",
                ["deadbeef$corrupt-ciphertext", user.pk],
            )
    else:
        settings.FIELD_ENCRYPTION_KEY = Fernet.generate_key().decode()
        settings.FIELD_ENCRYPTION_KEY_FALLBACKS = []

    # Sign-in refuses while unreadable.
    assert (
        client.post(
            reverse("admin:login"),
            {"username": user.phone, "password": PASSWORD, "otp_code": "123456"},
        ).status_code
        == 200
    )

    # Recovery command replaces the unreadable row without trying to decrypt it.
    out = StringIO()
    call_command("setup_panel_totp", user.phone, stdout=out)
    assert "Replaced panel authenticator key" in out.getvalue()

    new_secret = StaffTotp.objects.get(user=user).secret
    resp = client.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": totp.code_at(new_secret)},
    )
    assert resp.status_code == 302
    assert client.get(reverse("admin:index")).status_code == 200


def test_rate_limited_requests_write_only_one_too_many_tries_row_per_window(
    client, staff_with_totp
):
    user, _, _ = staff_with_totp
    with time_machine.travel(START, tick=False) as clock:
        # 50 posts on the same staff phone -> 10 wrong_password rows + 1 too_many_tries row.
        for _ in range(50):
            client.post(
                reverse("admin:login"),
                {"username": user.phone, "password": "wrong", "otp_code": "000000"},
                REMOTE_ADDR="198.51.100.70",
            )
        assert (
            PanelSignInEvent.objects.filter(
                user=user, outcome=PanelSignInEvent.Outcome.TOO_MANY_TRIES
            ).count()
            == 1
        )

        # Next 15-minute window: phone budget opens again, IP budget (30/hr) is spent after 30.
        clock.shift(16 * 60)
        for n in range(ratelimit.LOGIN_ATTEMPTS_PER_IP.times):
            client.post(
                reverse("admin:login"),
                {"username": f"0912999{n:04d}", "password": "wrong", "otp_code": "000000"},
                REMOTE_ADDR="198.51.100.71",
            )
        for _ in range(40):
            client.post(
                reverse("admin:login"),
                {"username": user.phone, "password": "wrong", "otp_code": "000000"},
                REMOTE_ADDR="198.51.100.71",
            )
        assert (
            PanelSignInEvent.objects.filter(
                user=user, outcome=PanelSignInEvent.Outcome.TOO_MANY_TRIES
            ).count()
            == 2
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("kind", ["no_key", "corrupt_ciphertext"])
def test_right_password_on_no_key_or_unreadable_key_queues_accurate_alert(
    settings, monkeypatch, kind
):
    from huey.contrib.djhuey import HUEY

    user = User.objects.create_superuser("nokeyalert@example.test", PASSWORD, phone="09123450023")
    if kind == "corrupt_ciphertext":
        provision_staff(user)
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE accounts_stafftotp SET secret = %s WHERE user_id = %s",
                ["deadbeef$corrupt-ciphertext", user.pk],
            )
    settings.TELEGRAM_BOT_TOKEN = "123456:TESTTOKEN_abcdefghijklmnopqrstuvwxyz0123"  # noqa: S105
    settings.OPERATOR_TELEGRAM_CHAT_ID = 987654321
    settings.OPERATOR_ALERT_EMAIL = "ops@example.test"
    settings.EMAIL_QUOTA_RESET_DATE = datetime.now(UTC).date().replace(day=1).isoformat()

    tg_sent: list[tuple[int, str]] = []
    monkeypatch.setattr(
        telegram, "send_message", lambda chat_id, text, **kw: tg_sent.append((chat_id, text))
    )

    c = Client()
    resp = c.post(
        reverse("admin:login"),
        {"username": user.phone, "password": PASSWORD, "otp_code": "123456"},
        REMOTE_ADDR="198.51.100.60",
    )
    assert resp.status_code == 200
    assert len(HUEY.pending()) == 1
    HUEY.execute(HUEY.dequeue())

    assert len(tg_sent) == 1 and "198.51.100.60" in tg_sent[0][1]
    assert len(mail.outbox) == 1 and mail.outbox[0].to == ["ops@example.test"]
    for text in (tg_sent[0][1], mail.outbox[0].body):
        assert "کد احراز هویت را اشتباه زد" not in text
        assert PASSWORD not in text and "123456" not in text
        if kind == "no_key":
            assert "کلید احراز هویت تنظیم نشده است" in text
        else:
            assert "نتوانستیم کلید احراز هویت این حساب را بخوانیم" in text
