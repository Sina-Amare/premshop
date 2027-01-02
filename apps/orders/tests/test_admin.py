import re
from decimal import Decimal

import pytest
from django.urls import reverse
from django.utils.html import strip_tags

from apps.accounts.models import User
from apps.catalog.models import Plan, Product
from apps.core.formatting import panel_moment
from apps.orders.models import Order
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db


def test_order_admin_is_read_only_searchable_and_never_discloses_input(
    client, buyer, plan, settings
):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    order = place_order(
        user=buyer,
        lines=[OrderLine(plan, 1, "private-target@example.test")],
    )
    client.force_login(User.objects.create_superuser("operator@example.test"))
    settings.FIELD_ENCRYPTION_KEY = ""
    listing = reverse("admin:orders_order_changelist") + "?tab=all"
    for query in (str(order.order_number), buyer.email):
        response = client.get(listing, {"q": query, "tab": "all"})
        assert response.status_code == 200 and order in response.context["cl"].result_list
        assert "private-target@example.test" not in response.content.decode()
    detail = reverse("admin:orders_order_change", args=[order.pk])
    response = client.get(detail)
    assert response.status_code == 200
    text = response.content.decode()
    assert "private-target@example.test" not in text and "customer_input" not in text
    assert "سرویس نمونه" in text and "تاریخچه‌ی سفارش" in text
    assert 'name="_save"' not in text
    assert 'class="order-moments"' in text and "سفارش ثبت شد" in text
    assert "مبلغ و پرداخت" in text
    assert buyer.email in text
    assert client.post(detail, {"total_amount": 1}).status_code == 403
    assert client.get(reverse("admin:orders_order_add")).status_code == 403
    assert client.post(reverse("admin:orders_order_delete", args=[order.pk])).status_code == 403
    assert Order.objects.get(pk=order.pk).total_amount == 200000


def test_customer_and_staff_without_permission_cannot_inspect_orders(client, buyer, plan):
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    detail = reverse("admin:orders_order_change", args=[order.pk])
    assert client.get(detail).status_code == 302
    client.force_login(buyer)
    assert client.get(detail).status_code == 302
    client.force_login(User.objects.create_user("staff@example.test", is_staff=True))
    assert client.get(detail).status_code == 403


def test_operator_sees_live_expiry_backlog_and_stale_sweep_warning(client, buyer, plan):
    from datetime import timedelta

    from django.utils import timezone

    from apps.orders.models import UnpaidExpirySweep

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    client.force_login(User.objects.create_superuser("operator@example.test"))
    url = reverse("admin:orders_order_changelist")
    response = client.get(url)
    assert response.context["expiry_stale"] is True
    assert response.context["expiry_backlog"] == 1
    UnpaidExpirySweep.objects.create(
        last_success_at=timezone.now(), processed_count=0, overdue_count=0
    )
    response = client.get(url)
    assert response.context["expiry_stale"] is False
    assert response.context["expiry_backlog"] == 1
    last = timezone.now() - timedelta(minutes=4)
    UnpaidExpirySweep.objects.update(last_success_at=last)
    body = client.get(url, {"tab": "unpaid"}).content.decode()
    notice = strip_tags(body.split("data-expiry-notice>", 1)[1].split("</section>", 1)[0])
    # What fails, what it holds back, where its cause is written, how much waits, since when.
    for words in (
        "لغو خودکار سفارش‌های پرداخت‌نشده از کار افتاده است.",
        "بیش از ۳ دقیقه است که کار نمی‌کند و موجودی این سفارش‌ها آزاد نشده است.",
        "متن خطا در گزارش خطاهای سرور است.",
        "مهلت پرداخت ۱ سفارش گذشته، ولی هنوز لغو نشده است.",
        f"آخرین بررسی سفارش‌های پرداخت‌نشده: {panel_moment(last)}.",
    ):
        assert words in notice, words


