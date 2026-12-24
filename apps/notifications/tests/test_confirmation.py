import json
import logging
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from queue import Queue
from smtplib import (
    SMTPConnectError,
    SMTPDataError,
    SMTPRecipientsRefused,
    SMTPServerDisconnected,
)
from threading import Event

import pytest
import time_machine
from django.core import mail
from django.core.mail.backends.locmem import EmailBackend
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Product, ProductSection
from apps.cms.models import Page
from apps.core import workers
from apps.core.models import MailAttempt
from apps.notifications import services
from apps.notifications.models import ConfirmationSweep, Notification
from apps.orders.models import Order
from apps.orders.services import OrderLine, place_order
from apps.orders.tests.test_lifecycle_concurrency import in_connection

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("seeded_pages")]


def another_order(plan, index):
    user = User.objects.create_user(f"confirmation{index}@example.test")
    return place_order(user=user, lines=[OrderLine(plan, 1)])


@pytest.mark.parametrize(
    "destination", [r"\/contact/", "&#47;contact/", "&sol;contact/", "&#x2f;contact/"]
)
def test_frozen_texts_stay_on_the_order_and_out_of_the_receipt(
    buyer, plan, policies, settings, destination
):
    # The receipt points to the order page's saved terms instead (owner, 2026-12-01).
    settings.SITE_URL = "https://shop.example.test"
    source = f"[contact]({destination})"
    Product.objects.filter(pk=plan.product_id).update(full_description=source)
    Page.objects.filter(slug="terms").update(body=source)
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    services.discover_confirmations()
    row = Notification.objects.get()
    for body in (row.text_body, row.html_body):
        assert "contact" not in body and "#order-conditions" in body
    order.refresh_from_db()
    assert order.policy_snapshot["terms"]["body"] == source
    assert order.items.get().product_snapshot["full_description"] == source


def test_discovery_freezes_address_and_full_text_without_sensitive_fields(
    buyer, plan, policies, settings
):
    settings.SITE_URL = "https://shop.example.test"
    Product.objects.filter(pk=plan.product_id).update(
        full_description="Saved **Product** [contact](/contact/?a=1&b=2)",
        usage_notes="Saved usage",
        refund_note="Saved refund",
        delivery_note="Saved delivery",
    )
    ProductSection.objects.create(
        product=plan.product, kind="free", title="Saved section", body="Saved section body"
    )
    Page.objects.filter(slug="terms").update(body="Saved terms [refunds](/refunds/)")
    order = place_order(user=buyer, lines=[OrderLine(plan, 2)])
    before = deepcopy(order.policy_snapshot)
    order.items.update(customer_input="INPUT-SENTINEL", cost_snapshot=987654321)
    buyer.email = "changed@example.test"
    buyer.save(update_fields=["email"])
    Product.objects.filter(pk=plan.product_id).update(full_description="CURRENT-PRODUCT")
    Page.objects.update(body="CURRENT-POLICY")
    assert services.discover_confirmations() == 1
    row = Notification.objects.get()
    assert row.recipient == "buyer@example.test" == order.placement_email
    for part in (row.text_body, row.html_body):
        for value in (
            "https://shop.example.test" + reverse("order-detail", args=[order.order_number]),
            "#order-conditions",
            "در انتظار پرداخت",
        ):
            assert value in part
        # The frozen texts stay on the order page; the receipt only points there.
        for value in (
            "Saved usage",
            "Saved refund",
            "Saved delivery",
            "Saved section",
            "Saved terms",
            "https://shop.example.test/refunds/",
            "INPUT-SENTINEL",
            "987654321",
            "CURRENT-PRODUCT",
            "CURRENT-POLICY",
            "changed@example.test",
        ):
            assert value not in part
    assert "<details" not in row.html_body and "<script" not in row.html_body
    assert "۲" in row.text_body and "۴۰۰,۰۰۰" in row.text_body
    order.refresh_from_db()
    assert order.policy_snapshot == before
    assert order.items.first().product_snapshot["full_description"].endswith("(/contact/?a=1&b=2)")
    assert services.discover_confirmations() == 0
    services.send_due_notifications()
    assert mail.outbox[0].to == ["buyer@example.test"]
    assert mail.outbox[0].body == row.text_body
    assert mail.outbox[0].alternatives[0].content == row.html_body
    assert MailAttempt.objects.get().status == "accepted"


