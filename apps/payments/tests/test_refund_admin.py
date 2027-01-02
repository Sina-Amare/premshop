import re
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
import time_machine
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from django.views.debug import ExceptionReporter

from apps.accounts.models import User
from apps.core.formatting import format_jalali, panel_moment, to_panel_digits
from apps.core.middleware import PANEL_CSRF_COOKIE
from apps.orders.clock import TEHRAN
from apps.orders.models import Order, OrderItemEvent
from apps.orders.services import OrderLine
from apps.orders.tests.test_delivery import staff_with
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.payments.models import Payment, Refund
from apps.payments.tests.test_refund_execution import execute
from apps.payments.tests.test_refund_execution import owed as owed

pytestmark = pytest.mark.django_db


def url(order):
    return reverse("admin:orders_order_execute_refunds", args=[order.pk])


def report_url():
    return reverse("admin:orders_order_reconciliation")


def post_data(refunds):
    now = timezone.localtime()
    return {
        "refund_ids": [row.pk for row in refunds],
        "amount": str(sum(row.amount for row in refunds)),
        "destination_kind": "card",
        "destination_last4": "6037",
        "bank_ref": "bank-private-735192",
        "bank_date": format_jalali(now, with_month_name=False),
        "bank_time": now.strftime("%H:%M:%S"),
    }


def test_the_form_requires_csrf_and_get_does_not_execute(owed, operator):
    order, refunds = owed
    client = Client(enforce_csrf_checks=True)
    client.force_login(operator)
    before = OrderItemEvent.objects.count()
    response = client.get(url(order))
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert Refund.objects.filter(status="owed").count() == 3
    assert OrderItemEvent.objects.count() == before
    data = post_data(refunds[:2])
    assert client.post(url(order), data).status_code == 403
    data["csrfmiddlewaretoken"] = client.cookies[PANEL_CSRF_COOKIE].value
    assert client.post(url(order), data).status_code == 302
    assert Refund.objects.filter(status="executed").count() == 2
    assert order.items.filter(status="REFUNDED").count() == 2
    assert (
        client.put(url(order), HTTP_X_CSRFTOKEN=client.cookies[PANEL_CSRF_COOKIE].value).status_code
        == 405
    )


def test_mismatch_and_repeated_posts_keep_values_and_do_not_execute_other_refunds(
    client, owed, operator
):
    order, refunds = owed
    client.force_login(operator)
    data = post_data(refunds[:1])
    bad = client.post(url(order), {**data, "amount": "199999"})
    assert bad.status_code == 400
    # At the box that is wrong, with both figures.
    assert bad.context["form"].errors["amount"] == [
        "جمع بازپرداخت‌های انتخاب‌شده ۲۰۰,۰۰۰ تومان است، ولی مبلغ واردشده ۱۹۹,۹۹۹ تومان است."
    ]
    assert bad.context["form"].data["bank_ref"] == data["bank_ref"]
    assert not Refund.objects.filter(status="executed").exists()
    assert client.post(url(order), data).status_code == 302
    response = client.post(url(order), post_data(refunds[:2]))
    assert response.status_code == 400 and "قبلاً" in response.content.decode()
    assert Refund.objects.filter(status="executed").count() == 1


def test_foreign_refund_ids_and_object_permission_are_checked(
    client, owed, buyer, plan, operator, monkeypatch
):
    order, refunds = owed
    other, items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(items[0], operator)
    foreign = Refund.objects.get(order_item=items[0])
    client.force_login(operator)
    assert client.post(url(order), post_data([foreign])).status_code == 400
    # On the class: undoing a patch on the registered instance would leave the bound
    # method in the instance's own attributes, where it hides any later patch of the class.
    model_admin = type(admin.site._registry[Order])
    original = model_admin.has_view_permission
    monkeypatch.setattr(
        model_admin,
        "has_view_permission",
        lambda self, request, obj=None: obj is None and original(self, request),
    )
    assert client.get(url(order)).status_code == 403
    assert client.post(url(order), post_data(refunds)).status_code == 403
    assert not Refund.objects.filter(status="executed").exists()
    assert other.pk != order.pk


