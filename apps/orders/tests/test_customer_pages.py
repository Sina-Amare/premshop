import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError

from apps.accounts.models import User
from apps.accounts.urls import urlpatterns as account_urls
from apps.cart.urls import urlpatterns as cart_urls
from apps.catalog.models import Category, Plan, Product
from apps.core import support
from apps.core.formatting import format_toman, to_persian_digits
from apps.orders import services
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.services import OrderLine
from apps.orders.tests.test_order_detail import second_plan
from apps.orders.urls import urlpatterns as order_urls

pytestmark = pytest.mark.django_db


def purchase(buyer, plan, quantity=1):
    return services.place_order(user=buyer, lines=[OrderLine(plan, quantity)])


def privacy_headers(response):
    assert "no-store" in response["Cache-Control"]
    assert "noindex" in response["X-Robots-Tag"]
    assert response["Referrer-Policy"] == "no-referrer"


def test_order_list_and_account_current_summary_are_owner_only(client, buyer, plan):
    order = purchase(buyer, plan, 2)
    other = User.objects.create_user("other@example.test")
    hidden = purchase(other, plan)
    client.force_login(buyer)
    response = client.get(reverse("order-list"))
    body = response.content.decode()
    assert response.status_code == 200
    assert to_persian_digits(order.order_number) in body
    assert to_persian_digits(hidden.order_number) not in body
    assert "سفارش‌ها" in body and "در انتظار پرداخت" in body
    assert reverse("order-detail", args=[order.order_number]) in body
    assert body.count(reverse("order-detail", args=[order.order_number])) == 1
    account = client.get(reverse("account"))
    assert reverse("order-detail", args=[order.order_number]) in account.content.decode()
    assert reverse("order-detail", args=[hidden.order_number]) not in account.content.decode()


def test_account_page_names_itself_and_leads_with_the_order_in_progress(client, buyer, plan):
    purchase(buyer, plan)
    client.force_login(buyer)
    body = client.get(reverse("account")).content.decode()
    main = body.split('class="acct__main"', 1)[1].split("</main>", 1)[0]
    assert re.findall(r"<h1[^>]*>(.*?)</h1>", main, re.S) == ["اطلاعات حساب"]
    assert main.index("current-order-title") < main.index("ایمیل") < main.index("پشتیبانی")
    h2s = [
        re.sub(r"<[^>]+>|\s+", " ", t).strip()
        for t in re.findall(r"<h2[^>]*>(.*?)</h2>", main, re.S)
    ]
    assert h2s[0] == "سفارش در جریان" and h2s[-1] == "پشتیبانی"


def test_detail_groups_frozen_category_facts_and_represents_order_total_once(client, buyer, plan):
    order = services.place_order(
        user=buyer, lines=[OrderLine(plan, 2), OrderLine(second_plan(), 1)]
    )
    frozen_name, frozen_category, frozen_title = (
        plan.product.name,
        plan.product.category.name,
        plan.title,
    )
    Product.objects.filter(pk=plan.product_id).update(name="نام جدید", status=Product.Status.DRAFT)
    type(plan.product.category).objects.filter(pk=plan.product.category_id).update(
        name="دسته‌ی جدید"
    )
    Plan.objects.filter(pk=plan.pk).update(title="پلن جدید", sale_price=1)
    client.force_login(buyer)
    response = client.get(reverse("order-detail", args=[order.order_number]))
    body = response.content.decode()
    assert all(value in body for value in (frozen_name, frozen_category, frozen_title, "۷ روز"))
    assert "نام جدید" not in body and "پلن جدید" not in body
    assert body.count("data-order-total") == 1
    assert "تعداد: ۲" in body
    assert "قیمت واحد" in body and format_toman(200000, with_unit=False) in body
    assert "در انتظار پرداخت" in body and "هنوز پرداخت نشده" not in body


@pytest.mark.parametrize("staff, status", [(False, 404), (True, 302)])
@pytest.mark.parametrize("endpoint", ["order-detail", "order-invoice", "order-cancel"])
def test_another_customer_and_staff_receive_no_order_details(
    client, buyer, plan, endpoint, staff, status
):
    """Another customer gets a 404; staff are never signed in on the shop, so the
    shop sends them to its sign-in like any visitor."""
    order = purchase(buyer, plan)
    stranger = User.objects.create_user("stranger@example.test", is_staff=staff)
    client.force_login(stranger)
    url = reverse(endpoint, args=[order.order_number])
    response = (
        client.post(url, {"confirm": "yes"}) if endpoint == "order-cancel" else client.get(url)
    )
    assert response.status_code == status
    assert to_persian_digits(order.order_number) not in response.content.decode()
    assert order.tracking_token not in response.content.decode()
    assert order.items.get().status == OrderItem.Status.PENDING_PAYMENT