def test_historical_orders_rollback_and_replay_never_create_extra_confirmations(buyer, plan):
    import uuid

    old = Order.objects.create(user=buyer, subtotal=0, total_amount=0)
    assert old.placement_email == ""
    with pytest.raises(ValueError), transaction.atomic():
        another_order(plan, 10)
        raise ValueError("rollback")
    key = uuid.uuid4()
    order = place_order(
        user=buyer, lines=[OrderLine(plan, 1)], checkout_id=key, submission_digest="a" * 64
    )
    buyer.email = "later@example.test"
    buyer.save(update_fields=["email"])
    replay = place_order(
        user=buyer, lines=[OrderLine(plan, 1)], checkout_id=key, submission_digest="a" * 64
    )
    assert replay.pk == order.pk and replay.placement_email == "buyer@example.test"
    assert services.discover_confirmations() == 1
    assert not Notification.objects.filter(order=old).exists()
    assert services.discover_confirmations() == 0


def test_one_unrenderable_order_does_not_block_discovery_or_sends(plan, monkeypatch, caplog):
    first = another_order(plan, 1)
    second = another_order(plan, 2)
    original = services.render_confirmation

    def render(order):
        if order.pk == first.pk:
            raise ValueError("SECRET-CONTENT")
        return original(order)

    monkeypatch.setattr(services, "render_confirmation", render)
    with caplog.at_level(logging.ERROR, logger="apps.notifications.services"):
        assert services.discover_confirmations() == 1
    assert services.send_due_notifications() == 1
    assert Notification.objects.get().order_id == second.pk
    records = [r for r in caplog.records if r.name == "apps.notifications.services"]
    assert len(records) == 1
    assert str(first.pk) in records[0].getMessage() and "ValueError" in records[0].getMessage()
    assert "SECRET-CONTENT" not in caplog.text and not records[0].exc_info
    monkeypatch.setattr(services, "render_confirmation", original)
    assert services.discover_confirmations() == 1


def test_a_long_queue_does_not_make_its_program_look_stopped(plan, monkeypatch):
    """Every page called the program off while it was sending: a slow mail service and a few
    messages take longer than the silence it is allowed."""
    for number in range(3):
        another_order(plan, number)
    services.discover_confirmations()
    called_off = []
    with time_machine.travel(timezone.now(), tick=False) as clock:

        def slowly(self, messages):
            called_off.append(workers.is_off(workers.ORDERS))
            clock.shift(120)
            return len(messages)

        monkeypatch.setattr(EmailBackend, "send_messages", slowly)
        assert services.send_due_notifications() == 3
    assert called_off == [False] * 3


@pytest.mark.parametrize(
    "failure, patience",
    [
        # Longer than the nine days the country has been cut off at a time.
        (SMTPDataError(550, b"SECRET-REPLY"), timedelta(days=10)),
        ("zero", timedelta(days=10)),
        # An address the server refuses is not the shop's to repair.
        (SMTPRecipientsRefused({"a": (550, b"SECRET-REPLY")}), timedelta(hours=7, minutes=21)),
    ],
)
def test_a_failed_mail_is_tried_for_as_long_as_it_may_still_go(
    plan, monkeypatch, failure, patience
):
    another_order(plan, 1)
    services.discover_confirmations()

    def fail(self, messages):
        if failure == "zero":
            return 0
        raise failure

    monkeypatch.setattr(EmailBackend, "send_messages", fail)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        for index, delay in enumerate([60, 300, 900, 3600, 21600], 1):
            assert services.send_due_notifications() == 0
            row = Notification.objects.get()
            assert row.attempts == index
            assert "SECRET-REPLY" not in json.dumps(
                {"error": row.last_error_class, "smtp": row.smtp_code}
            )
            assert row.status == "pending"
            assert row.next_attempt_at == timezone.now() + timedelta(seconds=delay)
            clock.shift(delay - 1)
            services.send_due_notifications()
            assert MailAttempt.objects.count() == index
            clock.shift(1)
        while timezone.now() < row.created_at + patience:
            services.send_due_notifications()
            assert Notification.objects.get().next_attempt_at == timezone.now() + timedelta(hours=6)
            clock.shift(timedelta(hours=6))
        services.send_due_notifications()
        given_up = Notification.objects.get()
        assert (given_up.status, given_up.next_attempt_at) == ("failed", None)
        assert given_up.last_attempt_at - row.created_at < patience + timedelta(hours=6)


