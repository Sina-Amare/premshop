"""No page's queries grow with the shop.

Each storefront, account and panel page that lists or shows products or orders, the
search suggestions and the bot's order screens are counted three times: in a small
shop, after more products, and after more orders. The two are added separately, so
a count that moves names what moved it, and the three counts must be equal.

The product every detail page shows keeps its reviews and orders while it gains
plans, specs, questions and sections. A new order replaces the one the order pages
show, and every paid order holds the same kinds of item in turn, so a bigger order
differs from a small one only in how many it holds.
"""

from decimal import Decimal
from urllib.parse import urlencode

import pytest
from django.contrib import admin
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.catalog.models import (
    Category,
    Plan,
    PlanSupplierLink,
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
    SupplierItem,
    SupplierItemChange,
    SupplierSnapshot,
)
from apps.orders import services, telegram_panel
from apps.orders import status as order_status
from apps.orders.models import DiscountCode, Order, Review
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.conftest import many_orders as many_orders
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import act
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import claim

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("many_orders")]

# Each paid order's items, in turn: delivered and reviewed, refunded, queued, claimed, waiting.
KINDS = 5
SECTIONS = [
    ProductSection.Kind.BENEFITS,
    ProductSection.Kind.INCLUDES,
    ProductSection.Kind.FREE,
    ProductSection.Kind.AFTER_PAYMENT,
]


class Shop:
    def __init__(self) -> None:
        self.operator = User.objects.create_superuser("operator@example.test")
        self.buyer = User.objects.create_user("buyer@example.test")
        self.category = Category.objects.create(name="نمونه", slug="sample")
        self.cart = Cart.objects.create(user=self.buyer)
        DiscountCode.objects.create(code="SALE", kind="percent", value=Decimal("10"))
        self.products = self.orders = 0
        self.open_order: Order | None = None
        self.product = self._product()
        self.add_products(1, rows=KINDS)
        self.add_orders(1, rows=KINDS)

    def _product(self) -> Product:
        self.products += 1
        product = Product.objects.create(
            category=self.category,
            name=f"سرویس {self.products}",
            slug=f"service-{self.products}",
            status=Product.Status.ACTIVE,
            warranty=Product.Warranty.DAYS_7,
            # Renewable, so a delivered item's renewal check is counted, not skipped.
            renewable=True,
        )
        CartItem.objects.create(cart=self.cart, plan=self._plan(product, 0))
        return product

    def _plan(self, product: Product, row: int) -> Plan:
        return Plan.objects.create(
            product=product,
            title=f"{row + 1} ماهه",
            sale_price=Decimal(200000 + row * 1000),
            cost_price=Decimal("100000"),
            duration_days=30 * (row + 1),
            max_quantity=3,
            input_type=Plan.InputType.NONE,
            telegram_required=False,
            sort_order=row,
        )

    def add_products(self, count: int, rows: int) -> None:
        for _ in range(count):
            self._product()
        for row in range(self.product.plans.count(), rows):
            self._plan(self.product, row)
            ProductSpec.objects.create(
                product=self.product, title=f"ویژگی {row}", value="دارد", sort_order=row
            )
            ProductQuestion.objects.create(
                product=self.product, question=f"پرسش {row}؟", answer="پاسخ.", sort_order=row
            )
            ProductSection.objects.create(
                product=self.product,
                kind=SECTIONS[row % len(SECTIONS)],
                body="متن.",
                sort_order=row,
            )

    def add_orders(self, count: int, rows: int) -> None:
        plans = list(self.product.plans.order_by("sort_order")[:rows])
        for _ in range(count):
            self.orders += 1
            lines = [services.OrderLine(plan, 1) for plan in plans]
            # A customer holds one unpaid order at a time: the last one is cancelled first.
            if self.open_order is None:
                self.open_order = services.place_order(user=self.buyer, lines=lines[:1])
            services.cancel_unpaid_order(
                order_id=self.open_order.pk, actor=self.operator, note="مشتری منصرف شد."
            )
            self.order, items = paid_order(self.buyer, self.operator, lines, code="SALE")
            for row, item in enumerate(items):
                kind = row % KINDS
                if kind in (0, 3):
                    deliver(item, self.operator)
                    item.refresh_from_db()
                if kind == 0:
                    Review.objects.create(
                        order_item=item, rating=5, text="خوب بود.", status=Review.Status.PUBLISHED
                    )
                elif kind == 1:
                    cancel(item, self.operator)
                elif kind == 3:
                    claim(item, self.operator)
                elif kind == 4:
                    act(services.request_input, item, self.operator)
            # Beside it, one order for each list that groups orders apart: a renewal, then
            # orders that are wholly delivered, cancelled (above) and unpaid.
            renewed = items[0]
            renewal = services.OrderLine(renewed.plan, 1, renews_id=renewed.pk)
            paid_order(self.buyer, self.operator, [renewal])
            _, [delivered] = paid_order(self.buyer, self.operator, lines[:1])
            deliver(delivered, self.operator)
            self.open_order = services.place_order(user=self.buyer, lines=lines[:1])
            stranger = User.objects.create_user(f"customer-{self.orders}@example.test")
            self.unpaid = services.place_order(user=stranger, lines=lines[:1])

    def queued_item(self) -> int:
        return self.order.items.order_by("pk")[2].pk