def test_cancellation_requires_post_confirmation_csrf_and_releases_whole_order_once(
    client, buyer, plan
):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=3)
    order = purchase(buyer, plan, 2)
    url = reverse("order-cancel", args=[order.order_number])
    client.force_login(buyer)
    assert client.get(url).status_code == 405
    assert client.post(url).status_code == 400
    csrf = Client(enforce_csrf_checks=True)
    csrf.force_login(buyer)
    assert csrf.post(url, {"confirm": "yes"}).status_code == 403
    assert client.post(url, {"confirm": "yes"}).status_code == 302
    assert client.post(url, {"confirm": "yes"}).status_code == 302
    assert set(order.items.values_list("status", flat=True)) == {OrderItem.Status.CANCELLED}
    plan.refresh_from_db()
    assert plan.stock_quantity == 3
    assert OrderItemEvent.objects.filter(order_item__order=order).count() == 4


def test_terminal_order_cannot_be_cancelled_and_overdue_get_never_mutates(client, buyer, plan):
    order = purchase(buyer, plan)
    type(order).objects.filter(pk=order.pk).update(
        unpaid_expires_at=timezone.now() - timedelta(seconds=1)
    )
    client.force_login(buyer)
    response = client.get(reverse("order-detail", args=[order.order_number]))
    assert "پایان مهلت پرداخت" in response.content.decode()
    assert order.items.get().status == OrderItem.Status.PENDING_PAYMENT
    order.items.update(status=OrderItem.Status.QUEUED)
    assert (
        client.post(
            reverse("order-cancel", args=[order.order_number]), {"confirm": "yes"}
        ).status_code
        == 400
    )
    assert order.items.get().status == OrderItem.Status.QUEUED


def test_invoice_is_standalone_owner_only_and_has_no_private_values(client, buyer, plan):
    order = purchase(buyer, plan, 2)
    order.items.update(customer_input="DO-NOT-RENDER-INPUT")
    OrderItemEvent.objects.create(
        order_item=order.items.first(),
        from_status=None,
        to_status=OrderItem.Status.PENDING_PAYMENT,
        actor=OrderItemEvent.Actor.OPERATOR,
        note="DO-NOT-RENDER-NOTE",
    )
    client.force_login(buyer)
    response = client.get(reverse("order-invoice", args=[order.order_number]))
    body = response.content.decode()
    assert response.status_code == 200
    privacy_headers(response)
    assert "فاکتور سفارش" in body and "این فاکتور رسید پرداخت نیست." in body
    assert "دانلود تصویر فاکتور" in body and "در انتظار پرداخت" in body
    assert to_persian_digits(order.order_number) in body
    assert "تعداد: ۲" in body
    for forbidden in (
        buyer.email,
        order.tracking_token,
        "DO-NOT-RENDER-INPUT",
        "DO-NOT-RENDER-NOTE",
        "@premshop_support",
        "100000",
    ):
        assert forbidden not in body
    assert set(response.context["invoice_data"]) == {
        "number",
        "date",
        "status",
        "lines",
        "subtotal",
        "discount",
        "discount_code",
        "total",
        "returned",
        "owed",
        "notice",
        "paid",
    }
    services.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    assert (
        "لغوشده" in client.get(reverse("order-invoice", args=[order.order_number])).content.decode()
    )


def test_the_invoice_names_a_discount_code_and_prints_no_discount_without_one(client, buyer, plan):
    from apps.orders.models import DiscountCode

    client.force_login(buyer)
    plain = purchase(buyer, plan)
    data = client.get(reverse("order-invoice", args=[plain.order_number])).context["invoice_data"]
    assert data["discount"] == "" and data["discount_code"] == ""
    services.cancel_unpaid_order(order_id=plain.pk, actor=buyer)
    DiscountCode.objects.create(code="SAVE10", kind="fixed", value=10000)
    order = services.place_order(user=buyer, lines=[OrderLine(plan, 1)], discount_code="SAVE10")
    response = client.get(reverse("order-invoice", args=[order.order_number]))
    assert response.context["invoice_data"]["discount"] == "۱۰,۰۰۰ تومان"
    assert response.context["invoice_data"]["discount_code"] == "SAVE10"
    assert "<dt>تخفیف <bdi>SAVE10</bdi></dt>" in response.content.decode()