@pytest.mark.parametrize(
    "failure, tried",
    [
        (TimeoutError("timed out"), 1),
        (ConnectionRefusedError(111, "refused"), 1),
        (SMTPConnectError(421, b"busy"), 1),
        (SMTPServerDisconnected("closed"), 1),
        # An answer about the message in hand: the next one may be taken.
        (SMTPDataError(451, b"later"), 3),
    ],
)
def test_a_mail_server_out_of_reach_ends_the_run_and_costs_the_others_no_attempt(
    plan, monkeypatch, failure, tried
):
    for number in range(3):
        another_order(plan, number)
    services.discover_confirmations()
    original = EmailBackend.open

    def fail(self):
        clock.shift(10)
        raise failure

    with time_machine.travel(timezone.now(), tick=False) as clock:
        monkeypatch.setattr(EmailBackend, "open", fail)
        assert services.send_due_notifications() == 0
        assert MailAttempt.objects.count() == tried
        attempts = Notification.objects.order_by("pk").values_list("attempts", flat=True)
        assert list(attempts) == [1] * tried + [0] * (3 - tried)
        monkeypatch.setattr(EmailBackend, "open", original)
        assert services.send_due_notifications() == 3 - tried
        clock.shift(60)
        assert services.send_due_notifications() == tried
    assert len(mail.outbox) == 3


def test_an_answer_that_is_not_smtp_counts_as_a_try(plan, monkeypatch):
    # A proxy or a filter page on the mail server's address: smtplib gives it the code -1.
    another_order(plan, 1)
    services.discover_confirmations()

    def not_smtp(self):
        raise SMTPConnectError(-1, b"HTTP/1.1 400 Bad Request")

    monkeypatch.setattr(EmailBackend, "open", not_smtp)
    assert services.send_due_notifications() == 0
    row = Notification.objects.get()
    assert (row.status, row.attempts, row.smtp_code) == ("pending", 1, None)
    assert row.last_error_class == "SMTPConnectError"


@pytest.mark.parametrize("missing_baseline", [False, True])
def test_quota_stops_tick_and_shared_cooldown_covers_arrivals_and_retries(
    plan, settings, missing_baseline
):
    with time_machine.travel(timezone.now(), tick=False) as clock:
        reset_date = timezone.now().date().replace(day=1).isoformat()
        settings.EMAIL_QUOTA_RESET_DATE = "" if missing_baseline else reset_date
        if not missing_baseline:
            settings.EMAIL_QUOTA_STARTING_USAGE = 900
        for number in range(3):
            another_order(plan, number)
        services.discover_confirmations()
        later = Notification.objects.last()
        later.next_attempt_at = timezone.now() + timedelta(minutes=1)
        later.save(update_fields=["next_attempt_at"])
        assert services.send_due_notifications() == 0
        assert MailAttempt.objects.filter(status="blocked").count() == 1
        assert not Notification.objects.exclude(attempts=0).exists()
        wait = timezone.now() + timedelta(minutes=15)
        assert ConfirmationSweep.objects.get(pk=1).quota_wait_until == wait
        assert Notification.objects.filter(next_attempt_at=wait).count() == 2
        another_order(plan, 9)
        services.discover_confirmations()
        for _ in range(14):
            clock.shift(60)
            assert services.send_due_notifications() == 0
        assert MailAttempt.objects.count() == 1
        settings.EMAIL_QUOTA_RESET_DATE = reset_date
        settings.EMAIL_QUOTA_STARTING_USAGE = 0
        clock.shift(60)
        assert services.send_due_notifications() == 4
        assert len(mail.outbox) == 4
        assert not Notification.objects.exclude(status="sent", attempts=1).exists()


