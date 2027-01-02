"""A cart holds intentions; the catalog supplies every price."""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any, cast

from django.contrib.sessions.models import Session
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpRequest
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.catalog.models import Plan, Product
from apps.catalog.pricing import effective_price
from apps.core.formatting import to_persian_digits
from apps.orders.models import OrderItem
from apps.orders.services import RENEWAL_CLOSED, renewal_refusal

GUEST_CART_ID = "guest_cart_id"
GUEST_AGE = 30 * 86400


def get_cart(request: HttpRequest) -> Cart | None:
    if request.user.is_authenticated:
        return Cart.objects.filter(user_id=request.user.pk).first()
    if key := request.session.session_key:
        return Cart.objects.filter(session_key=key, user__isnull=True).first()
    return None


def _locked_cart(request: HttpRequest, *, create: bool) -> Cart | None:
    lookup: dict[str, Any]
    if request.user.is_authenticated:
        # Admin audit rows reference this user while holding a stock lock.
        if (
            not User.objects.select_for_update(no_key=True)
            .filter(pk=request.user.pk, is_active=True)
            .first()
        ):
            raise PermissionDenied
        lookup = {"user_id": request.user.pk}
    else:
        if request.session.session_key is None:
            if not create:
                return None
            request.session.save()
        if (
            not Session.objects.select_for_update()
            .filter(session_key=request.session.session_key, expire_date__gt=timezone.now())
            .exists()
        ):
            raise ValidationError("سبد خرید را دوباره باز کنید.")
        lookup = {"session_key": request.session.session_key, "user_id": None}
    carts = Cart.objects.select_for_update()
    if create:
        return carts.get_or_create(**lookup)[0]
    return carts.filter(**lookup).first()


def _touch(request: HttpRequest, cart: Cart) -> None:
    Cart.objects.filter(pk=cart.pk).update(updated_at=timezone.now())
    if cart.user_id is None:
        request.session[GUEST_CART_ID] = cart.pk
        request.session.set_expiry(GUEST_AGE)
        request.session.save()


def _available_plan(plan_id: int) -> Plan:
    plan = Plan.objects.filter(
        pk=plan_id, is_available=True, product__in=Product.objects.public()
    ).first()
    if plan is None:
        raise ValidationError("این سرویس فعلاً موجود نیست.")
    return plan


def _validate_quantity(plan: Plan, quantity: int, *, renewing: bool = False) -> None:
    # A renewal extends one account, so its line is one item.
    limit = 1 if plan.requires_customer_input or renewing else plan.max_quantity
    if type(quantity) is not int or quantity < 1:
        raise ValidationError("تعداد خرید باید دست‌کم یک باشد.")
    if quantity > limit:
        raise ValidationError(f"تا {to_persian_digits(limit)} عدد می‌توانید بخرید.")


def _capacity(plan: Plan) -> int:
    if not plan.is_in_stock:
        return 0
    left = plan.stock_left
    return plan.max_quantity if left is None else min(plan.max_quantity, left)


def _check_stock(plan: Plan, quantity: int, *, renewing: bool = False) -> None:
    _validate_quantity(plan, quantity, renewing=renewing)
    available = _capacity(plan)
    if quantity > available:
        if not available:
            raise ValidationError("این سرویس فعلاً موجود نیست.")
        raise ValidationError(f"فقط {to_persian_digits(available)} عدد موجود است.")


def _line(cart: Cart, plan_id: int) -> CartItem | None:
    """The plan's line with the order it renews, whose confidential details stay unread."""
    return (
        cart.items.select_related("renews__plan__product")
        .defer("renews__customer_input")
        .filter(plan_id=plan_id)
        .first()
    )


def _closed_renewal(item: CartItem) -> bool:
    """A renewal that can no longer be bought: its line gives its place to a new purchase."""
    return item.renews is not None and bool(renewal_refusal(item.renews))


@transaction.atomic
def add_to_cart(request: HttpRequest, *, plan_id: int, quantity: int = 1) -> CartItem:
    plan = _available_plan(plan_id)
    # Checkout refuses such a plan (orders.services._price); the buyer hears it here first.
    try:
        plan.validate_input_configuration()
    except ValidationError:
        raise ValidationError(
            "«%(plan)s» را فعلاً فقط از پشتیبانی تلگرام می‌توانید بخرید.",
            params={"plan": plan.name_in_shop},
        ) from None
    _validate_quantity(plan, quantity)
    _check_stock(plan, quantity)
    cart = cast(Cart, _locked_cart(request, create=True))
    Plan.objects.select_for_update().filter(pk=plan_id).first()
    plan = _available_plan(plan_id)
    item = _line(cart, plan_id)
    if item and _closed_renewal(item):
        item.renews, item.quantity = None, 0
    new_quantity = quantity + (item.quantity if item else 0)
    _check_stock(plan, new_quantity, renewing=bool(item and item.renews_id))
    if item:
        item.quantity = new_quantity
        item.save(update_fields=["quantity", "renews"])
    else:
        item = CartItem.objects.create(cart=cart, plan=plan, quantity=quantity)
    _touch(request, cart)
    return item