def panel(name: str, *args: object) -> str:
    return reverse(f"admin:{name}", args=args)


ORDER_TABS = ("unpaid", "queued", "waiting", "claims", "renewals", "refunds", "all")


SURFACES = {
    "home": ("visitor", lambda shop: reverse("home")),
    "category": ("visitor", lambda shop: reverse("category", args=[shop.category.slug])),
    "product": ("visitor", lambda shop: reverse("product", args=[shop.product.slug])),
    "search": ("visitor", lambda shop: reverse("search") + "?q=سرویس"),
    "search suggestions": ("visitor", lambda shop: reverse("search-suggest") + "?q=سرویس"),
    "tracking": (
        "visitor",
        lambda shop: reverse("order-tracking", args=[shop.order.tracking_token]),
    ),
    "cart": ("buyer", lambda shop: reverse("cart")),
    "checkout": ("buyer", lambda shop: reverse("checkout")),
    "account": ("buyer", lambda shop: reverse("account")),
    "order list": ("buyer", lambda shop: reverse("order-list")),
    "order": ("buyer", lambda shop: reverse("order-detail", args=[shop.order.order_number])),
    "invoice": ("buyer", lambda shop: reverse("order-invoice", args=[shop.order.order_number])),
    "panel home": ("staff", lambda shop: panel("index")),
    **{
        f"panel {model._meta.label} list": (
            "staff",
            lambda shop, meta=model._meta: panel(f"{meta.app_label}_{meta.model_name}_changelist"),
        )
        for model in admin.site._registry
    },
    **{
        f"panel orders, {tab}": (
            "staff",
            lambda shop, tab=tab: panel("orders_order_changelist") + f"?tab={tab}",
        )
        for tab in ORDER_TABS
    },
    "panel customer": ("staff", lambda shop: panel("accounts_user_change", shop.buyer.pk)),
    "panel category": ("staff", lambda shop: panel("catalog_category_change", shop.category.pk)),
    "panel product": ("staff", lambda shop: panel("catalog_product_change", shop.product.pk)),
    "panel product preview": (
        "staff",
        lambda shop: panel("catalog_product_saved", shop.product.pk),
    ),
    "panel plan": (
        "staff",
        lambda shop: panel("catalog_plan_change", shop.product.plans.first().pk),
    ),
    "panel review": ("staff", lambda shop: panel("orders_review_change", Review.objects.last().pk)),
    "panel discount code": (
        "staff",
        lambda shop: panel("orders_discountcode_change", DiscountCode.objects.get().pk),
    ),
    "panel order": ("staff", lambda shop: panel("orders_order_change", shop.order.pk)),
    "panel delivery": (
        "staff",
        lambda shop: panel("orders_order_deliver", shop.order.pk, shop.queued_item()),
    ),
    "panel refunds": ("staff", lambda shop: panel("orders_order_execute_refunds", shop.order.pk)),
    "panel payment": (
        "staff",
        lambda shop: panel("orders_order_record_manual_payment", shop.unpaid.pk),
    ),
    "panel report": ("staff", lambda shop: panel("orders_order_report")),
    "panel reconciliation": ("staff", lambda shop: panel("orders_order_reconciliation")),
    "panel holiday": ("staff", lambda shop: panel("orders_order_holiday")),
    "panel supplier directory": ("staff", lambda shop: panel("catalog_product_supplier")),
    "panel supplier catalog": (
        "staff",
        lambda shop: panel("catalog_product_supplier_detail", "primary"),
    ),
}


@pytest.mark.parametrize("surface", SURFACES)
def test_a_pages_queries_do_not_grow_with_products_or_orders(client, queries_for, surface):
    role, path = SURFACES[surface]
    shop = Shop()
    if role != "visitor":
        client.force_login(shop.buyer if role == "buyer" else shop.operator)
    few, _ = queries_for(path(shop))
    shop.add_products(4, rows=3 * KINDS)
    with_products, _ = queries_for(path(shop))
    shop.add_orders(3, rows=3 * KINDS)
    with_orders, _ = queries_for(path(shop))
    assert (with_products, with_orders) == (few, few)


