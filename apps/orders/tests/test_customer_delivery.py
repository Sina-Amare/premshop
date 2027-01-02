import importlib
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from queue import Queue
from unittest.mock import patch

import pytest
import time_machine
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError

from apps.accounts.models import User
from apps.core import email_log, ratelimit, sms
from apps.core.fields import EncryptedTextField
from apps.core.formatting import format_jalali, to_persian_digits
from apps.core.tests.test_sms import smsir as smsir
from apps.orders import models, services
from apps.orders.tests.test_delivery import (
    BANK_REF,
    LINE,
    NOTE,
    VALUE,
    deliver,
    queued,
    staff_with,
)
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection, wait_for_lock
from apps.orders.tests.test_paid_cancellation import cancel
from apps.orders.tests.test_replacement import claim, reject, replace
from apps.payments.models import Refund
from apps.payments.services import record_manual_payment
from apps.payments.tests.test_refund_execution import execute

pytestmark = pytest.mark.django_db(transaction=True)
SESSION = "buyer-session-one"


def proof():
    return importlib.import_module("apps.orders.proof")


def code_from_mail():
    return re.search(r"(?<!\d)\d{6}(?!\d)", mail.outbox[-1].body).group()


def request_code(order, buyer, session=SESSION, ip="127.0.0.1"):
    proof().request_code(order_id=order.pk, actor=buyer, session_key=session, ip=ip)
    return code_from_mail()


def confirm(order, buyer, code, session=SESSION):
    return proof().confirm_code(order_id=order.pk, actor=buyer, session_key=session, code=code)


def verified(order, buyer, session=SESSION):
    assert confirm(order, buyer, request_code(order, buyer, session), session)


def reveal(order, item, buyer, session=SESSION):
    return services.reveal_delivery(
        order_id=order.pk,
        item_id=item.pk,
        actor=buyer,
        ip="127.0.0.1",
        customer_session=session,
    )


def give_phone(order, buyer, phone="09123456789"):
    User.objects.filter(pk=buyer.pk).update(phone=phone)
    models.Order.objects.filter(pk=order.pk).update(placement_phone=phone or "")


def delivered(buyer, plan, operator):
    order, item = queued(buyer, plan, operator)
    deliver(item, operator, note=NOTE)
    return order, item


def urls(order, item):
    return (
        reverse("order-delivery-code", args=[order.order_number]),
        reverse("order-delivery-confirm", args=[order.order_number]),
        reverse("order-delivery-reveal", args=[order.order_number, item.pk]),
    )


def test_frozen_email_proof_reveals_current_delivery_and_logs_before_decrypting(
    buyer, plan, operator, mailoutbox
):
    order, item = delivered(buyer, plan, operator)
    User.objects.filter(pk=buyer.pk).update(email="new-holder@example.test")
    buyer.refresh_from_db()
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)
    code = request_code(order, buyer)
    assert mailoutbox[-1].to == [order.placement_email]
    assert VALUE not in mailoutbox[-1].body and NOTE not in mailoutbox[-1].body
    assert confirm(order, buyer, code)
    original, seen = EncryptedTextField.from_db_value, []

    def watched(self, value, expression, conn):
        seen.append(models.CredentialAccessLog.objects.filter(source="customer").count())
        return original(self, value, expression, conn)

    with patch.object(EncryptedTextField, "from_db_value", watched):
        content = reveal(order, item, buyer)
    assert content.lines == (LINE,) and content.note == NOTE and seen == [1, 1]
    row = models.CredentialAccessLog.objects.get()
    assert (row.source, row.target, row.user_id) == ("customer", "delivery", buyer.pk)
    assert VALUE not in repr(content)
    assert not confirm(order, buyer, code)
    assert VALUE in reveal(order, item, buyer).lines[0].value
    assert models.CredentialAccessLog.objects.count() == 2


@pytest.mark.parametrize("status", list(models.OrderItem.Status.values))
def test_customer_state_gate_does_not_change_staff_reveal(buyer, plan, operator, status):
    order, item = delivered(buyer, plan, operator)
    verified(order, buyer)
    if status in ("CANCELLED", "REFUNDED"):
        claim(item, operator)
        cancel(item, operator, "warranty_refund")
        if status == "REFUNDED":
            execute(order, list(Refund.objects.filter(order_item=item)), operator)
    else:
        models.OrderItem.objects.filter(pk=item.pk).update(status=status)
    if status in ("DELIVERED", "REPLACEMENT_REQUESTED"):
        assert reveal(order, item, buyer).lines == (LINE,)
    else:
        assert reveal(order, item, buyer) is None
        assert not models.CredentialAccessLog.objects.exists()
    assert services.reveal_delivery(
        order_id=order.pk, item_id=item.pk, actor=operator, ip=None
    ).lines == (LINE,)
    assert models.CredentialAccessLog.objects.latest("pk").source == "panel"


def test_proof_is_bound_to_owner_order_and_session(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    other = User.objects.create_user("other@gmail.com")
    code = request_code(order, buyer)
    with pytest.raises(PermissionDenied):
        request_code(order, other)
    assert not confirm(order, buyer, code, "other-session")
    assert confirm(order, buyer, code)
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer, "other-session")
    second = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    with pytest.raises(PermissionDenied):
        reveal(second, item, buyer)
    User.objects.filter(pk=buyer.pk).update(is_active=False)
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)