def test_invoice_shows_returned_and_owed_refunds_when_nonzero(client, buyer, plan):
    from apps.accounts.models import User
    from apps.payments.models import Refund
    from apps.payments.services import execute_refunds, record_manual_payment

    operator = User.objects.create_superuser("invoice-op@example.test")
    order = purchase(buyer, plan, 2)
    record_manual_payment(
        order_id=order.pk, actor=operator, amount=order.total_amount, bank_ref="inv-ref-1"
    )
    client.force_login(buyer)

    paid_resp = client.get(reverse("order-invoice", args=[order.order_number]))
    paid_body = paid_resp.content.decode()
    assert paid_resp.context["invoice_data"]["returned"] == ""
    assert paid_resp.context["invoice_data"]["owed"] == ""
    assert 'data-money="returned"' not in paid_body and 'data-money="owed"' not in paid_body

    first, second = order.items.order_by("pk")
    for item in (first, second):
        services.cancel_paid_item(
            order_id=order.pk,
            item_id=item.pk,
            actor=operator,
            expected_event_id=item.events.latest("pk").pk,
            reason="supply_failure",
            note="تأمین نشد",
        )
    executed_refund = Refund.objects.get(order_item=first)
    execute_refunds(
        order_id=order.pk,
        refund_ids=[executed_refund.pk],
        actor=operator,
        amount=executed_refund.amount,
        destination_kind="card",
        destination_last4="1234",
        bank_ref="inv-refund-1",
        executed_at=timezone.now(),
    )

    resp = client.get(reverse("order-invoice", args=[order.order_number]))
    body = resp.content.decode()
    assert resp.context["invoice_data"]["returned"] == "۲۰۰,۰۰۰ تومان"
    assert resp.context["invoice_data"]["owed"] == "۲۰۰,۰۰۰ تومان"
    assert '<div data-money="returned"><dt>مبلغ برگشتی</dt><dd>۲۰۰,۰۰۰ تومان</dd></div>' in body
    assert (
        '<div data-money="owed"><dt>در انتظار بازگشت وجه</dt><dd>۲۰۰,۰۰۰ تومان</dd></div>' in body
    )


def shows_number(number: int, text: str) -> bool:
    # A point only exempts it inside a decimal, the way icon path data writes numbers.
    return bool(re.search(rf"(?<![\d.]){number}(?!\.?\d)", text))


@pytest.mark.parametrize(
    "text,shown",
    [
        ("<p>Order 1067.</p>", True),
        ('<a href="/files/order-1067.pdf">', True),
        ("/account/orders/1067/", True),
        ('<path d="M211.851067,545"/>', False),
        ("1067.5", False),
        ("0.1067", False),
        ("10670", False),
    ],
)
def test_a_number_counts_only_when_no_other_number_continues_it(text, shown):
    assert shows_number(1067, text) is shown


def test_tracking_is_an_allowlist_of_frozen_names_statuses_and_times(client, buyer, plan):
    order = purchase(buyer, plan)
    # 1067 also sits inside the icon sprite's path data ("211.851067").
    type(order).objects.filter(pk=order.pk).update(order_number=1067)
    order.refresh_from_db()
    order.items.update(customer_input="PRIVATE-INPUT")
    OrderItemEvent.objects.create(
        order_item=order.items.first(),
        from_status=None,
        to_status=OrderItem.Status.PENDING_PAYMENT,
        actor=OrderItemEvent.Actor.OPERATOR,
        note="PRIVATE-NOTE",
    )
    response = client.get(reverse("order-tracking", args=[order.tracking_token]))
    body = response.content.decode()
    assert response.status_code == 200
    privacy_headers(response)
    assert plan.product.name in body and "در انتظار پرداخت" in body
    for forbidden in (
        buyer.email,
        order.tracking_token,
        plan.title,
        "PRIVATE-INPUT",
        "PRIVATE-NOTE",
        to_persian_digits(order.order_number),
        "200000",
        format_toman(200000),
        "100000",
        "فاکتور",
        "@premshop_support",
    ):
        assert forbidden not in body
    assert not shows_number(order.order_number, body)
    assert set(response.context["tracking"][0]) == {
        "name",
        "pill",
        "status",
        "created_at",
        "timeline",
    }
    assert set(response.context["tracking"][0]["timeline"][0]) == {"status", "at"}