@pytest.mark.parametrize("perm", [None, "view_order", "view_payment", "view_refund"])
def test_financial_views_refuse_staff_without_the_required_permissions(client, owed, perm):
    order, refunds = owed
    staff = User.objects.create_user("viewer@example.test", is_staff=True)
    if perm:
        staff.user_permissions.add(Permission.objects.get(codename=perm))
    client.force_login(staff)
    assert client.get(url(order)).status_code == 403
    assert client.post(url(order), post_data(refunds)).status_code == 403
    assert client.get(report_url()).status_code == 403


def test_reconciliation_item_links_open_for_view_only_staff(client, owed):
    import re

    order, _ = owed
    staff = User.objects.create_user("ledger-viewer@example.test", is_staff=True)
    staff.user_permissions.add(
        *Permission.objects.filter(codename__in=["view_order", "view_payment", "view_refund"])
    )
    client.force_login(staff)
    response = client.get(report_url())
    assert response.status_code == 200
    links = re.findall(r'<a href="([^"]+)">محصول ', response.content.decode())
    assert len(links) == order.items.count()
    assert all(client.get(link).status_code == 200 for link in links)


def test_empty_reconciliation_totals_are_zero_money(client, operator):
    client.force_login(operator)
    response = client.get(report_url(), {"day": "1400/01/01"})
    assert response.status_code == 200
    assert response.content.decode().count("۰ تومان") == 3


def test_daily_page_is_read_only_validates_jalali_dates_and_is_linked_from_navigation(
    client, owed, operator
):
    order, _ = owed
    client.force_login(operator)
    before = OrderItemEvent.objects.count()
    response = client.get(report_url())
    assert response.status_code == 200 and "no-store" in response["Cache-Control"]
    assert response.context["payment_total"] == response.context["owed_total"] == order.total_amount
    assert response.context["sent_total"] == 0
    # Reached from the order report, beside the money it checks; the report is in the sidebar.
    assert report_url() in client.get(reverse("admin:orders_order_report")).content.decode()
    assert (
        reverse("admin:orders_order_report") in client.get(reverse("admin:index")).content.decode()
    )
    assert client.post(report_url()).status_code == 405
    for day in ["not-a-date", "1405/13/32", "9999/12/30"]:
        assert client.get(report_url(), {"day": day}).status_code == 400
    assert OrderItemEvent.objects.count() == before


@pytest.mark.parametrize("kind", ["payment", "refund"])
def test_a_reference_of_another_order_is_said_before_saving_and_a_second_press_saves(
    client, owed, buyer, plan, operator, kind
):
    order, refunds = owed
    others = [paid_order(buyer, operator, [OrderLine(plan, 1)])[0] for _ in range(3)]
    references = ("bank-private-۷۳۵۱۹۲", "bank-private-۷۳۵۱۹۲", "bank-other")
    client.force_login(operator)
    if kind == "refund":
        # One transfer can pay back two orders; the number of a payment is another question.
        for one, reference in zip(others, references, strict=True):
            cancel(one.items.get(), operator)
            back = list(Refund.objects.filter(order_item__order=one))
            execute(one, back, operator, bank_ref=reference)
        target, data, saved = url(order), post_data(refunds), Refund.objects.filter(status="owed")
    else:
        from apps.orders.services import place_order

        for one, reference in zip(others, references, strict=True):
            one.payments.update(bank_ref=reference)
        unpaid = place_order(user=buyer, lines=[OrderLine(plan, 1)])
        target = reverse("admin:orders_order_record_manual_payment", args=[unpaid.pk])
        data = {"amount": unpaid.total_amount, "bank_ref": "bank-private-735192"}
        saved = unpaid.items.filter(status="PENDING_PAYMENT")
    waiting = saved.count()
    assert not told(client.get(target))
    response = client.post(target, data)
    body = response.content.decode()
    numbers = "، ".join(to_panel_digits(one.order_number) for one in others[:2])
    assert response.status_code == 400 and not response.context["form"].errors
    assert f"این شماره‌ی پیگیری برای سفارش {numbers} هم ثبت شده است." in body
    assert ">ثبت با همین مشخصات</button>" in body
    assert saved.count() == waiting and waiting
    # What is wrong comes before what is unusual, and the question waits for it.
    wrong = client.post(target, {**data, "amount": "1"})
    assert list(wrong.context["form"].errors) == ["amount"] and not told(wrong)
    # An answer is about the number it was given for.
    other = client.post(target, {**data, "bank_ref": "bank-other", "told": told(response)})
    assert other.status_code == 400 and saved.count() == waiting
    done = client.post(target, {**data, "told": told(response)}, follow=True)
    assert done.redirect_chain and not saved.exists()
    # It was said and answered, so it is not said again after saving.
    assert [message.level_tag for message in done.context["messages"]] == ["success"]