def test_admin_order_list_query_count_is_the_same_for_five_orders_and_fifteen(
    client, plan, queries_for
):
    """Every order has three items on three products, so a lookup of an item or
    of its product per row would show."""

    def add(start, stop):
        for i in range(start, stop):
            customer = User.objects.create_user(f"listed-{i}@example.test")
            plans = []
            for j in range(3):
                product = Product.objects.create(
                    category=plan.product.category,
                    name=f"محصول {i}-{j}",
                    slug=f"listed-{i}-{j}",
                    status=Product.Status.ACTIVE,
                )
                plans.append(
                    Plan.objects.create(
                        product=product,
                        title="۱ ماهه",
                        cost_price=Decimal("1"),
                        sale_price=Decimal("200000"),
                        max_quantity=3,
                        input_type=Plan.InputType.NONE,
                        telegram_required=False,
                    )
                )
            place_order(user=customer, lines=[OrderLine(p, 1) for p in plans])

    client.force_login(User.objects.create_superuser("operator@example.test"))
    listing = reverse("admin:orders_order_changelist") + "?tab=all"
    add(0, 5)
    few, response = queries_for(listing)
    assert len(response.context["cl"].result_list) == 5
    add(5, 15)

    many, response = queries_for(listing)

    assert len(response.context["cl"].result_list) == 15
    assert many == few


@pytest.mark.parametrize("typed", ["+98 912 111 2233", "۰۹۱۲۱۱۱۲۲۳۳"])
def test_the_panel_finds_a_customer_and_their_orders_by_any_spelling_of_the_number(
    client, plan, typed
):
    customer = User.objects.create_user(phone="09121112233")
    order = place_order(user=customer, lines=[OrderLine(plan, 1, None)], email="buyer@gmail.com")
    client.force_login(User.objects.create_superuser("operator@example.test"))

    orders = client.get(reverse("admin:orders_order_changelist"), {"q": typed, "tab": "all"})
    customers = client.get(reverse("admin:accounts_user_changelist"), {"q": typed})

    assert order in orders.context["cl"].result_list
    assert customer in customers.context["cl"].result_list


def test_a_gateway_payment_without_a_recorder_prints_no_none_and_no_blank_reference(
    client, buyer, plan
):
    from apps.payments.models import Payment

    order = place_order(user=buyer, lines=[OrderLine(plan, 1)])
    Payment.objects.create(order=order, method=Payment.Method.GATEWAY, amount=Decimal("200000"))
    client.force_login(User.objects.create_superuser("operator@example.test"))

    text = client.get(reverse("admin:orders_order_change", args=[order.pk])).content.decode()

    assert "پرداخت‌های سفارش" in text
    assert "None" not in text
    assert "ثبت‌کننده" not in text and "شماره‌ی پیگیری بانک" not in text


def test_the_reconciliation_totals_are_laid_out_as_labelled_figures(client):
    client.force_login(User.objects.create_superuser("operator@example.test"))

    text = client.get(reverse("admin:orders_order_reconciliation")).content.decode()

    assert '<dl class="report-facts">' in text
    assert text.count("<dt>") == 3 and text.count("<dd>") == 3


@pytest.mark.parametrize(
    "token, tone",
    [("ABCD EFGH JK23", "problem"), (None, "done")],
)
def test_the_support_match_result_is_a_toned_box_under_a_header(client, buyer, token, tone):
    from apps.orders.models import OrderSupportIdentifier

    order = Order.objects.create(user=buyer, subtotal=0, total_amount=0)
    identifier = OrderSupportIdentifier.objects.create(order=order)
    client.force_login(User.objects.create_superuser("operator@example.test"))

    response = client.post(
        reverse("admin:orders_order_support_match", args=[order.pk]),
        {"support_token": token or identifier.grouped_token},
    )

    text = response.content.decode()
    assert '<h2 id="support-match-title">' in text
    assert re.search(rf'class="report-result" role="status"[^>]* data-tone="{tone}"', text)


def test_a_discount_codes_usage_row_names_its_order_once_and_by_its_number(client, buyer, plan):
    from apps.orders.models import DiscountCode, DiscountRedemption

    DiscountCode.objects.create(code="SAVE", kind="fixed", value=100)
    order = place_order(user=buyer, lines=[OrderLine(plan, 1)], discount_code="SAVE")
    Order.objects.filter(pk=order.pk).update(order_number=9000011)
    redemption = DiscountRedemption.objects.select_related("order").get(order=order)
    client.force_login(User.objects.create_superuser("operator@example.test"))

    page = client.get(
        reverse("admin:orders_discountcode_change", args=[redemption.discount_code_id])
    )

    assert str(redemption) == "سفارش ۹۰۰۰۰۱۱"
    assert page.content.decode().count("سفارش ۹۰۰۰۰۱۱") == 1