@pytest.mark.parametrize("screen", ["home", *(f"l:{key}" for key in order_status.TABS), "order"])
def test_the_bots_screens_do_not_grow_with_products_or_orders(screen):
    shop = Shop()

    def count() -> int:
        name = f"o:{shop.order.order_number}" if screen == "order" else screen
        telegram_panel.render(shop.buyer, name)
        with CaptureQueriesContext(connection) as queries:
            telegram_panel.render(shop.buyer, name)
        return len(queries)

    few = count()
    shop.add_products(4, rows=3 * KINDS)
    with_products = count()
    shop.add_orders(3, rows=3 * KINDS)
    assert (with_products, count()) == (few, few)


def test_the_shop_holds_every_kind_it_promises():
    # Positive control: a kind missing here would leave its queries uncounted above.
    shop = Shop()
    statuses = set(shop.order.items.values_list("status", flat=True))
    assert {
        "DELIVERED",
        "CANCELLED",
        "QUEUED",
        "REPLACEMENT_REQUESTED",
        "AWAITING_INPUT",
    } <= statuses
    assert Review.objects.filter(status="published").exists()
    assert shop.order.discount_amount > 0 and shop.unpaid.items.get().status == "PENDING_PAYMENT"


@pytest.mark.parametrize("tab", ORDER_TABS)
def test_every_order_tab_gains_rows_as_orders_grow(client, tab):
    # Positive control: a tab empty at both sizes would compare no rows with no rows.
    shop = Shop()
    client.force_login(shop.operator)

    def rows() -> int:
        page = client.get(panel("orders_order_changelist"), {"tab": tab})
        return int(page.context_data["cl"].result_count)

    few = rows()
    shop.add_orders(1, rows=KINDS)
    assert 0 < few < rows()


@pytest.mark.parametrize("key", order_status.TABS)
def test_every_bot_list_gains_rows_as_orders_grow(key):
    shop = Shop()

    def rows() -> int:
        _, buttons = telegram_panel.render(shop.buyer, f"l:{key}")
        return sum(
            button.get("callback_data", "").startswith("p:o:") for row in buttons for button in row
        )

    few = rows()
    shop.add_orders(1, rows=KINDS)
    grown = rows()
    # One unpaid order at a time: that list holds its one order at every size.
    assert few > 0 and (grown > few or (key == "unpaid" and grown == few))