def test_invalid_tracking_is_uniform_and_rate_limits_use_no_raw_tokens(client, buyer, plan):
    order = purchase(buyer, plan)
    first = client.get("/track/not-a-token/")
    second = client.get("/track/" + "x" * 150 + "/")
    assert first.status_code == second.status_code == 404
    assert first.content == second.content
    privacy_headers(first)
    url = reverse("order-tracking", args=[order.tracking_token])
    cache.clear()
    for _ in range(30):
        assert client.get(url).status_code == 200
    limited = client.get(url)
    assert limited.status_code == 429
    privacy_headers(limited)
    assert order.tracking_token not in repr(cache._cache)


def test_tracking_cache_and_unexpected_errors_keep_private_headers_and_body(
    client, buyer, plan, settings
):
    order = purchase(buyer, plan)
    url = reverse("order-tracking", args=[order.tracking_token])
    with patch("apps.core.ratelimit.cache.add", side_effect=RedisConnectionError(url)):
        response = client.get(url)
    assert response.status_code == 503
    privacy_headers(response)
    assert order.tracking_token not in response.content.decode()
    assert "@premshop_support" not in response.content.decode()
    client.raise_request_exception = False
    settings.DEBUG = False
    with patch("apps.orders.views.order_for_tracking", side_effect=RuntimeError(url)):
        response = client.get(url)
    assert response.status_code == 500
    privacy_headers(response)
    assert order.tracking_token not in response.content.decode()
    assert "@premshop_support" not in response.content.decode()


def test_empty_order_list_is_useful_without_javascript(client, buyer):
    client.force_login(buyer)
    response = client.get(reverse("order-list"))
    assert "هنوز سفارشی ثبت نکرده‌اید." in response.content.decode()
    assert reverse("home") in response.content.decode()


def test_customer_projections_do_not_read_encrypted_inputs(client, buyer, plan):
    order = purchase(buyer, plan)
    client.force_login(buyer)
    with patch.object(
        OrderItem._meta.get_field("customer_input"),
        "from_db_value",
        side_effect=AssertionError("Private field read"),
    ):
        for name, args in [
            ("order-list", []),
            ("order-detail", [order.order_number]),
            ("order-invoice", [order.order_number]),
            ("order-tracking", [order.tracking_token]),
        ]:
            assert client.get(reverse(name, args=args)).status_code == 200


def test_tracking_method_errors_keep_http_and_privacy_headers(client, buyer, plan):
    order = purchase(buyer, plan)
    response = client.put(reverse("order-tracking", args=[order.tracking_token]))
    assert response.status_code == 405
    assert response["Allow"] == "GET"
    privacy_headers(response)
    assert response["X-Frame-Options"] == "DENY"
    assert response["X-Content-Type-Options"] == "nosniff"


def test_token_budget_applies_across_networks(client, buyer, plan):
    order = purchase(buyer, plan)
    url = reverse("order-tracking", args=[order.tracking_token])
    for network in ("192.0.2.1", "192.0.2.2"):
        for _ in range(30):
            assert client.get(url, REMOTE_ADDR=network).status_code == 200
    response = client.get(url, REMOTE_ADDR="192.0.2.3")
    assert response.status_code == 429 and response["Retry-After"] == "60"


@pytest.mark.usefixtures("many_orders")
def test_order_history_is_paginated_without_splitting_one_order(client, buyer, plan):
    for _ in range(22):
        order = purchase(buyer, plan)
        services.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    client.force_login(buyer)
    first = client.get(reverse("order-list"))
    last = client.get(reverse("order-list"), {"page": "2"})
    assert len(first.context["summaries"]) == 20
    assert len(last.context["summaries"]) == 2
    assert first.content.decode().count("data-order-total") == 20
    assert last.content.decode().count("data-order-total") == 2