def test_crash_rolls_back_only_current_row_and_retry_keeps_rendered_parts(plan, monkeypatch):
    another_order(plan, 1)
    another_order(plan, 2)
    services.discover_confirmations()
    original = services.send_templated_email
    calls = 0

    def crash(*args, **kwargs):
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if calls == 2:
            raise SystemExit("worker stopped after SMTP acceptance")
        return result

    monkeypatch.setattr(services, "send_templated_email", crash)
    with pytest.raises(SystemExit):
        services.send_due_notifications()
    assert Notification.objects.filter(status="sent", attempts=1).count() == 1
    assert Notification.objects.filter(status="pending", attempts=0).count() == 1
    monkeypatch.setattr(services, "send_templated_email", original)
    monkeypatch.setattr(
        "apps.core.email.render_email",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not render again")),
    )
    assert services.send_due_notifications() == 1
    assert services.send_due_notifications() == 0
    assert len(mail.outbox) == 3
    assert mail.outbox[1].body == mail.outbox[2].body


def test_a_second_run_does_not_wait_for_the_first_and_shares_its_quota_cooldown(plan, monkeypatch):
    from apps.core.email_log import MailQuotaExceeded

    another_order(plan, 1)
    another_order(plan, 2)
    services.discover_confirmations()
    entered, release, pids = Event(), Event(), Queue()
    calls = []

    def blocked(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(10)
        raise MailQuotaExceeded

    monkeypatch.setattr(services, "send_templated_email", blocked)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(in_connection, pids, services.send_due_notifications)
        assert entered.wait(10)
        second = pool.submit(in_connection, pids, services.send_due_notifications)
        try:
            # Waiting would take the worker's other thread from the bot and the sign-in codes.
            assert second.result(timeout=5) == 0
        finally:
            release.set()
        assert first.result(timeout=10) == 0
    assert services.send_due_notifications() == 0
    assert len(calls) == 1


def test_concurrent_discovery_has_one_unique_row(plan):
    another_order(plan, 1)
    pids = Queue()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: in_connection(pids, services.discover_confirmations), range(2))
        )
    assert sum(results) == 1 and Notification.objects.count() == 1


def test_oversized_saved_conditions_stay_whole_on_the_order_and_out_of_the_receipt(
    buyer, plan, policies
):
    body = "متن کامل شرایط خرید. " * 8000 + "END-SAVED-TEXT"
    Page.objects.filter(slug="terms").update(body=body)
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    services.discover_confirmations()
    row = Notification.objects.get()
    assert len(row.html_body.encode()) < 102 * 1024, "Gmail clips a message past 102 KB"
    assert "END-SAVED-TEXT" not in row.text_body and "END-SAVED-TEXT" not in row.html_body
    order.refresh_from_db()
    assert order.policy_snapshot["terms"]["body"] == body