def test_no_code_goes_out_before_anything_is_delivered(buyer, plan, operator, mailoutbox):
    order, item = queued(buyer, plan, operator)
    mailoutbox.clear()
    with pytest.raises(ValidationError):
        request_code(order, buyer)
    assert not mailoutbox

    cache.clear()
    deliver(item, operator)
    assert request_code(order, buyer)


def test_blank_frozen_email_does_not_use_a_later_contact(buyer, plan, operator, mailoutbox):
    order, item = delivered(buyer, plan, operator)
    models.Order.objects.filter(pk=order.pk).update(placement_email="")
    with pytest.raises(ValidationError):
        request_code(order, buyer)
    assert not mailoutbox
    client = Client()
    client.force_login(buyer)
    body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()
    assert "data-delivery-recovery" in body and "order-delivery-code" not in body
    assert VALUE not in body


def test_codes_and_proofs_expire_and_five_wrong_guesses_spend_a_code(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    now = timezone.now()
    with time_machine.travel(now, tick=False):
        code = request_code(order, buyer)
        for _ in range(4):
            assert not confirm(order, buyer, "not-a-code")
        for typed in ("not-a-code", code):
            with pytest.raises(ValidationError, match="باطل شد"):
                confirm(order, buyer, typed)
    with time_machine.travel(now + timedelta(seconds=61), tick=False):
        code = request_code(order, buyer)
    with time_machine.travel(now + timedelta(seconds=662), tick=False):
        assert not confirm(order, buyer, code)
        code = request_code(order, buyer)
        assert confirm(order, buyer, code)
    with time_machine.travel(now + timedelta(seconds=1263), tick=False):
        with pytest.raises(PermissionDenied):
            reveal(order, item, buyer)


def test_concurrent_confirmation_consumes_once(buyer, plan, operator):
    order, _ = delivered(buyer, plan, operator)
    code = request_code(order, buyer)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda _: in_connection(Queue(), lambda: confirm(order, buyer, code)), range(2)
            )
        )
    assert sorted(outcomes) == [False, True]


def test_resend_replaces_code_without_disclosing_it_or_activating_a_failed_send(
    buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    now = timezone.now()
    with (
        time_machine.travel(now, tick=False),
        patch("apps.accounts.otp._new_code", return_value="123456"),
    ):
        first = request_code(order, buyer)
    with time_machine.travel(now + timedelta(seconds=61), tick=False):
        with patch("apps.accounts.otp._new_code", return_value="654321"):
            second = request_code(order, buyer)
        assert not confirm(order, buyer, first)
        from apps.accounts import otp

        subject = proof()._subject(order, SESSION)
        issuance = cache.get(otp._key(subject))
        record = cache.get(otp._record_key(subject, issuance))
        assert record["digest"] == otp._digest(second)
        assert all(value != second for value in record.values())
    with time_machine.travel(now + timedelta(seconds=122), tick=False):
        with patch("apps.orders.proof.send_templated_email", return_value=0):
            with pytest.raises(ValidationError, match="ارسال کد ناموفق بود"):
                request_code(order, buyer)
        assert confirm(order, buyer, second)


def test_cache_failure_during_confirmation_cannot_grant_proof(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    code = request_code(order, buyer)
    with patch("apps.orders.proof.cache.set", side_effect=RuntimeError("cache failed")):
        with pytest.raises(RuntimeError):
            confirm(order, buyer, code)
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)
    assert not confirm(order, buyer, code)


def test_a_reveal_waiting_for_replacement_reads_only_the_committed_new_set(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    verified(order, buyer)
    claim(item, operator)
    pids = Queue()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            User.objects.select_for_update(no_key=True).get(pk=buyer.pk)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                holder = cursor.fetchone()[0]
            future = pool.submit(in_connection, pids, lambda: reveal(order, item, buyer))
            wait_for_lock(pids.get(timeout=5), holder)
            replace(item, operator)
        assert VALUE not in future.result(timeout=10).lines[0].value
    assert models.CredentialAccessLog.objects.count() == 1


def test_a_limited_delivery_code_can_only_be_reused_in_the_same_browser_session(
    buyer, plan, operator
):
    order, _ = delivered(buyer, plan, operator)
    code = request_code(order, buyer)
    with pytest.raises(ValidationError, match="همین الان برای این سفارش کد گرفتید"):
        request_code(order, buyer, session="other-session")
    assert not confirm(order, buyer, code, session="other-session")
    assert confirm(order, buyer, code)


def test_five_wrong_delivery_codes_say_that_the_code_is_gone(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    code_url, confirm_url, _ = urls(order, item)
    client = Client()
    client.force_login(buyer)

    def typed(code):
        return client.post(confirm_url, {"code": code}, HTTP_ACCEPT="application/json").json()

    client.post(code_url)
    code = re.search(r"(?<!\d)\d{6}(?!\d)", mail.outbox[-1].body).group()
    wrong = "000000" if code != "000000" else "111111"
    assert all("کد اشتباه است" in typed(wrong)["error"] for _ in range(4))
    gone = "کد بعد از ۵ بار اشتباه باطل شد. کد جدید بگیرید."
    assert typed(wrong)["error"] == gone
    assert typed(code)["error"] == gone, "the right code was called wrong"

    again = client.post(code_url).content.decode()
    assert "همان کد را وارد کنید" not in again, "sent back to a code that no longer works"
    assert "کد قبلی بعد از ۵ بار اشتباه باطل شد. تا یک دقیقه صبر کنید و کد جدید بگیرید." in again
    with time_machine.travel(timezone.now() + timedelta(seconds=61), tick=False):
        assert client.post(code_url).status_code == 302


def refusal(order, actor) -> str:
    # The message itself: str() of a ValidationError escapes the zero-width non-joiner.
    with pytest.raises(ValidationError) as refused:
        request_code(order, actor)
    return str(refused.value.messages[0])


def test_request_budgets_cover_account_order_and_ip(buyer, plan, operator):
    """Each limit answers in words that fit it: a second order that never had a code is not
    told to enter its last one."""
    order, _ = delivered(buyer, plan, operator)
    second = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])
    now = timezone.now()
    with time_machine.travel(now, tick=False):
        request_code(order, buyer)
        assert "حتی برای سفارش‌های مختلف" in refusal(second, buyer)
        assert "همین الان برای این سفارش کد گرفتید" in refusal(order, buyer)
    for minute in range(1, 5):
        with time_machine.travel(now + timedelta(minutes=minute * 2), tick=False):
            request_code(order, buyer)
    with time_machine.travel(now + timedelta(minutes=11), tick=False):
        assert "برای این سفارش در یک ساعت فقط ۵ بار" in refusal(order, buyer)
        assert "برای همه‌ی سفارش‌هایتان روی هم" in refusal(second, buyer)
    cache.clear()
    for number in range(10):
        account = User.objects.create_user(f"buyer{number}@example.test")
        purchase, _ = delivered(account, plan, operator)
        request_code(purchase, account)
    assert "از این شبکه" in refusal(order, buyer)


@pytest.mark.parametrize("failure", ["refused", "error", "cache"])
def test_failed_send_or_cache_grants_nothing(buyer, plan, operator, failure):
    order, item = delivered(buyer, plan, operator)
    target = (
        "apps.orders.proof.cache.set"
        if failure == "cache"
        else "apps.orders.proof.send_templated_email"
    )
    error = RuntimeError("transport failed")
    with patch(target, **({"return_value": 0} if failure == "refused" else {"side_effect": error})):
        with pytest.raises((ValidationError, RuntimeError)):
            request_code(order, buyer)
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)


