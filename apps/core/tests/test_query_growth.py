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
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
)
from apps.orders import services, telegram_panel
from apps.orders import status as order_status
from apps.orders.models import DiscountCode, Review
from apps.orders.tests.conftest import encryption_keys as encryption_keys
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_paid_cancellation import cancel, paid_order
from apps.orders.tests.test_replacement import claim

pytestmark = pytest.mark.django_db

# Each paid order's items, in turn: delivered and reviewed, refunded, queued, claimed.
KINDS = 4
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
            stranger = User.objects.create_user(f"customer-{self.orders}@example.test")
            self.unpaid = services.place_order(user=stranger, lines=lines[:1])

    def queued_item(self) -> int:
        return self.order.items.order_by("pk")[2].pk


def panel(name: str, *args: object) -> str:
    return reverse(f"admin:{name}", args=args)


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
        for tab in ("unpaid", "queued", "waiting", "claims", "renewals", "refunds", "all")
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
    assert {"DELIVERED", "CANCELLED", "QUEUED", "REPLACEMENT_REQUESTED"} <= statuses
    assert Review.objects.filter(status="published").exists()
    assert shop.order.discount_amount > 0 and shop.unpaid.items.get().status == "PENDING_PAYMENT"