def test_legacy_category_fallback_and_mixed_terminal_status_use_only_frozen_facts():
    from apps.orders import status as order_status
    from apps.orders.selectors import grouped_items

    item = OrderItem(
        product_snapshot={"name": "محصول قبلی", "plan_title": "پلن قبلی"},
        price_snapshot=Decimal(200000),
        status=OrderItem.Status.DELIVERED,
    )
    cancelled = OrderItem(
        product_snapshot=item.product_snapshot,
        price_snapshot=item.price_snapshot,
        status=OrderItem.Status.CANCELLED,
    )
    groups = grouped_items([item, cancelled])
    assert groups[0]["name"] == "محصولات سفارش"
    assert len(groups[0]["lines"]) == 2
    # One ranking: a delivered line leads a cancelled one, and the customer's move leads both.
    assert order_status.lead_state(["delivered", "cancelled"]) == "delivered"
    assert order_status.pill(order_status.lead_state(["delivered", "unpaid"]))["label"] == (
        "در انتظار پرداخت"
    )


def test_public_tracking_does_not_distinguish_one_from_repeated_identical_units(
    client, buyer, plan
):
    import time_machine

    other = User.objects.create_user("one-unit@example.test")
    with time_machine.travel("2026-10-29 08:00:00", tick=False):
        one = purchase(other, plan)
        many = purchase(buyer, plan, 2)
    first = client.get(reverse("order-tracking", args=[one.tracking_token]))
    second = client.get(reverse("order-tracking", args=[many.tracking_token]))
    assert len(first.context["tracking"]) == len(second.context["tracking"]) == 1
    assert first.content == second.content


def test_invoice_identifies_each_line_in_a_mixed_terminal_order(client, buyer, plan):
    order = purchase(buyer, plan, 2)
    first, second = order.items.order_by("pk")
    OrderItem.objects.filter(pk=first.pk).update(
        status=OrderItem.Status.DELIVERED, delivered_at=timezone.now()
    )
    OrderItem.objects.filter(pk=second.pk).update(
        status=OrderItem.Status.CANCELLED,
        cancel_reason=OrderItem.CancelReason.CUSTOMER_BEFORE_PAYMENT,
    )
    client.force_login(buyer)
    response = client.get(reverse("order-invoice", args=[order.order_number]))
    lines = response.context["invoice_data"]["lines"]
    assert {line["status"] for line in lines} == {"تحویل‌شده", "لغوشده"}
    body = response.content.decode()
    assert "وضعیت: تحویل‌شده" in body and "وضعیت: لغوشده" in body


def test_https_redirects_also_protect_private_tracking_headers(client, settings):
    settings.SECURE_SSL_REDIRECT = True
    response = client.get("/track/redirect-token/")
    assert response.status_code == 301
    privacy_headers(response)


def more_plans(count, start):
    category = Category.objects.get_or_create(slug="counted", defaults={"name": "شمارش"})[0]
    plans = []
    for i in range(start, start + count):
        product = Product.objects.create(
            category=category, name=f"محصول {i}", slug=f"counted-{i}", status=Product.Status.ACTIVE
        )
        plans.append(
            Plan.objects.create(
                product=product,
                title="۱ ماهه",
                cost_price=Decimal("1"),
                sale_price=Decimal("200000"),
                duration_days=30,
                max_quantity=3,
                input_type=Plan.InputType.NONE,
                telegram_required=False,
            )
        )
    return plans


def test_order_list_query_count_is_the_same_for_two_orders_and_six(client, buyer, queries_for):
    def add(start, stop):
        for i in range(start, stop):
            lines = [OrderLine(plan, 1) for plan in more_plans(2, i * 2)]
            services.cancel_unpaid_order(
                order_id=services.place_order(user=buyer, lines=lines).pk, actor=buyer
            )

    client.force_login(buyer)
    add(0, 2)
    few, response = queries_for(reverse("order-list"))
    assert len(response.context["summaries"]) == 2
    add(2, 6)

    many, response = queries_for(reverse("order-list"))

    assert len(response.context["summaries"]) == 6
    assert many == few


def test_order_detail_query_count_is_the_same_for_three_lines_and_nine(client, buyer, queries_for):
    client.force_login(buyer)
    first = more_plans(3, 0)
    order = services.place_order(user=buyer, lines=[OrderLine(plan, 1) for plan in first])
    url = reverse("order-detail", args=[order.order_number])
    few, response = queries_for(url)
    assert response.context["order"].items.count() == 3
    services.cancel_unpaid_order(order_id=order.pk, actor=buyer)
    big = services.place_order(user=buyer, lines=[OrderLine(plan, 1) for plan in more_plans(9, 3)])

    many, response = queries_for(reverse("order-detail", args=[big.order_number]))

    assert response.context["order"].items.count() == 9
    assert many == few