def test_newest_set_only_and_deleted_unreadable_states(buyer, plan, operator, settings):
    order, item = delivered(buyer, plan, operator)
    verified(order, buyer)
    claim(item, operator)
    replace(item, operator, note="new note")
    content = reveal(order, item, buyer)
    assert VALUE not in content.lines[0].value and content.note == "new note"
    before = models.CredentialAccessLog.objects.count()
    original_key = settings.FIELD_ENCRYPTION_KEY
    settings.FIELD_ENCRYPTION_KEY = ""
    with pytest.raises(ImproperlyConfigured):
        reveal(order, item, buyer)
    assert models.CredentialAccessLog.objects.count() == before
    settings.FIELD_ENCRYPTION_KEY = original_key
    models.Delivery.objects.filter(order_item=item).delete()
    assert reveal(order, item, buyer) is None


def test_order_gets_mask_without_loading_encrypted_fields_and_post_requires_proof(
    buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    with patch.object(EncryptedTextField, "from_db_value", side_effect=AssertionError("decrypted")):
        # Support identifiers have their own logged-in display, independent of delivery masking.
        with patch("apps.orders.views.OrderSupportIdentifier.objects.filter") as identifiers:
            identifiers.return_value.first.return_value = None
            response = client.get(reverse("order-detail", args=[order.order_number]))
    assert VALUE not in response.content.decode() and NOTE not in response.content.decode()
    assert "data-delivery-masked" in response.content.decode()
    request_url, confirm_url, reveal_url = urls(order, item)
    unproved = client.post(reveal_url)
    assert unproved.status_code == 302 and VALUE not in unproved.content.decode()
    assert client.post(request_url).status_code == 302
    code = code_from_mail()
    assert client.post(confirm_url, {"code": code}).status_code == 302
    response = client.post(reveal_url, HTTP_ACCEPT_ENCODING="gzip")
    assert response.status_code == 200 and VALUE in response.content.decode()
    assert response.headers["Content-Encoding"] == "identity"
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["Referrer-Policy"] == "same-origin"
    assert (
        VALUE not in client.get(reverse("order-detail", args=[order.order_number])).content.decode()
    )


def test_the_buyer_reads_until_when_the_details_are_kept(buyer, plan, operator):
    plan.product.warranty = "none"
    plan.product.save()
    order, item = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    page = reverse("order-detail", args=[order.order_number])
    request_url, confirm_url, reveal_url = urls(order, item)
    last = timezone.localdate() + timedelta(days=29)
    said = f"این اطلاعات تا پایان {format_jalali(last)} اینجا می‌ماند و بعد حذف می‌شود."
    assert said in client.get(page).content.decode()
    client.post(request_url)
    client.post(confirm_url, {"code": code_from_mail()})
    assert said in client.post(reveal_url).content.decode()
    # The page keeps its word: still there that night, gone the next.
    assert services.delete_expired_details(today=last) == 0
    # An open request holds the details for as long as it takes, so no day is promised.
    claim(item, operator)
    for body in (client.get(page), client.post(reveal_url)):
        assert "data-kept-until" not in body.content.decode()
    reject(item, operator)
    assert services.delete_expired_details(today=last + timedelta(days=1)) == 1
    assert said not in client.get(page).content.decode()


def test_the_details_open_in_the_order_page_itself(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    request_url, confirm_url, reveal_url = urls(order, item)
    client.post(request_url)
    client.post(confirm_url, {"code": code_from_mail()})

    body = client.post(reveal_url).content.decode()

    nav = re.search(r'<nav class="crumbs".*?</nav>', body, re.S).group(0)
    assert re.findall(r'<a [^>]*href="([^"]+)"', nav) == [
        "/",
        reverse("account"),
        reverse("order-list"),
    ]
    section = body.split('id="order-delivery"', 1)[1].split("</section>", 1)[0]
    assert section.startswith(' aria-labelledby="order-delivery-title" data-open>')
    assert VALUE in section and body.count(VALUE) == 1


@pytest.mark.parametrize("method", ["get", "put", "delete"])
def test_customer_actions_are_post_only_and_owner_only(buyer, plan, operator, method):
    order, item = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    for url in urls(order, item):
        answer = getattr(client, method)(url)
        # The address of a shown delivery may be opened again after signing in: it leads to the order.
        if method == "get" and url.endswith("/delivery/"):
            assert answer.status_code == 302
            assert answer.url.startswith(reverse("order-detail", args=[order.order_number]))
        else:
            assert answer.status_code == 405
    client.force_login(User.objects.create_user("stranger@example.test"))
    for url in urls(order, item):
        response = client.post(url)
        assert response.status_code == 404 and VALUE not in response.content.decode()
        assert "no-store" in response.headers["Cache-Control"]
    assert not models.CredentialAccessLog.objects.exists()


def test_csrf_and_redaction_on_a_failed_reveal(buyer, plan, operator, settings, caplog):
    order, item = delivered(buyer, plan, operator)
    client = Client(enforce_csrf_checks=True)
    client.force_login(buyer)
    for url in urls(order, item):
        response = client.post(url, {"code": "123456"}, secure=True)
        assert response.status_code == 403 and "no-store" in response.headers["Cache-Control"]
    ordinary = Client(raise_request_exception=False)
    ordinary.force_login(buyer)
    verified(order, buyer, ordinary.session.session_key)
    settings.DEBUG = False
    with patch("apps.orders.services.DeliveryContent", side_effect=RuntimeError("render failed")):
        response = ordinary.post(urls(order, item)[2])
    assert response.status_code == 500 and VALUE not in response.content.decode()
    assert VALUE not in caplog.text and NOTE not in caplog.text
    assert not models.CredentialAccessLog.objects.exists()


def link_before_order(buyer, order):
    buyer.telegram_id = 88776655
    buyer.telegram_linked_at = order.created_at - timedelta(days=1)
    buyer.save(update_fields=["telegram_id", "telegram_linked_at"])


def start_recovery(order, operator, email="recovered@gmail.com"):
    with patch("apps.orders.proof.telegram.send_message", return_value={"message_id": 4}) as sent:
        proof().start_recovery(order_id=order.pk, actor=operator, email=email)
    assert sent.call_args.args[0] == 88776655
    text = sent.call_args.args[1]
    assert VALUE not in text and NOTE not in text
    return re.search(r"(?<!\d)\d{6}(?!\d)", text).group()


def finish_recovery(order, operator, code, email="recovered@gmail.com"):
    return proof().finish_recovery(order_id=order.pk, actor=operator, email=email, code=code)


def test_recovery_challenge_authorizes_one_order_address_then_requires_its_email_code(
    buyer, plan, operator, mailoutbox
):
    order, item = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    verified(order, buyer)
    original_email = order.placement_email
    code = start_recovery(order, operator)
    assert proof().email_for(order)[0] == original_email
    assert finish_recovery(order, operator, code)
    assert not finish_recovery(order, operator, code)
    order.refresh_from_db()
    assert order.placement_email == original_email
    row = models.OrderEmailRecovery.objects.get()
    assert row.operator_id == operator.pk and row.telegram_id == buyer.telegram_id
    assert row.email == "recovered@gmail.com" and row.created_at is not None
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)
    with time_machine.travel(timezone.now() + timedelta(seconds=61), tick=False):
        verified(order, buyer)
        assert mailoutbox[-1].to == ["recovered@gmail.com"]
        assert reveal(order, item, buyer).lines == (LINE,)
    assert "delivery_code" in email_log.PROTECTED


def test_blank_email_recovery_invalidates_an_unconfirmed_code_and_needs_email_confirmation(
    buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    old_code = request_code(order, buyer)
    link_before_order(buyer, order)
    recovery_code = start_recovery(order, operator)
    assert finish_recovery(order, operator, recovery_code)
    assert not confirm(order, buyer, old_code)
    models.Order.objects.filter(pk=order.pk).update(placement_email="")
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)
    with time_machine.travel(timezone.now() + timedelta(seconds=61), tick=False):
        verified(order, buyer)
        assert reveal(order, item, buyer).lines == (LINE,)


def test_concurrent_recovery_appends_one_audit_row(buyer, plan, operator):
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    code = start_recovery(order, operator)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda _: in_connection(Queue(), lambda: finish_recovery(order, operator, code)),
                range(2),
            )
        )
    assert sorted(outcomes) == [False, True]
    assert models.OrderEmailRecovery.objects.count() == 1