@transaction.atomic
def set_quantity(request: HttpRequest, *, plan_id: int, quantity: int) -> None:
    if type(quantity) is int and quantity == 0:
        remove_from_cart(request, plan_id=plan_id)
        return
    plan = _available_plan(plan_id)
    _validate_quantity(plan, quantity)
    if cart := _locked_cart(request, create=False):
        Plan.objects.select_for_update().filter(pk=plan_id).first()
        plan = _available_plan(plan_id)
        if item := cart.items.filter(plan_id=plan_id).first():
            _check_stock(plan, quantity, renewing=bool(item.renews_id))
            item.quantity = quantity
            item.save(update_fields=["quantity"])
            _touch(request, cart)
            return
    raise ValidationError("این مورد از سبد خرید حذف شده است.")


def renewable(item: OrderItem) -> bool:
    """When an order item offers renewal: nothing refuses it, and its same plan is on sale and
    in stock as the cart counts it."""
    plan = item.plan
    return (
        plan.product.is_public
        and plan.is_available
        and _capacity(plan) > 0
        and not renewal_refusal(item)
    )


@transaction.atomic
def renew(request: HttpRequest, *, item_id: int) -> CartItem:
    """Put the renewed item's plan in the buyer's cart as one line marked with that item.

    shortcut: a line of the same plan already in the cart becomes the renewal at one item;
    a cart with both a new purchase and a renewal of one plan needs two lines per plan."""
    if (user_id := request.user.pk) is None:
        raise PermissionDenied
    cart = cast(Cart, _locked_cart(request, create=True))
    item = (
        OrderItem.objects.defer("customer_input").filter(pk=item_id, order__user_id=user_id).first()
    )
    if item is None:
        raise PermissionDenied
    item.plan = (
        Plan.objects.select_for_update(of=("self",)).select_related("product").get(pk=item.plan_id)
    )
    if not renewable(item):
        raise ValidationError(renewal_refusal(item) or RENEWAL_CLOSED)
    line, _ = CartItem.objects.update_or_create(
        cart=cart, plan=item.plan, defaults={"quantity": 1, "renews": item}
    )
    _touch(request, cart)
    return line


@transaction.atomic
def remove_from_cart(request: HttpRequest, *, plan_id: int) -> None:
    if cart := _locked_cart(request, create=False):
        Plan.objects.select_for_update().filter(pk=plan_id).first()
        if cart.items.filter(plan_id=plan_id).delete()[0]:
            _touch(request, cart)


@transaction.atomic
def merge_carts(*, user: User, guest_cart_id: int) -> bool:
    """Serialize account edits and merges; return whether a quantity was reduced."""
    if not User.objects.select_for_update(no_key=True).filter(pk=user.pk, is_active=True).first():
        raise PermissionDenied
    carts = list(
        Cart.objects.select_for_update()
        .filter(Q(user_id=user.pk) | Q(pk=guest_cart_id, user__isnull=True))
        .order_by("pk")
    )
    guest = next((cart for cart in carts if cart.user_id is None), None)
    if guest is None:
        return False
    account = next((cart for cart in carts if cart.user_id == user.pk), None)
    # A guest cart's renewal of an item that is not this buyer's is dropped, not carried.
    guest.items.exclude(renews__isnull=True).exclude(renews__order__user_id=user.pk).update(
        renews=None
    )
    guest_items = list(guest.items.order_by("pk"))
    # The products first, as the panel's form takes them: it locks its own plan before the others.
    products = Product.objects.filter(plans__in=[item.plan_id for item in guest_items])
    list(Product.objects.select_for_update().filter(pk__in=products.values("pk")).order_by("pk"))
    plans = {
        plan.pk: plan
        for plan in Plan.objects.select_for_update()
        .filter(pk__in=[item.plan_id for item in guest_items])
        .order_by("pk")
    }
    reduced = False
    for item in guest_items:
        if (plan := plans.get(item.plan_id)) is None:
            continue  # Deleted while this waited for it, and the line went with it.
        existing = _line(account, item.plan_id) if account else None
        if existing and _closed_renewal(existing):
            existing.renews, existing.quantity = item.renews, 0
        quantity = item.quantity + (existing.quantity if existing else 0)
        renewing = (existing or item).renews_id is not None
        limit = 1 if plan.requires_customer_input or renewing else plan.max_quantity
        reduced |= quantity > limit
        quantity = min(quantity, limit)
        if existing:
            existing.quantity = quantity
            existing.save(update_fields=["quantity", "renews"])
        else:
            item.quantity = quantity
            if account:
                item.cart = account
            item.save(update_fields=["quantity", "cart"])
    if account:
        guest.delete()
    else:
        guest.user = user
        guest.session_key = None
        guest.save(update_fields=["user", "session_key"])
        account = guest
    Cart.objects.filter(pk=account.pk).update(updated_at=timezone.now())
    return reduced


def cart_count(request: HttpRequest) -> int:
    if request.user.is_authenticated:
        items = CartItem.objects.filter(cart__user_id=request.user.pk)
    elif key := request.session.session_key:
        items = CartItem.objects.filter(cart__session_key=key, cart__user__isnull=True)
    else:
        return 0
    return items.aggregate(total=Sum("quantity"))["total"] or 0


