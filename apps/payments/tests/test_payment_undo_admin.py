"""The owner's page for undoing a payment recorded on the wrong order."""

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.core.formatting import to_panel_digits
from apps.orders.models import Order
from apps.orders.services import OrderLine, expire_unpaid_orders, place_order
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation_admin import signed_in
from apps.payments.models import Payment, UnmatchedMoney
from apps.payments.services import record_manual_payment, undo_payment
from apps.payments.tests.test_unmatched_money import listed, use

pytestmark = pytest.mark.django_db(transaction=True)

REASON = "پول مال سفارش دیگری بود."


@pytest.fixture
def order(buyer, plan):
    return place_order(user=buyer, lines=[OrderLine(plan, 2)])


def pay(order, operator, bank_ref="TR-4417"):
    return record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref=bank_ref
    )


def url(payment):
    return reverse("admin:orders_order_undo_payment", args=[payment.order_id, payment.pk])


def page(order):
    return reverse("admin:orders_order_change", args=[order.pk])


def test_the_page_says_which_payment_and_what_happens_then_the_press_does_it(order, operator):
    payment, client = pay(order, operator), signed_in(operator)
    assert url(payment) in client.get(page(order)).content.decode()
    body = client.get(url(payment)).content.decode()
    number = to_panel_digits(order.order_number)
    for fact in (number, "buyer@example.test", "۴۰۰,۰۰۰ تومان", "TR-4417", "operator@example.test"):
        assert fact in body, fact
    assert "تا ۲۴ ساعت در انتظار پرداخت می‌ماند" in body and "دوباره بسته می‌شود" not in body
    assert Payment.objects.get().status == "verified"  # looking changes nothing
    answer = client.post(url(payment), {"note": REASON}, follow=True)
    assert answer.redirect_chain[0][0].startswith(page(order))
    body = answer.content.decode()
    assert "آن را برای سفارش خودش یا در پول‌های بلاتکلیف ثبت کنید." in body
    assert f'<a href="{reverse("admin:orders_order_unmatched")}' in body
    # The order's page: the payment that was undone and by whom, why in the history of each
    # product, and the way to a real one.
    assert "ثبت اشتباه" in body and "لغوکننده‌ی ثبت" in body
    # What one press did to both products is one row that names them.
    history = body.split('class="order-moments"', 1)[1]
    row = history.split("<strong>ثبت پرداخت لغو شد</strong>")
    assert len(row) == 2
    said = row[1].split("</li>", 1)[0]
    assert REASON in said and "هر ۲ محصول" in said
    assert url(payment) not in body
    assert reverse("admin:orders_order_record_manual_payment", args=[order.pk]) in body


def test_the_page_and_its_answer_name_the_listed_money_that_is_open_again(order, operator):
    """It is on the list already, and the answer asked for it to be recorded there."""
    unmatched = reverse("admin:orders_order_unmatched")
    total, client = int(order.total_amount), signed_in(operator)
    parts = [listed(operator, amount, "TR-1") for amount in (100_000, total - 100_000)]
    record = "در پول‌های بلاتکلیف ثبت کنید."
    for used, sum_shown in ((parts[:1], "۱۰۰,۰۰۰"), (parts, "۴۰۰,۰۰۰")):
        payment = pay(order, operator)
        for row in used:
            use(row, operator, order)
        assert f"{sum_shown} تومان پول بلاتکلیف" in client.get(url(payment)).content.decode()
        body = client.post(url(payment), {"note": REASON}, follow=True).content.decode()
        assert f"{sum_shown} تومان پول بلاتکلیف" in body and "دوباره باز شد" in body
        # Only what the list does not hold yet is still to be recorded.
        assert ("اگر بقیه‌ی پول هم" in body and record in body) == (len(used) == 1)
        assert f'<a href="{unmatched}' in body
    assert set(UnmatchedMoney.objects.values_list("status", flat=True)) == {"open"}