@pytest.mark.parametrize("changed", ["absent", "new", "unlink", "relink", "operator", "email"])
def test_recovery_refuses_missing_new_or_changed_link_and_wrong_operator_or_address(
    buyer, plan, operator, changed
):
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    code = start_recovery(order, operator)
    actor, email = operator, "recovered@gmail.com"
    if changed == "absent":
        buyer.telegram_id = None
    elif changed == "new":
        buyer.telegram_linked_at = order.created_at + timedelta(seconds=1)
    elif changed == "unlink":
        buyer.telegram_linked_at = None
    elif changed == "relink":
        buyer.telegram_linked_at -= timedelta(seconds=1)
    elif changed == "operator":
        actor = User.objects.create_superuser("second-operator@example.test")
    else:
        email = "other@gmail.com"
    buyer.save(update_fields=["telegram_id", "telegram_linked_at"])
    if changed in ("absent", "new", "unlink"):
        with pytest.raises(ValidationError):
            finish_recovery(order, actor, code, email)
    else:
        assert not finish_recovery(order, actor, code, email)
    assert not models.OrderEmailRecovery.objects.exists()


def test_recovery_expiry_guess_budget_permissions_and_send_failure(buyer, plan, operator):
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    for actor in (buyer, staff_with("view_order", "view_orderitem")):
        with pytest.raises(PermissionDenied):
            proof().start_recovery(order_id=order.pk, actor=actor, email="recovered@gmail.com")
    now = timezone.now()
    with time_machine.travel(now, tick=False):
        code = start_recovery(order, operator)
        for _ in range(5):
            assert not finish_recovery(order, operator, "bad")
        assert not finish_recovery(order, operator, code)
    with time_machine.travel(now + timedelta(minutes=2), tick=False):
        code = start_recovery(order, operator)
    with time_machine.travel(now + timedelta(minutes=13), tick=False):
        assert not finish_recovery(order, operator, code)
        with patch("apps.orders.proof.telegram.send_message", side_effect=RuntimeError("failed")):
            with pytest.raises(ValidationError, match="ارسال کد تغییر ایمیل در تلگرام ناموفق بود"):
                proof().start_recovery(order_id=order.pk, actor=operator, email="new@gmail.com")
    assert not models.OrderEmailRecovery.objects.exists()


