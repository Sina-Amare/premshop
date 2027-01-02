"""The order page in the panel: its saved-conditions labels follow the panel's
language, the customer's copy of the same partial never does, and the two
histories name what they are about."""

import pytest
from django.conf import settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation

from apps.accounts.models import User
from apps.catalog.models import Plan, Product
from apps.core.formatting import to_persian_digits
from apps.orders.models import CredentialAccessLog, OrderItemEvent
from apps.orders.selectors import grouped_items
from apps.orders.services import OrderLine, place_order

pytestmark = pytest.mark.django_db

PERSIAN_LABELS = (
    "شرایط هنگام خرید",
    "روش تحویل:",
    "گارانتی:",
    "تحویل تا ۱۲ ساعت پس از تأیید پرداخت",
    "پس از پرداخت، برای فعال‌سازی این محصول باید در تلگرام با پشتیبانی هماهنگ کنید.",
    "<h4>نکات استفاده</h4>",
    "<h4>شرایط لغو و بازگشت وجه</h4>",
    "<h4>توضیحات محصول</h4>",
)
CUSTOMER_PERSIAN_LABELS = (
    "روش تحویل:",
    "گارانتی:",
    "تحویل تا ۱۲ ساعت پس از تأیید پرداخت",
    "پس از پرداخت، برای فعال‌سازی باید در تلگرام با پشتیبانی هماهنگ کنید.",
    "<h4>نکات استفاده</h4>",
    "<h4>شرایط لغو و بازگشت وجه</h4>",
    "<h4>توضیحات سرویس</h4>",
)
ENGLISH_LABELS = (
    "Conditions at purchase",
    "Delivery method:",
    "Warranty:",
    "Delivery within 12 hours of payment confirmation",
    "After payment, activating this product needs coordination with support on Telegram.",
    "<h4>Usage notes</h4>",
    "<h4>Cancellation and refund terms</h4>",
    "<h4>Product description</h4>",
)


@pytest.fixture
def order(buyer, plan):
    Product.objects.filter(pk=plan.product_id).update(
        delivery_type=Product.DeliveryType.READY_ACCOUNT,
        delivery_hours=12,
        delivery_note="",
        usage_notes="یادداشت استفاده",
        refund_note="یادداشت بازگشت",
        full_description="توضیح کامل",
    )
    Plan.objects.filter(pk=plan.pk).update(telegram_required=True)
    return place_order(user=buyer, lines=[OrderLine(plan, 1)])


@pytest.fixture
def operator(client):
    user = User.objects.create_superuser("operator@example.test")
    client.force_login(user)
    return user


def panel_page(client, order, language):
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
    response = client.get(reverse("admin:orders_order_change", args=[order.pk]))
    assert response.status_code == 200
    return response.content.decode()


def test_an_english_panel_shows_the_saved_conditions_in_english(client, order, operator):
    body = panel_page(client, order, "en")

    for label in ENGLISH_LABELS:
        assert label in body, label
    for label in PERSIAN_LABELS:
        assert label not in body, label


def test_a_persian_panel_keeps_the_saved_conditions_in_persian(client, order, operator):
    body = panel_page(client, order, "fa")

    for label in PERSIAN_LABELS:
        assert label in body, label
    for label in ENGLISH_LABELS:
        assert label not in body, label


def test_the_customers_copy_of_the_conditions_is_persian_whatever_language_is_active(
    client, buyer, order
):
    """The middleware already keeps the shop Persian outside the panel; this
    holds the template to the same, so it does not rest on the middleware."""
    with translation.override("en"):
        rendered = render_to_string(
            "orders/_saved_terms.html",
            {"groups": grouped_items(order.items.all()), "policies": {}},
        )
    for label in CUSTOMER_PERSIAN_LABELS:
        assert label in rendered, label
    for label in ENGLISH_LABELS:
        assert label not in rendered, label

    client.force_login(buyer)
    client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    page = client.get(
        reverse("order-detail", args=[order.order_number]), headers={"accept-language": "en"}
    )
    assert "تحویل تا ۱۲ ساعت پس از تأیید پرداخت" in page.content.decode()