def test_successful_overlapping_senders_send_one_order_once(plan, monkeypatch):
    another_order(plan, 1)
    services.discover_confirmations()
    entered, release, pids = Event(), Event(), Queue()
    original = services.send_templated_email

    def hold(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(services, "send_templated_email", hold)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(in_connection, pids, services.send_due_notifications)
        assert entered.wait(10)
        second = pool.submit(in_connection, pids, services.send_due_notifications)
        try:
            assert second.result(timeout=5) == 0
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    assert len(mail.outbox) == MailAttempt.objects.count() == 1


def test_a_mail_whose_answer_was_lost_goes_out_once_more_at_most(plan, monkeypatch):
    another_order(plan, 1)
    services.discover_confirmations()
    taken = []
    reach = EmailBackend.open

    def out_of_reach(self):
        raise ConnectionRefusedError(111, "refused")

    def answer_lost(self, messages):
        taken.extend(messages)
        raise SMTPServerDisconnected("private reply")

    monkeypatch.setattr(EmailBackend, "send_messages", answer_lost)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        for opened, hours, status, sent in [
            (reach, 0, "pending", 1),
            # A try that never got through to the server is not the one more.
            (out_of_reach, 1, "pending", 1),
            (reach, 6, "failed", 2),
            (reach, 24, "failed", 2),
        ]:
            monkeypatch.setattr(EmailBackend, "open", opened)
            clock.shift(timedelta(hours=hours))
            assert services.send_due_notifications() == 0
            assert (Notification.objects.get().status, len(taken)) == (status, sent)


def test_uncertain_failure_then_success_reuses_content_and_clears_error(plan, monkeypatch):
    another_order(plan, 1)
    services.discover_confirmations()
    saved = Notification.objects.get()
    original = EmailBackend.send_messages

    def fail(*args, **kwargs):
        raise SMTPServerDisconnected("private reply")

    monkeypatch.setattr(EmailBackend, "send_messages", fail)
    with time_machine.travel(timezone.now(), tick=False) as clock:
        services.send_due_notifications()
        assert MailAttempt.objects.get().status == "uncertain"
        clock.shift(3600)
        monkeypatch.setattr(EmailBackend, "send_messages", original)
        assert services.send_due_notifications() == 1
    row = Notification.objects.get()
    assert row.attempts == 2 and row.status == "sent" and row.last_error_class == ""
    assert mail.outbox[0].body == saved.text_body


def test_task_is_periodic_and_missed_ticks_catch_up(plan):
    from huey.contrib.djhuey import HUEY

    from apps.notifications.tasks import send_order_notifications

    another_order(plan, 1)
    send_order_notifications()
    assert not Notification.objects.exists() and not mail.outbox
    HUEY.execute(HUEY.dequeue())
    assert Notification.objects.get().status == "sent"
    send_order_notifications()
    HUEY.execute(HUEY.dequeue())
    assert len(mail.outbox) == 1


def test_panel_is_read_only_and_shows_waiting_and_failed(client, plan):
    another_order(plan, 1)
    another_order(plan, 2)
    services.discover_confirmations()
    row = Notification.objects.last()
    Notification.objects.filter(pk=row.pk).update(status="failed", next_attempt_at=None)
    url = reverse("admin:notifications_notification_changelist")
    staff = User.objects.create_user("staff@example.test", is_staff=True)
    client.force_login(staff)
    assert client.get(url).status_code == 403
    staff.is_superuser = True
    staff.save(update_fields=["is_superuser"])
    response = client.get(url)
    assert response.status_code == 200
    assert "در انتظار" in response.content.decode() and "ناموفق" in response.content.decode()
    assert (
        client.post(
            reverse("admin:notifications_notification_change", args=[row.pk]),
            {"recipient": "attacker@example.test"},
        ).status_code
        == 403
    )
    assert client.get(reverse("admin:notifications_notification_add")).status_code == 403


def test_a_discounted_receipt_lists_the_subtotal_and_names_the_code(buyer, plan):
    from apps.orders.models import DiscountCode

    DiscountCode.objects.create(code="SAVE10", kind="fixed", value=10000)
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)], discount_code="SAVE10")
    _subject, text, html = services.render_confirmation(order)
    assert "جمع محصولات: " in text and "تومان، با کد SAVE10" in text
    assert "جمع محصولات: " in html and "SAVE10" in html
    plain = place_order(
        user=User.objects.create_user("plain@example.test"), lines=[OrderLine(plan, 1)]
    )
    assert "جمع محصولات" not in services.render_confirmation(plain)[1]