def test_recovery_telegram_message_preserves_conditional_support_sharing_exception(
    buyer, plan, operator
):
    """Unlike sign-in and delivery codes, the recovery code may be sent to support only
    when the buyer requested the email change and the shown new address is right."""
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    sent = []
    with patch(
        "apps.orders.proof.telegram.send_message",
        side_effect=lambda chat_id, text, **kw: (sent.append((chat_id, text)), {"message_id": 1})[
            1
        ],
    ):
        proof().start_recovery(order_id=order.pk, actor=operator, email="buyer.new@gmail.com")
    assert len(sent) == 1
    chat_id, text = sent[0]
    assert chat_id == buyer.telegram_id
    assert to_persian_digits(order.order_number) in text
    assert "buyer.new@gmail.com" in text
    assert "اگر خودتان از پشتیبانی خواسته‌اید ایمیل این سفارش عوض شود" in text
    assert "ایمیل بالا درست است" in text
    assert "این کد را برای پشتیبانی بفرستید؛ وگرنه آن را به کسی ندهید." in text
    assert "تا ۱۰ دقیقه اعتبار دارد." in text
    assert "کد ورود به سایت را برای پشتیبانی نفرستید." in text


def test_recovery_rechecks_link_after_transport_and_command_never_prints_code(
    buyer, plan, operator, capsys
):
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)

    def changed(*args):
        User.objects.filter(pk=buyer.pk).update(telegram_linked_at=timezone.now())
        return {"message_id": 5}

    with patch("apps.orders.proof.telegram.send_message", side_effect=changed):
        with pytest.raises(ValidationError):
            proof().start_recovery(order_id=order.pk, actor=operator, email="new@gmail.com")
    link_before_order(buyer, order)
    with time_machine.travel(timezone.now() + timedelta(seconds=61), tick=False):
        code = start_recovery(order, operator)
        out = StringIO()
        with patch(
            "apps.orders.management.commands.recover_order_email.getpass", return_value=code
        ):
            call_command(
                "recover_order_email",
                order.order_number,
                operator_id=operator.pk,
                email="recovered@gmail.com",
                confirm=True,
                stdout=out,
            )
    assert code not in out.getvalue() and code not in capsys.readouterr().out
    assert models.OrderEmailRecovery.objects.count() == 1