def test_both_histories_name_the_product_and_plan_and_never_the_input(client, buyer, plan):
    Plan.objects.filter(pk=plan.pk).update(
        input_type="email", requires_customer_input=True, max_quantity=1
    )
    other = Plan.objects.create(
        product=plan.product,
        title="سه ماهه",
        cost_price=1,
        sale_price=200000,
        max_quantity=1,
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    target = "private-target@example.test"
    # A decoy order first, so the item's database id is not its place in its order.
    decoy = User.objects.create_user("decoy@example.test")
    place_order(user=decoy, lines=[OrderLine(plan, 1, "decoy-input@example.test")])
    order = place_order(user=buyer, lines=[OrderLine(other, 1), OrderLine(plan, 1, target)])
    item = order.items.get(plan=plan)
    operator = User.objects.create_superuser("operator@example.test")
    CredentialAccessLog.objects.create(order_item=item, user=operator, target="customer_input")
    client.force_login(operator)

    body = panel_page(client, order, "fa")

    timeline, access = body.split('id="order-history-title"', 1)[1].split(
        'id="input-access-history"', 1
    )
    access = access.split("</details>", 1)[0]
    place = list(order.items.order_by("pk")).index(item) + 1
    named = f"محصول {to_persian_digits(place)}، \u2068سرویس نمونه\u2069، \u2068یک ماهه\u2069"
    assert item.pk != place, "positive control: the id differs from the place"
    assert named in access
    # An event of every product is one line that says so; one product's own names it.
    assert "هر ۲ محصول" in timeline and "سفارش ثبت شد" in timeline
    OrderItemEvent.objects.create(
        order_item=item,
        from_status=item.status,
        to_status=item.status,
        actor=OrderItemEvent.Actor.SYSTEM,
        note="یادداشت همین محصول",
    )
    timeline = panel_page(client, order, "fa").split('id="order-history-title"', 1)[1]
    assert named in timeline.split('id="input-access-history"', 1)[0]
    database_id = f"محصول {to_persian_digits(item.pk)}،"
    assert database_id not in timeline and database_id not in access
    # Stored, so its absence from the page is the page's doing and not a lost input.
    assert item.customer_input == target
    assert target not in body


def test_the_order_page_query_count_is_the_same_for_two_items_and_six(
    client, buyer, plan, queries_for
):
    """Both histories name each item from its saved record, so a row must not cost
    a query of its own."""
    operator = User.objects.create_superuser("operator@example.test")
    client.force_login(operator)

    def order_of(count, start, customer):
        plans = []
        for i in range(start, start + count):
            product = Product.objects.create(
                category=plan.product.category,
                name=f"محصول {i}",
                slug=f"history-{i}",
                status=Product.Status.ACTIVE,
            )
            plans.append(
                Plan.objects.create(
                    product=product,
                    title="۱ ماهه",
                    cost_price=1,
                    sale_price=200000,
                    max_quantity=3,
                    input_type=Plan.InputType.NONE,
                    telegram_required=False,
                )
            )
        order = place_order(user=customer, lines=[OrderLine(p, 1) for p in plans])
        for item in order.items.all():
            CredentialAccessLog.objects.create(
                order_item=item, user=operator, target="customer_input"
            )
            OrderItemEvent.objects.create(
                order_item=item,
                from_status=item.status,
                to_status=item.status,
                actor=OrderItemEvent.Actor.SYSTEM,
            )
        return order

    other = User.objects.create_user("other@example.test")
    small, large = order_of(2, 0, buyer), order_of(6, 2, other)

    few, response = queries_for(reverse("admin:orders_order_change", args=[small.pk]))
    assert len(response.context["openings"]) == 2
    many, response = queries_for(reverse("admin:orders_order_change", args=[large.pk]))

    assert len(response.context["openings"]) == 6
    assert many == few