def test_a_refund_with_the_number_of_a_payment_is_asked_about_once(
    client, owed, buyer, plan, operator
):
    """The order's page shows the customer's own reference, and it was saved as the refund's."""
    order, refunds = owed
    other, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    Payment.objects.filter(order=order).update(bank_ref="IN-1")
    Payment.objects.filter(order=other).update(bank_ref="IN-2")
    client.force_login(operator)
    for refund, typed in zip(refunds[:2], ("IN-۱", "IN-2"), strict=True):
        data = {**post_data([refund]), "bank_ref": typed}
        answer = client.post(url(order), data)
        body = answer.content.decode()
        assert answer.status_code == 400 and not answer.context["form"].errors
        assert "این شماره‌ی پیگیری پولی است که به حساب فروشگاه رسیده" in body
        # Another order's money is named by its order; this order's own needs no name.
        assert (f"سفارش {to_panel_digits(other.order_number)} هم" in body) is (typed == "IN-2")
        # Money that came in pays for no refund, so its size is not the question.
        assert len(told(answer)) == 1 and "به اندازه‌ی همه‌ی این سفارش‌ها" not in body
        assert client.post(url(order), {**data, "told": told(answer)}).status_code == 302
    assert Refund.objects.filter(status="executed").count() == 2


def test_the_warning_reaches_whoever_may_record_a_payment(client, buyer, plan, operator):
    from apps.orders.services import place_order

    first, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    Payment.objects.filter(order=first).update(bank_ref="TR-1")
    unpaid = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    client.force_login(staff_with("view_order", "change_order", "change_orderitem", "add_payment"))
    response = client.post(
        reverse("admin:orders_order_record_manual_payment", args=[unpaid.pk]),
        {"amount": unpaid.total_amount, "bank_ref": "TR-1"},
    )
    assert response.status_code == 400
    assert f"سفارش {to_panel_digits(first.order_number)} هم" in response.content.decode()


def test_private_transfer_facts_never_appear_in_customer_projections(client, owed, operator, buyer):
    order, refunds = owed
    execute(order, refunds, operator, destination_last4="9813", bank_ref="private-ref-never-public")
    client.force_login(buyer)
    for name, args in [
        ("order-detail", [order.order_number]),
        ("order-list", []),
        ("order-tracking", [order.tracking_token]),
        ("order-invoice", [order.order_number]),
    ]:
        response = client.get(reverse(name, args=args))
        assert response.status_code == 200
        assert "private-ref-never-public" not in response.content.decode()
    assert client.get(url(order)).status_code == client.get(report_url()).status_code == 302
    assert not OrderItemEvent.objects.filter(note__contains="private-ref-never-public").exists()


@pytest.mark.parametrize("kind", ["payment", "refund"])
def test_a_forced_exception_hides_post_and_traceback_values_from_django_reports(
    client, owed, buyer, plan, operator, monkeypatch, settings, kind
):
    from apps.payments import services

    settings.DEBUG = False
    reference = "private-traceback-" + uuid4().hex
    order, refunds = owed
    if kind == "payment":
        from apps.orders.services import place_order

        order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
        target = reverse("admin:orders_order_record_manual_payment", args=[order.pk])
        data = {"amount": order.total_amount, "bank_ref": reference}
    else:
        target = url(order)
        data = {**post_data(refunds), "bank_ref": reference}
    monkeypatch.setattr(services, "_bank_reference", lambda bank_ref: 1 / 0)
    client.force_login(operator)
    client.raise_request_exception = False
    response = client.post(target, data)
    assert response.status_code == 500
    reporter = ExceptionReporter(response.wsgi_request, *response.exc_info)
    assert reference not in reporter.get_traceback_text()
    assert reference not in reporter.get_traceback_html()