def test_source_migration_backfills_existing_rows_and_reverses(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    services.reveal_delivery(order_id=order.pk, item_id=item.pk, actor=operator, ip=None)
    executor = MigrationExecutor(connection)
    newest = executor.loader.graph.leaf_nodes()
    previous = ("orders", "0020_input_ladder")
    try:
        executor.migrate([previous])
        executor = MigrationExecutor(connection)
        executor.migrate(newest)
        assert models.CredentialAccessLog.objects.get().source == "panel"
        executor = MigrationExecutor(connection)
        executor.migrate([previous])
        with connection.cursor() as cursor:
            cursor.execute("SELECT COUNT(*) FROM orders_credentialaccesslog")
            assert cursor.fetchone()[0] == 1
    finally:
        MigrationExecutor(connection).migrate(newest)


def test_reveal_for_a_purchase_still_in_the_queue_does_not_call_it_cancelled(buyer, plan, operator):
    plan.telegram_required, plan.input_type, plan.max_quantity = False, "none", 2
    plan.save()
    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 2)])
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=BANK_REF
    )
    first, item = order.items.order_by("pk")
    deliver(first, operator)
    models.CredentialAccessLog.objects.all().delete()
    client = Client()
    client.force_login(buyer)
    verified(order, buyer, client.session.session_key)

    response = client.post(urls(order, item)[2])
    assert response.status_code == 200
    body = response.content.decode()
    assert "در حال آماده‌سازی" in body and VALUE not in body
    assert "این خرید لغو شده است" not in body
    assert not models.CredentialAccessLog.objects.exists()