def test_the_order_page_tells_the_customer_where_to_send_the_order_number(client, buyer, plan):
    order = purchase(buyer, plan)
    client.force_login(buyer)
    details = support.details()

    body = client.get(reverse("order-detail", args=[order.order_number])).content.decode()

    # Unpaid: paying through support is the action, so the card says what to send, once.
    assert "شماره‌ی سفارش و شناسه‌ی پشتیبانی را در تلگرام برای پشتیبانی بفرستید." in body
    assert "در تلگرام، شماره‌ی سفارش و شناسه‌ی پشتیبانی را بفرستید." not in body
    assert f'<a href="{details["telegram_url"]}"' in body
    assert f'<a href="mailto:{details["email"]}"' in body


def test_a_bad_tracking_link_gives_telegram_support_as_plain_text(client):
    details = support.details()

    response = client.get("/track/not-a-token/")
    body = response.content.decode()

    assert response.status_code == 404
    assert "شماره‌ی سفارش را دارید" in body
    assert details["telegram"] in body and details["email"] not in body
    # A link off this page would carry the bad address as a Referer or a body.
    assert "t.me" not in body and "mailto:" not in body


@pytest.mark.parametrize(
    ("email", "telegram_id", "bot_enabled", "promised"),
    [
        ("", None, False, False),
        ("", None, True, False),
        ("buyer@example.test", None, False, True),
        ("", 4242, True, True),
        ("", 4242, False, False),
    ],
)
def test_the_order_page_promises_news_only_when_news_can_reach_the_customer(
    client, plan, email, telegram_id, bot_enabled, promised, settings
):
    from apps.payments.services import record_manual_payment

    settings.TELEGRAM_BOT_TOKEN = "test" if bot_enabled else ""  # nosec B105
    plan.input_type, plan.max_quantity = "none", 1
    plan.save()
    customer = User.objects.create_user(
        email or "buyer@gmail.com", phone="09121112244", telegram_id=telegram_id
    )
    order = services.place_order(user=customer, lines=[OrderLine(plan, 1, None)])
    if not email:
        # These orders could be placed before checkout required a delivery contact.
        User.objects.filter(pk=customer.pk).update(email="")
        Order.objects.filter(pk=order.pk).update(placement_email="")
    record_manual_payment(
        order_id=order.pk,
        actor=User.objects.create_superuser("operator@example.test"),
        amount=order.total_amount,
        bank_ref="BANKREF-5512",
    )
    client.force_login(customer)

    page = client.get(reverse("order-detail", args=[order.order_number])).content.decode()

    assert ("پس از تحویل خبر می‌دهیم." in page) is promised
    assert ("ایمیلتان را ثبت کنید" in page) is not promised
    assert ("یا تلگرام را وصل کنید" in page) is (bot_enabled and not promised)


def test_a_form_sent_after_the_sign_in_ended_leads_back_to_its_page(client, buyer, plan):
    """These addresses answer no GET, so signing in and going to one of them gave a blank page."""
    order = purchase(buyer, plan)
    values = {"order_number": order.order_number, "item_id": order.items.get().pk}
    page = reverse("order-detail", args=[order.order_number]) + "?from=list"
    sent = []
    for route in (*order_urls, *cart_urls, *account_urls):
        kwargs = {name: values[name] for name in route.pattern.converters if name in values}
        if len(kwargs) < len(route.pattern.converters):
            continue  # The tracking page asks for no sign-in.
        visitor = Client(headers={"referer": f"http://testserver{page}"})
        response = visitor.post(reverse(route.name, kwargs=kwargs))
        location = urlsplit(response.headers.get("Location", ""))
        if location.path != "/login/" or not location.query:
            continue  # Open to a visitor, or signing out.
        assert parse_qs(location.query) == {"next": [page]}, route.name
        assert (
            "درخواستتان ثبت نشد." in visitor.get(response["Location"], follow=True).content.decode()
        )
        sent.append(route.name)
    assert {"order-support-replace", "order-claim", "cart-renew", "account-telegram"} <= set(sent)
    client.force_login(buyer)
    assert client.get(page).status_code == 200


@pytest.mark.parametrize("referer", ["", "https://elsewhere.test/account/", "//elsewhere.test/x"])
def test_a_form_from_nowhere_known_asks_for_a_sign_in_and_nothing_more(client, referer):
    response = client.post(reverse("cart-renew", args=[1]), headers={"referer": referer})
    assert response["Location"] == "/login/"