def test_a_report_exception_hides_saved_bank_references(
    client, owed, operator, monkeypatch, settings
):
    from apps.payments import selectors

    settings.DEBUG = False
    order, _ = owed
    reference = "private-report-" + uuid4().hex
    Payment.objects.filter(order=order).update(bank_ref=reference)
    monkeypatch.setattr(selectors, "reference_key", lambda bank_ref: 1 / 0)
    client.force_login(operator)
    client.raise_request_exception = False
    response = client.get(report_url())
    assert response.status_code == 500
    reporter = ExceptionReporter(response.wsgi_request, *response.exc_info)
    assert reference not in reporter.get_traceback_text()
    assert reference not in reporter.get_traceback_html()


@override("fa")
def test_new_forms_follow_the_panel_language(client, owed, operator):
    order, _ = owed
    client.force_login(operator)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    assert "Record refund transfer" in client.get(url(order)).content.decode()
    assert "Match a day with the bank account" in client.get(report_url()).content.decode()


def test_the_report_and_reference_links_respect_the_admin_queryset(
    client, owed, buyer, plan, operator, monkeypatch
):
    order, refunds = owed
    foreign, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    Payment.objects.filter(order=foreign).update(bank_ref="hidden-other-order-reference")
    execute(order, refunds, operator, bank_ref="hidden-other-order-reference")
    model_admin = type(admin.site._registry[Order])
    original = model_admin.get_queryset
    monkeypatch.setattr(
        model_admin,
        "get_queryset",
        lambda self, request: original(self, request).filter(pk=order.pk),
    )
    client.force_login(operator)
    response = client.get(report_url())
    assert response.status_code == 200
    assert len(response.context["payments"]) == 1
    assert all(not row["duplicates"] for row in response.context["refunds"])
    assert reverse("admin:orders_order_change", args=[foreign.pk]) not in response.content.decode()


@pytest.mark.parametrize("surface", ["report", "warning"])
def test_out_of_day_reference_matches_respect_object_permissions(
    client, owed, buyer, plan, operator, monkeypatch, surface
):
    from datetime import timedelta

    order, refunds = owed
    foreign, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    reference = "bank-private-735192"
    Payment.objects.filter(order=foreign).update(
        bank_ref=reference, verified_at=timezone.now() - timedelta(days=1)
    )
    execute(order, refunds[:1], operator, bank_ref=reference)
    model_admin = type(admin.site._registry[Order])
    original = model_admin.has_view_permission
    monkeypatch.setattr(
        model_admin,
        "has_view_permission",
        lambda self, request, obj=None: original(self, request, obj)
        and (obj is None or obj.pk != foreign.pk),
    )
    client.force_login(operator)
    if surface == "report":
        response = client.get(report_url())
        assert response.status_code == 200
        assert all(not row["duplicates"] for row in response.context["refunds"])
        assert (
            reverse("admin:orders_order_change", args=[foreign.pk]) not in response.content.decode()
        )
    else:
        response = client.post(url(order), post_data(refunds[1:]))
        body = response.content.decode()
        # That the number is in use is said; whose it is stays out.
        assert "این شماره‌ی پیگیری برای سفارش دیگری هم ثبت شده است." in body
        assert to_panel_digits(foreign.order_number) not in body


def test_a_repeated_reference_is_looked_for_without_loading_every_order(
    client, owed, buyer, plan, operator, monkeypatch
):
    order, refunds = owed
    same, _ = paid_order(buyer, operator, [OrderLine(plan, 1)])
    others = [paid_order(buyer, operator, [OrderLine(plan, 1)])[0] for _ in range(3)]
    Payment.objects.exclude(order=order).update(verified_at=timezone.now() - timedelta(days=1))
    Payment.objects.filter(order=same).update(bank_ref="735192")
    for other in others:
        Payment.objects.filter(order=other).update(bank_ref=f"other-{other.pk}")
    asked: set[int] = set()
    model_admin = type(admin.site._registry[Order])
    original = model_admin.has_view_permission

    def ask(self, request, obj=None):
        if obj is not None:
            asked.add(obj.pk)
        return original(self, request, obj)

    monkeypatch.setattr(model_admin, "has_view_permission", ask)
    client.force_login(operator)
    response = client.post(url(order), post_data(refunds[:1]) | {"bank_ref": "735192"}, follow=True)
    assert f"سفارش {to_panel_digits(same.order_number)} هم" in response.content.decode()
    execute(order, refunds[:1], operator, bank_ref="735192")
    (row,) = [one for one in client.get(report_url()).context["refunds"] if one["duplicates"]]
    assert row["duplicates"] == {same.pk: same.order_number}
    assert asked == {order.pk, same.pk}