def test_supplier_catalog_queries_stay_steady_as_supplier_items_grow(client, queries_for):
    from django.utils import timezone

    owner = User.objects.create_superuser("sup-growth@example.test", phone="09120000881")
    client.force_login(owner)
    now = timezone.now()

    snap = SupplierSnapshot.objects.create(
        key="primary",
        display_name="Primary Bot",
        usdt_rate_toman=Decimal("95000"),
        currency="USD",
        item_count=5,
        fetched_at=now,
        items_synced_at=now,
    )

    category = Category.objects.create(name="خرید از تأمین‌کننده", slug="supplied")

    def seed_items(start: int, count: int) -> None:
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    supplier=snap,
                    product_id=f"sup-{idx:03d}",
                    source_index=idx,
                    name=f"ChatGPT Plus Plan {idx:03d} (28D warranty)",
                    description=f"Details for item {idx:03d}.",
                    search_text=f"chatgpt plus plan {idx:03d} (28d warranty) sup-{idx:03d}",
                    product_type="account",
                    price_amount=Decimal("10.00"),
                    price_currency="USD",
                    usd_equivalent_price=Decimal("10.00"),
                    stock_status="in_stock",
                    available=idx + 1,
                    sold=idx * 2,
                    section_key="chatgpt",
                    warranty_bucket="days_28_plus",
                    warranty_min_days=28,
                )
                for idx in range(start, start + count)
            ]
        )
        SupplierItemChange.objects.bulk_create(
            [
                SupplierItemChange(
                    supplier=snap,
                    product_id=f"sup-{idx:03d}",
                    item_name=f"ChatGPT Plus Plan {idx:03d}",
                    section_key="chatgpt",
                    kind=SupplierItemChange.Kind.PRICE_DROP,
                    old_price_amount=Decimal("12.00"),
                    new_price_amount=Decimal("10.00"),
                    old_currency="USD",
                    new_currency="USD",
                    detected_at=now,
                )
                for idx in range(start, start + count)
            ]
        )
        snap.item_count = start + count
        snap.save(update_fields=["item_count"])
        # Every offer supplies a plan, and the first one supplies all of them.
        items = SupplierItem.objects.filter(source_index__gte=start).order_by("source_index")
        shared = SupplierItem.objects.get(product_id="sup-000")
        for item in items:
            product = Product.objects.create(
                category=category,
                name=f"supplied-{item.product_id}",
                slug=f"supplied-{item.product_id}",
                status=Product.Status.ACTIVE,
                warranty=Product.Warranty.DAYS_28,
            )
            plan = Plan.objects.create(
                product=product,
                title="۱ ماهه",
                sale_price=Decimal("2000000"),
                cost_price=Decimal("950000"),
                duration_days=30,
                input_type=Plan.InputType.NONE,
                telegram_required=False,
            )
            PlanSupplierLink.objects.create(plan=plan, supplier_item=item, priority=1)
            if item != shared:
                PlanSupplierLink.objects.create(plan=plan, supplier_item=shared, priority=2)

    seed_items(0, 5)
    dir_url = panel("catalog_product_supplier")
    dir_few, dir_res_few = queries_for(dir_url)
    assert "Primary Bot" in dir_res_few.content.decode()
    for extra in range(2, 9):
        SupplierSnapshot.objects.create(
            key=f"extra-{extra}",
            display_name=f"Extra Supplier {extra}",
            kind=SupplierSnapshot.Kind.WEBSITE,
            sort_order=extra * 10,
        )
    dir_many, dir_res_many = queries_for(dir_url)
    assert "Extra Supplier 8" in dir_res_many.content.decode()
    assert dir_many == dir_few

    url = panel("catalog_product_supplier_detail", "primary")
    offers_url = panel("catalog_product_supplier_offers")
    changes_url = panel("catalog_product_supplier_changes")
    plan_url = f"{offers_url}?{urlencode({'plan': Plan.objects.latest('pk').pk, 'q': ''})}"
    # One offer with all its plans, and the same offer looking for one more.
    offer_url = panel(
        "catalog_product_supplier_offer", SupplierItem.objects.get(product_id="sup-000").pk
    )
    adding_url = f"{offer_url}?{urlencode({'add': '1', 'plan_q': 'supplied'})}"
    few, res_few = queries_for(url)
    offers_few, _ = queries_for(offers_url)
    plan_few, _ = queries_for(plan_url)
    offer_few, _ = queries_for(offer_url)
    adding_few, _ = queries_for(adding_url)
    changes_few, _ = queries_for(changes_url)
    assert "ChatGPT Plus Plan 004" in res_few.content.decode()

    seed_items(5, 45)
    many, res_many = queries_for(url)
    offers_many, offers_res = queries_for(offers_url)
    plan_many, _ = queries_for(plan_url)
    offer_many, offer_res = queries_for(offer_url)
    adding_many, _ = queries_for(adding_url)
    changes_many, _ = queries_for(changes_url)
    assert offers_res.content.decode().count("supplied-sup-") > 40, "the rows name their plans"
    assert offer_res.content.decode().count('class="link-card"') == 50
    assert "ChatGPT Plus Plan 049" in res_many.content.decode()
    assert many == few
    assert offers_many == offers_few
    assert plan_many == plan_few
    assert offer_many == offer_few
    assert adding_many == adding_few
    assert changes_many == changes_few


def test_messaging_status_and_sms_history_queries_stay_steady_as_attempts_grow(client, queries_for):
    from django.utils import timezone

    from apps.core.models import MailAttempt, SmsAttempt

    owner = User.objects.create_superuser("msg-growth@example.test", phone="09120000882")
    client.force_login(owner)
    now = timezone.now()

    def seed(start: int, count: int) -> None:
        MailAttempt.objects.bulk_create(
            [
                MailAttempt(
                    template="payment_confirmed",
                    recipient_hash=f"{idx:064x}",
                    status=MailAttempt.Status.ACCEPTED,
                    smtp_code=250,
                    created_at=now,
                )
                for idx in range(start, start + count)
            ]
        )
        SmsAttempt.objects.bulk_create(
            [
                SmsAttempt(
                    kind=SmsAttempt.Kind.LOGIN_CODE,
                    mode=SmsAttempt.Mode.BULK,
                    recipient_hash=f"{idx:064x}",
                    status=SmsAttempt.Status.ACCEPTED,
                    delivery_state=SmsAttempt.DeliveryState.DELIVERED,
                    http_status=200,
                    provider_status=1,
                    message_id=90_000 + idx,
                    cost=Decimal("1.00"),
                    created_at=now,
                )
                for idx in range(start, start + count)
            ]
        )

    seed(1, 3)
    status_url = panel("notifications_messaging_status")
    sms_url = panel("core_smsattempt_changelist")
    few_status, _ = queries_for(status_url)
    few_sms, _ = queries_for(sms_url)

    seed(100, 25)
    many_status, _ = queries_for(status_url)
    many_sms, _ = queries_for(sms_url)
    assert many_status == few_status
    assert many_sms == few_sms