def test_the_page_says_so_when_the_order_will_be_closed_again(order, operator):
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    expire_unpaid_orders()
    payment = pay(order, operator)
    body = signed_in(operator).get(url(payment)).content.decode()
    assert "دوباره بسته می‌شود" in body and "منتظر پرداخت می‌ماند" not in body


def test_a_missing_reason_is_asked_for_and_nothing_happens(order, operator):
    payment, client = pay(order, operator), signed_in(operator)
    answer = client.post(url(payment), {"note": "  "})
    assert answer.status_code == 400
    assert "بنویسید چرا ثبت این پرداخت را لغو می‌کنید." in answer.content.decode()
    assert Payment.objects.get().status == "verified"


def test_the_control_goes_when_it_is_too_late_and_its_old_page_says_why(order, operator):
    payment, client = pay(order, operator), signed_in(operator)
    assert url(payment) in client.get(page(order)).content.decode()
    deliver(order.items.first(), operator)
    assert url(payment) not in client.get(page(order)).content.decode()
    body = client.get(url(payment)).content.decode()
    assert "تحویل داده شده است" in body and 'name="note"' not in body
    answer = client.post(url(payment), {"note": REASON})
    assert answer.status_code == 400 and "تحویل داده شده است" in answer.content.decode()


def test_a_second_press_is_told_it_was_done(order, operator):
    payment, client = pay(order, operator), signed_in(operator)
    client.post(url(payment), {"note": REASON})
    answer = client.post(url(payment), {"note": REASON})
    assert answer.status_code == 400
    assert "ثبت این پرداخت قبلاً لغو شده است." in answer.content.decode()


def test_only_the_owner_finds_it_and_may_open_it(order, operator, buyer, client):
    payment = pay(order, operator)
    helper = User.objects.create_user("helper@example.test", is_staff=True)
    helper.user_permissions.set(Permission.objects.all())
    staff = signed_in(helper)
    assert url(payment) not in staff.get(page(order)).content.decode()
    for method in (staff.get, staff.post):
        assert method(url(payment), {"note": REASON}).status_code == 403
    assert client.post(url(payment), {"note": REASON}).status_code == 302  # to the sign-in
    assert Payment.objects.get().status == "verified"
    # Whoever may see payments still reads what became of it.
    undo_payment(payment_id=payment.pk, actor=operator, reason=REASON)
    assert REASON in staff.get(page(order)).content.decode()


def test_a_payment_of_another_order_or_one_never_verified_is_not_found(order, operator, plan):
    payment, owner = pay(order, operator), signed_in(operator)
    other = place_order(
        user=User.objects.create_user("second@example.test"), lines=[OrderLine(plan, 1)]
    )
    address = reverse("admin:orders_order_undo_payment", args=[other.pk, payment.pk])
    assert owner.post(address, {"note": REASON}).status_code == 404
    draft = Payment.objects.create(
        order=other, method="manual", amount=200000, bank_ref="TR-1", matched_by=operator
    )
    assert owner.get(url(draft)).status_code == 404
    assert url(draft) not in owner.get(page(other)).content.decode()
    assert Payment.objects.get(pk=payment.pk).status == "verified"


def test_the_payments_own_page_and_list_tell_an_undone_one_apart(order, operator):
    payment, client = pay(order, operator), signed_in(operator)
    undo_payment(payment_id=payment.pk, actor=operator, reason=REASON)
    body = client.get(reverse("admin:payments_payment_change", args=[payment.pk])).content.decode()
    assert "ثبت اشتباه" in body and REASON in body and "لغوکننده‌ی ثبت" in body
    listing = reverse("admin:payments_payment_changelist")
    assert "TR-4417" in client.get(listing, {"status__exact": "undone"}).content.decode()
    assert "TR-4417" not in client.get(listing, {"status__exact": "verified"}).content.decode()


def test_the_recording_page_no_longer_says_a_payment_is_for_good(order, operator):
    body = (
        signed_in(operator)
        .get(reverse("admin:orders_order_record_manual_payment", args=[order.pk]))
        .content.decode()
    )
    assert "فقط مدیر فروشگاه می‌تواند لغو کند، آن هم پیش از تحویل" in body