def test_refund_form_errors_name_what_is_missing(client, owed, operator):
    order, refunds = owed
    client.force_login(operator)
    data = {**post_data(refunds[:1]), "destination_last4": "123"}
    del data["refund_ids"]
    response = client.post(url(order), data)
    errors = response.context["form"].errors
    assert response.status_code == 400
    assert errors["refund_ids"] == ["دست‌کم یک بازپرداخت را انتخاب کنید."]
    assert errors["destination_last4"] == ["چهار رقم آخر کارت یا شبا را وارد کنید."]


@pytest.mark.parametrize(
    "pasted",
    [
        "6037997512349813",
        "۶۰۳۷-۹۹۷۵-۱۲۳۴-۹۸۱۳",
        "6037 9975 1234 9813",
        "IR062960000000100324209813",
    ],
)
def test_a_whole_card_or_sheba_number_gives_its_last_four_digits(client, owed, operator, pasted):
    order, refunds = owed
    client.force_login(operator)
    # A length limit on the box would cut a pasted number to its first four.
    assert "maxlength" not in str(client.get(url(order)).context["form"]["destination_last4"])
    data = {**post_data(refunds[:1]), "destination_last4": pasted}
    assert client.post(url(order), data).status_code == 302
    refunds[0].refresh_from_db()
    assert refunds[0].destination_last4 == "9813"


def test_the_refund_form_says_what_to_do_and_what_cannot_be_undone(client, owed, operator):
    order, refunds = owed
    client.force_login(operator)
    response = client.get(url(order))
    body = response.content.decode()
    # The hour of the receipt is asked for. It was filled with the hour the page was opened, which
    # then went into the books.
    assert response.context["form"]["bank_time"].value() is None
    assert response.context["form"]["bank_date"].value() == timezone.localdate()
    # How much, for whom and where the card number comes from stand before the form.
    top, form = body.split('<section class="order-now"', 1)[1].split('data-part="refund"', 1)
    assert '<h2 id="order-now-title">واریز بازپرداخت ۶۰۰,۰۰۰ تومان</h2>' in top
    assert top.count("<strong>۲۰۰,۰۰۰ تومان</strong>") == 3 and str(order.user) in top
    # Whose message it is comes before the transfer, and its answer comes back to this page.
    assert f'action="{reverse("admin:orders_order_support_match", args=[order.pk])}"' in top
    # The warning is the last thing read before the button.
    warning = body.split('class="order-final"', 1)[1]
    text, after = warning.split("</div>", 1)
    assert "نمی‌توانید مشخصات واریز را عوض یا حذف کنید" in text
    assert re.match(r'\s*<div class="order-bar"><button type="submit"', after)


def told(response):
    """What the refused page's own hidden boxes send back with the next press."""
    return re.findall(r'name="told" value="([^"]*)"', response.content.decode())


def test_a_transfer_older_than_the_cancellation_is_asked_about_once_then_recorded(
    client, buyer, plan, operator
):
    with time_machine.travel(timezone.now() - timedelta(days=3)):
        order, items = paid_order(buyer, operator, [OrderLine(plan, 1)])
    cancel(items[0], operator)
    refund = Refund.objects.get()
    client.force_login(operator)

    def sent(days):
        day = timezone.localtime() - timedelta(days=days)
        return {**post_data([refund]), "bank_date": format_jalali(day, with_month_name=False)}

    data = sent(1)
    response = client.post(url(order), data)
    body = response.content.decode()
    assert response.status_code == 400 and not response.context["form"].errors
    assert (
        "پول پیش از ثبت لغو خرید" in body and panel_moment(refund.created_at, seconds=True) in body
    )
    assert response.context["form"]["bank_ref"].value() == data["bank_ref"]
    assert ">ثبت با همین مشخصات</button>" in body
    assert Refund.objects.get().status == "owed"
    # It is about the time that was typed: another early one is asked about again.
    again = client.post(url(order), {**sent(2), "told": told(response)})
    assert again.status_code == 400 and Refund.objects.get().status == "owed"
    assert client.post(url(order), {**data, "told": told(response)}).status_code == 302
    refund.refresh_from_db()
    assert refund.status == "executed" and refund.executed_at < refund.created_at