def test_a_lapsed_proof_sends_the_buyer_back_to_ask_for_a_new_code(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    client = Client()
    client.force_login(buyer)
    now = timezone.now()
    with time_machine.travel(now, tick=False):
        verified(order, buyer, client.session.session_key)
    with time_machine.travel(now + timedelta(seconds=601), tick=False):
        response = client.post(urls(order, item)[2], follow=True)
    detail = reverse("order-detail", args=[order.order_number])
    assert response.redirect_chain == [(detail + "#order-delivery", 302)]
    body = response.content.decode()
    assert "مهلت دیدن اطلاعات تحویل تمام شد." in body and urls(order, item)[0] in body
    assert VALUE not in body and not models.CredentialAccessLog.objects.exists()


def test_the_panel_history_says_whether_the_buyer_or_staff_revealed(buyer, plan, operator):
    order, item = delivered(buyer, plan, operator)
    verified(order, buyer)
    reveal(order, item, buyer)
    services.reveal_delivery(order_id=order.pk, item_id=item.pk, actor=operator, ip=None)
    client = Client()
    client.force_login(operator)
    response = client.get(reverse("admin:orders_order_change", args=[order.pk]))
    history = response.content.decode().split('id="input-access-history"')[1]
    assert "مشتری" in history and "پنل" in history


def test_the_code_email_names_its_order(buyer, plan, operator, mailoutbox):
    order, _ = delivered(buyer, plan, operator)
    request_code(order, buyer)
    number = to_persian_digits(order.order_number)
    assert number in mailoutbox[-1].subject and number in mailoutbox[-1].body


@pytest.mark.parametrize("stage", ["start", "finish"])
def test_gm_recovery_rejects_a_non_gmail_address_before_side_effects(buyer, plan, operator, stage):
    order, _ = delivered(buyer, plan, operator)
    link_before_order(buyer, order)
    kwargs = {"order_id": order.pk, "actor": operator, "email": "buyer@outlook.com"}

    with (
        patch("apps.orders.proof.telegram.send_message") as sent,
        patch("apps.orders.proof.otp.consume", return_value={}) as consume,
    ):
        with pytest.raises(ValidationError) as invalid:
            if stage == "start":
                proof().start_recovery(**kwargs)
            else:
                proof().finish_recovery(**kwargs, code="test-code")

    assert invalid.value.messages == ["ایمیل Gmail را کامل و به شکل name@gmail.com وارد کنید."]
    sent.assert_not_called()
    consume.assert_not_called()
    assert not models.OrderEmailRecovery.objects.filter(order=order).exists()


def test_gm_still_sends_a_reveal_code_to_a_stored_non_gmail_address(
    buyer, plan, operator, mailoutbox
):
    order, _ = delivered(buyer, plan, operator)
    models.Order.objects.filter(pk=order.pk).update(placement_email="stored@outlook.com")

    code = request_code(order, buyer)

    assert mailoutbox[-1].to == ["stored@outlook.com"]
    assert confirm(order, buyer, code)


@pytest.mark.parametrize(
    ("email", "phone", "offered"),
    [
        ("buyer@gmail.com", "09123456789", {"email", "sms"}),
        ("", "09123456789", {"sms"}),
        ("buyer@gmail.com", None, {"email"}),
        ("", None, set()),
    ],
)
def test_the_code_goes_to_the_order_email_or_the_account_phone_only(
    buyer, plan, operator, email, phone, offered
):
    order, _ = delivered(buyer, plan, operator)
    models.Order.objects.filter(pk=order.pk).update(placement_email=email)
    give_phone(order, buyer, phone)
    client = Client()
    client.force_login(buyer)

    body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()

    assert set(re.findall(r'name="channel" value="(\w+)"', body)) == offered
    guidance = re.search(r"<p [^>]*data-delivery-recovery>(.*?)</p>", body, re.S)
    assert bool(guidance) == (not offered) and "Gmail" not in body.partition("order-delivery")[2]
    for channel in {"email", "sms"} - offered:
        with pytest.raises(ValidationError):
            proof().request_code(
                order_id=order.pk, actor=buyer, session_key=SESSION, ip="127.0.0.1", channel=channel
            )


def test_a_code_by_sms_opens_the_delivery_and_a_new_number_closes_it(
    buyer, plan, operator, settings
):
    settings.SMS_BACKEND = "fake"
    sms.outbox.clear()
    order, item = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    buyer.refresh_from_db()

    proof().request_code(
        order_id=order.pk, actor=buyer, session_key=SESSION, ip="127.0.0.1", channel="sms"
    )

    phone, text = sms.outbox[-1]
    assert phone == "09123456789" and VALUE not in text
    assert confirm(order, buyer, re.search(r"(?<!\d)\d{6}(?!\d)", text).group())
    assert reveal(order, item, buyer).lines == (LINE,)
    User.objects.filter(pk=buyer.pk).update(phone="09120000000")
    with pytest.raises(PermissionDenied):
        reveal(order, item, buyer)


def test_a_refused_sms_keeps_no_code_and_logs_why_without_the_number(
    buyer, plan, operator, settings, caplog
):
    order, _ = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    with patch("apps.core.sms.send_code", side_effect=sms.SmsNotSent(503, 7)):
        with pytest.raises(ValidationError, match="ارسال پیامک ناموفق بود"):
            proof().request_code(
                order_id=order.pk, actor=buyer, session_key=SESSION, ip="127.0.0.1", channel="sms"
            )
    assert not confirm(order, buyer, "000000")
    assert "delivery code SMS not sent: HTTP 503, SMS.ir status 7" in caplog.text
    assert "09123456789" not in caplog.text


def test_a_delivery_sms_with_no_clear_answer_keeps_its_code_and_may_be_late(
    buyer, plan, operator, smsir, caplog
):
    order, item = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    code_url, confirm_url, _ = urls(order, item)
    client = Client()
    client.force_login(buyer)
    smsir.error = TimeoutError()

    response = client.post(code_url, {"channel": "sms"})

    assert response.status_code == 302, "the buyer was told that nothing was sent"
    card = client.get(response.url).content.decode().partition('id="order-delivery"')[2]
    assert "ممکن است پیامک کد" in card and "پیامک کردیم" not in card
    assert ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop") == 299
    assert "09123456789" not in caplog.text
    code = re.search(r"\d{6}", smsir.calls[-1][2]["messageText"]).group()
    confirmed = client.post(confirm_url, {"code": code}, HTTP_ACCEPT="application/json")
    assert confirmed.json()["ok"] is True


def test_a_delivered_order_opens_without_the_cache_but_keeps_its_content_shut(
    buyer, plan, operator
):
    order, item = delivered(buyer, plan, operator)
    code_url, _, reveal_url = urls(order, item)
    client = Client()
    client.force_login(buyer)
    with patch("apps.orders.proof.cache.get", side_effect=RedisConnectionError("refused")):
        page = client.get(reverse("order-detail", args=[order.order_number]))
        revealed = client.post(reveal_url)

    assert page.status_code == 200
    assert code_url in page.content.decode() and VALUE not in page.content.decode()
    assert revealed.status_code == 503 and VALUE not in revealed.content.decode()


@pytest.mark.parametrize("channel", ["email", "sms"])
def test_a_code_sent_as_the_order_changed_asks_for_a_new_one(
    buyer, plan, operator, settings, channel
):
    settings.SMS_BACKEND = "fake"
    order, _ = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    subjects = iter(["order-delivery:before", "order-delivery:after"])
    with patch.object(proof(), "_subject", side_effect=lambda *args: next(subjects)):
        with pytest.raises(ValidationError, match="کد جدیدی بگیرید") as refused:
            proof().request_code(
                order_id=order.pk, actor=buyer, session_key=SESSION, ip="127.0.0.1", channel=channel
            )
    assert "فرستاده نشد" not in refused.value.messages[0]


def test_the_digit_boxes_get_a_json_answer_and_the_sms_notice_lands_in_the_card(
    buyer, plan, operator, settings
):
    settings.SMS_BACKEND = "fake"
    sms.outbox.clear()
    order, item = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    code_url, confirm_url, _ = urls(order, item)
    client = Client()
    client.force_login(buyer)

    sent = client.post(code_url, {"channel": "sms"})
    page = client.get(sent.url).content.decode()
    assert (
        "کد را به شماره‌ی \N{LEFT-TO-RIGHT ISOLATE}۰۹۱۲•••۶۷۸۹\N{POP DIRECTIONAL ISOLATE} پیامک کردیم."
        in page.partition('id="order-delivery"')[2]
    )
    assert "09123456789" not in page

    wrong = client.post(confirm_url, {"code": "x"}, HTTP_ACCEPT="application/json")
    assert wrong.status_code == 400 and wrong.json()["ok"] is False
    assert "کد اشتباه است" in wrong.json()["error"]
    code = re.search(r"(?<!\d)\d{6}(?!\d)", sms.outbox[-1][1]).group()
    right = client.post(confirm_url, {"code": code}, HTTP_ACCEPT="application/json")
    detail = reverse("order-detail", args=[order.order_number])
    assert right.json() == {"ok": True, "next": detail + "#order-delivery"}


def test_unlock_comes_first_and_its_notices_stay_in_the_delivery_card(
    buyer, plan, operator, mailoutbox
):
    order, item = delivered(buyer, plan, operator)
    code_url, confirm_url, reveal_url = urls(order, item)
    client = Client()
    client.force_login(buyer)

    def card(body):
        return body.partition('id="order-delivery"')[2].partition("</section>")[0]

    page = client.get(reverse("order-detail", args=[order.order_number])).content.decode()
    assert card(page).index(code_url) < card(page).index("data-delivery-item")

    sent = client.post(code_url)
    assert sent.url.endswith("#order-delivery")
    page = client.get(sent.url).content.decode()
    email = order.placement_email
    sent_line = (
        f"کد را به ایمیل \N{LEFT-TO-RIGHT ISOLATE}{email[:1]}•••@{email.partition('@')[2]}"
        "\N{POP DIRECTIONAL ISOLATE} فرستادیم."
    )
    assert page.count(sent_line) == 1
    assert sent_line in card(page)

    wrong = client.post(confirm_url, {"code": "wrong"})
    assert wrong.status_code == 400
    page = wrong.content.decode()
    assert page.count("کد اشتباه است") == 1 and "کد اشتباه است" in card(page)

    lapsed = client.post(reveal_url)
    assert lapsed.url.endswith("#order-delivery")
    page = client.get(lapsed.url).content.decode()
    assert page.count(proof().LAPSED) == 1 and proof().LAPSED in card(page)


def send_by_sms(order, buyer):
    proof().request_code(
        order_id=order.pk, actor=buyer, session_key=SESSION, ip="127.0.0.1", channel="sms"
    )


def test_an_order_keeps_the_number_it_was_placed_with(buyer, plan):
    User.objects.filter(pk=buyer.pk).update(phone="09123456789")
    buyer.refresh_from_db()

    order = services.place_order(user=buyer, lines=[services.OrderLine(plan, 1)])

    assert order.placement_phone == "09123456789"


def test_a_number_changed_after_the_order_gets_no_code_for_it(buyer, plan, operator, settings):
    settings.SMS_BACKEND = "fake"
    sms.outbox.clear()
    order, _ = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    User.objects.filter(pk=buyer.pk).update(phone="09120000000")
    client = Client()
    client.force_login(buyer)

    body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()

    assert 'value="sms"' not in body and 'value="email"' in body
    with pytest.raises(ValidationError, match="کد را به ایمیل سفارش بگیرید"):
        send_by_sms(order, buyer)
    assert not sms.outbox


def test_a_delivery_sms_spends_the_shops_and_the_numbers_day(buyer, plan, operator, settings):
    settings.SMS_BACKEND = "fake"
    order, _ = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    shop = ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop")
    number = ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, "09123456789")

    send_by_sms(order, buyer)

    assert ratelimit.remaining(ratelimit.SMS_DAILY_BUDGET, "shop") == shop - 1
    assert ratelimit.remaining(ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, "09123456789") == number - 1