@dataclass(frozen=True)
class CartLine:
    plan_id: int
    plan: Plan | None
    quantity: int
    unit_price: Decimal
    line_total: Decimal
    unavailable: bool
    quantity_invalid: bool
    max_quantity: int
    renewal: bool = False
    renewal_refusal: str = ""
    # The order a renewal extends, for the buyer to recognise it by.
    renews_order: int | None = None

    @property
    def purchasable(self) -> bool:
        return not (self.unavailable or self.quantity_invalid or self.renewal_refusal)

    @property
    def original_price(self) -> Decimal:
        return max(self.plan.sale_price, self.unit_price) if self.plan else self.unit_price

    @property
    def saving(self) -> Decimal:
        return (self.original_price - self.unit_price) * self.quantity


@dataclass(frozen=True)
class CartSummary:
    lines: list[CartLine]
    total: Decimal

    @property
    def subtotal(self) -> Decimal:
        return sum(
            (line.original_price * line.quantity for line in self.lines if line.purchasable),
            Decimal(0),
        )

    @property
    def saving(self) -> Decimal:
        # Over the same lines as the total, so it never claims a discount on an item left out.
        return sum((line.saving for line in self.lines if line.purchasable), Decimal(0))

    @property
    def delivery_promise(self) -> str:
        """The longest delivery time among the lines, with when it starts.

        Built from the hours alone: a line's `delivery_note` is the operator's own
        sentence for that product and says nothing about the whole cart. Empty when
        a line has no plan to read hours from; the page then keeps the site-wide
        sentence, which is true of every product."""
        if not self.lines or any(line.plan is None for line in self.lines):
            return ""
        hours = max(line.plan.terms.delivery_hours for line in self.lines if line.plan)
        return f"تحویل تا {to_persian_digits(hours)} ساعت پس از تأیید پرداخت"

    @property
    def has_purchasable_items(self) -> bool:
        return any(line.purchasable for line in self.lines)

    @property
    def ready(self) -> bool:
        return bool(self.lines) and all(line.purchasable for line in self.lines)


@dataclass(frozen=True)
class PurchaseOption:
    plan: Plan
    in_cart: int
    max_add: int
    maximum: int

    @property
    def selectable(self) -> bool:
        return self.plan.is_available and self.maximum > 0


def purchase_options(request: HttpRequest | None, plans: list[Plan]) -> list[PurchaseOption]:
    cart = get_cart(request) if request else None
    items = (
        cart.items.select_related("renews__plan__product").defer("renews__customer_input")
        if cart
        else ()
    )
    own = {item.plan_id: item for item in items}
    options = []
    for plan in plans:
        item = own.get(plan.pk)
        quantity = item.quantity if item and not _closed_renewal(item) else 0
        maximum = _capacity(plan)
        options.append(
            PurchaseOption(
                plan,
                quantity,
                max(0, maximum - quantity),
                maximum,
            )
        )
    return options


def cart_summary(cart: Cart | None) -> CartSummary:
    if cart is None:
        return CartSummary([], Decimal(0))
    items = list(
        cart.items.select_related("renews__plan__product", "renews__order")
        .defer("renews__customer_input")
        .order_by("added_at", "pk")
    )
    # A stored plan id must not make a draft's facts public again.
    plans = {
        plan.pk: plan
        for plan in Plan.objects.select_related("product").filter(
            pk__in=[item.plan_id for item in items], product__in=Product.objects.public()
        )
    }
    lines = []
    total = Decimal(0)
    for item in items:
        plan = plans.get(item.plan_id)
        capacity = _capacity(plan) if plan else 0
        if item.renews_id:
            capacity = min(capacity, 1)
        unavailable = plan is None or not plan.is_available or capacity == 0
        invalid = bool(plan and item.quantity > capacity)
        price = effective_price(plan) if plan else Decimal(0)
        amount = price * item.quantity
        refusal = renewal_refusal(item.renews) if item.renews else ""
        if not unavailable and not invalid and not refusal:
            total += amount
        lines.append(
            CartLine(
                item.plan_id,
                plan,
                item.quantity,
                price,
                amount,
                unavailable,
                invalid,
                capacity,
                item.renews_id is not None,
                refusal,
                item.renews.order.order_number if item.renews else None,
            )
        )
    return CartSummary(lines, total)


def purge_guest_carts(batch: int = 1000) -> int:
    """A batch at a time, each committed: however many there are, the job needs little memory,
    leaves the order messages their turn and keeps what it did when it is stopped."""
    cutoff = timezone.now() - timedelta(seconds=GUEST_AGE)
    stale = Cart.objects.filter(user__isnull=True, updated_at__lt=cutoff)
    deleted = 0
    while True:
        with transaction.atomic():
            carts = list(
                stale.select_for_update(skip_locked=True).values_list("pk", flat=True)[:batch]
            )
            Cart.objects.filter(pk__in=carts).delete()
        if not carts:
            return deleted
        deleted += len(carts)