def test_a_transfer_older_than_its_order_is_a_slip_at_the_time_box(client, owed, operator):
    order, refunds = owed
    client.force_login(operator)
    yesterday = timezone.localtime() - timedelta(days=1)
    data = post_data(refunds) | {"bank_date": format_jalali(yesterday, with_month_name=False)}
    response = client.post(url(order), data)
    form = response.context["form"]
    assert response.status_code == 400 and not told(response)
    assert list(form.errors) == ["bank_time"] and not form.non_field_errors()
    assert '<ul class="errorlist" id="id_bank_time_error">' in response.content.decode()
    assert Refund.objects.filter(status="owed").count() == 3


def test_one_owed_refund_is_named_with_its_amount_under_the_box(client, owed, operator):
    order, refunds = owed
    client.force_login(operator)
    total = "باید با جمع بازپرداخت‌های انتخاب‌شده یکی باشد"
    page = client.get(url(order))
    # Two are owed: the sum depends on what is ticked, so no figure is offered.
    assert page.context["form"].fields["amount"].help_text == total
    execute(order, refunds[1:], operator)
    page = client.get(url(order))
    assert page.context["form"].fields["amount"].help_text == f"{total}: ۲۰۰,۰۰۰ تومان"


@pytest.mark.parametrize(
    ("typed", "kept"), [("۲۳:۵۸", "23:58:00"), ("23:58:07", "23:58:07"), ("2358", "")]
)
def test_the_transfer_time_is_taken_with_or_without_seconds(client, owed, operator, typed, kept):
    order, refunds = owed
    client.force_login(operator)
    # Sent the day after it was owed, recorded the day after that.
    sent_on = timezone.localdate() + timedelta(days=1)
    data = {
        **post_data(refunds[:1]),
        "bank_date": format_jalali(sent_on, with_month_name=False),
        "bank_time": typed,
    }
    with time_machine.travel(timezone.now() + timedelta(days=2), tick=False):
        response = client.post(url(order), data, follow=True)
    if kept:
        sent = timezone.localtime(Refund.objects.get(pk=refunds[0].pk).executed_at)
        assert (sent.date(), sent.strftime("%H:%M:%S")) == (sent_on, kept)
        [notice] = response.context["messages"]
        assert (notice.level_tag, str(notice)) == ("success", "واریز بازپرداخت ثبت شد.")
    else:
        assert response.context["form"].errors["bank_time"] == [
            "ساعت را مثل ۱۰:۰۰ یا ۱۰:۰۰:۲۵ بنویسید."
        ]


def test_the_bank_check_names_its_day_and_leads_to_the_days_beside_it(client, operator):
    client.force_login(operator)
    with time_machine.travel(datetime(2026, 12, 22, 12, tzinfo=TEHRAN), tick=False):
        today = client.get(report_url())
        monday = client.get(report_url(), {"day": "1405/09/30"})
    assert today.context["day_name"] == "سه‌شنبه ۱ دی ۱۴۰۵"
    # No day after today, and nothing to go back to today from.
    links = [(str(link["label"]), link["url"]) for link in today.context["day_links"]]
    assert links == [("روز قبل", "?day=1405%2F09%2F30")]
    assert monday.context["day_name"] == "دوشنبه ۳۰ آذر ۱۴۰۵"
    links = [(str(link["label"]), link["url"]) for link in monday.context["day_links"]]
    assert links == [
        ("روز قبل", "?day=1405%2F09%2F29"),
        ("امروز", "?day=1405%2F10%2F01"),
        ("روز بعد", "?day=1405%2F10%2F01"),
    ]


def test_the_payments_list_leads_to_the_bank_check_for_who_may_open_it(client, owed):
    listing = reverse("admin:payments_payment_changelist")
    link = f'<a class="order-input-action" href="{report_url()}">مقایسه‌ی یک روز با حساب بانکی</a>'
    user = staff_with("view_payment", "view_order")
    client.force_login(user)
    assert link not in client.get(listing).content.decode()
    user.user_permissions.add(Permission.objects.get(codename="view_refund"))
    assert link in client.get(listing).content.decode()
    assert client.get(report_url()).status_code == 200