@pytest.mark.parametrize("spent", ["shop", "number"])
def test_a_spent_sms_day_sends_nothing_and_points_to_the_email(
    buyer, plan, operator, settings, spent, mailoutbox
):
    settings.SMS_BACKEND = "fake"
    sms.outbox.clear()
    order, _ = delivered(buyer, plan, operator)
    give_phone(order, buyer)
    limit, subject = (
        (ratelimit.SMS_DAILY_BUDGET, "shop")
        if spent == "shop"
        else (ratelimit.OTP_REQUESTS_PER_PHONE_DAILY, "09123456789")
    )
    for _ in range(limit.times):
        ratelimit.hit(limit, subject)

    with pytest.raises(ValidationError, match="کد را به ایمیل سفارش بگیرید"):
        send_by_sms(order, buyer)

    assert not sms.outbox
    assert confirm(order, buyer, request_code(order, buyer))


def test_the_phone_migration_backfills_from_the_account_and_reverses(buyer, plan, operator):
    order, _ = delivered(buyer, plan, operator)
    User.objects.filter(pk=buyer.pk).update(phone="09123456789")
    executor = MigrationExecutor(connection)
    newest = executor.loader.graph.leaf_nodes()
    try:
        executor.migrate([("orders", "0028_holiday")])
        executor = MigrationExecutor(connection)
        executor.migrate(newest)
        assert models.Order.objects.get(pk=order.pk).placement_phone == "09123456789"
    finally:
        MigrationExecutor(connection).migrate(newest)


def test_a_code_taken_to_another_browser_says_to_get_a_new_one_there(
    buyer, plan, operator, mailoutbox
):
    """The code works only in the browser that asked for it (ADR-0031), and the email's button
    opens whichever browser the phone prefers."""
    order, item = delivered(buyer, plan, operator)
    asked, other = Client(), Client()
    asked.force_login(buyer)
    other.force_login(buyer)
    code, check, _ = urls(order, item)
    asked.post(code)
    mail = mailoutbox[-1]
    for body in (mail.body, mail.alternatives[0][0]):
        assert "مرورگر دیگری" in body and "کد جدید بگیرید" in body

    json = {"accept": "application/json"}
    refused = other.post(check, {"code": code_from_mail()}, headers=json)
    assert refused.status_code == 400
    assert "مرورگر دیگری" in refused.json()["error"]
    assert "کد جدید بگیرید" in refused.json()["error"]
    # Within the first minute the answer must not send them back to the code that failed here.
    again = other.post(code)
    assert (
        again.status_code == 400
        and "یک دقیقه دیگر می‌توانید کد جدید بگیرید" in again.content.decode()
    )
    accepted = asked.post(check, {"code": code_from_mail()}, headers=json)
    assert accepted.status_code == 200
