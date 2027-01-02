import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from queue import Queue
from threading import Event

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.cart.services import merge_carts
from apps.catalog.models import Plan, Product
from apps.core.formatting import format_jalali, to_persian_digits
from apps.notifications.services import confirmation_context
from apps.orders import services
from apps.orders import status as order_status
from apps.orders.models import Order, OrderItem, OrderItemEvent
from apps.orders.services import OrderLine
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_lifecycle_concurrency import in_connection, wait_for_lock
from apps.orders.tests.test_paid_cancellation import paid_order
from apps.payments import services as payments

pytestmark = pytest.mark.django_db


@pytest.fixture
def delivered(buyer, plan, operator):
    Product.objects.filter(pk=plan.product_id).update(renewable=True)
    plan.refresh_from_db()
    order, [item] = paid_order(buyer, operator, [OrderLine(plan, 1)])
    deliver(item, operator, expires_at=timezone.localdate() + timedelta(days=10))
    item.refresh_from_db()
    return item


def detail(client, item):
    client.force_login(item.order.user)
    return client.get(reverse("order-detail", args=[item.order.order_number]))


def renew(client, item, user=None):
    client.force_login(user or item.order.user)
    return client.post(reverse("cart-renew", args=[item.pk]))


# The offer on the order page


def test_a_delivered_renewable_item_offers_renewal_at_its_own_anchor(client, delivered):
    page = detail(client, delivered).content.decode()
    assert f'id="renew-{delivered.pk}"' in page
    assert reverse("cart-renew", args=[delivered.pk]) in page


@pytest.mark.parametrize(
    "change",
    [
        lambda plan: Product.objects.filter(pk=plan.product_id).update(renewable=False),
        lambda plan: Plan.objects.filter(pk=plan.pk).update(is_available=False),
        lambda plan: Plan.objects.filter(pk=plan.pk).update(stock_quantity=0),
        lambda plan: Product.objects.filter(pk=plan.product_id).update(
            status=Product.Status.UNAVAILABLE
        ),
    ],
    ids=["not-renewable", "off-sale", "out-of-stock", "product-withdrawn"],
)
def test_no_offer_when_the_plan_cannot_be_bought_again(client, delivered, plan, change):
    change(plan)
    page = detail(client, delivered).content.decode()
    assert f'id="renew-{delivered.pk}"' not in page
    assert renew(client, delivered).status_code == 400
    assert not CartItem.objects.exists()


def test_an_item_not_yet_delivered_offers_nothing_and_is_refused(client, buyer, plan, operator):
    Product.objects.filter(pk=plan.product_id).update(renewable=True)
    order, [item] = paid_order(buyer, operator, [OrderLine(plan, 1)])
    page = detail(client, item).content.decode()
    assert f'id="renew-{item.pk}"' not in page
    assert renew(client, item).status_code == 400
    assert not CartItem.objects.exists()


# The renewal POST


def test_renewing_puts_the_same_plan_in_the_cart_marked_and_goes_to_the_cart(client, delivered):
    response = renew(client, delivered)
    assert response.status_code == 302 and response["Location"] == reverse("cart")
    line = CartItem.objects.get()
    assert (line.cart.user_id, line.plan_id, line.quantity, line.renews_id) == (
        delivered.order.user_id,
        delivered.plan_id,
        1,
        delivered.pk,
    )


def test_someone_elses_item_is_not_found(client, delivered):
    other = User.objects.create_user("other@example.test")
    assert renew(client, delivered, user=other).status_code == 404
    assert not CartItem.objects.exists()


def test_a_guest_is_sent_to_sign_in(client, delivered):
    response = client.post(reverse("cart-renew", args=[delivered.pk]))
    assert response.status_code == 302 and response["Location"] != reverse("cart")
    assert not CartItem.objects.exists()


def test_renewal_takes_over_a_line_of_the_same_plan_at_one(client, delivered):
    cart = Cart.objects.create(user=delivered.order.user)
    CartItem.objects.create(cart=cart, plan=delivered.plan, quantity=3)
    renew(client, delivered)
    line = CartItem.objects.get()
    assert (line.quantity, line.renews_id) == (1, delivered.pk)


def test_a_renewal_line_stays_at_one(client, delivered):
    renew(client, delivered)
    response = client.post(reverse("cart-add"), {"plan": delivered.plan_id, "quantity": 1})
    assert response.status_code == 400
    assert CartItem.objects.get().quantity == 1


def test_a_renewal_line_shows_no_stepper_even_when_the_plan_allows_more(client, delivered):
    Plan.objects.filter(pk=delivered.plan_id).update(max_quantity=5)
    renew(client, delivered)
    page = client.get(reverse("cart")).content.decode()
    assert "cart-stepper" not in page and "حداکثر" not in page
    CartItem.objects.update(renews=None)
    assert "cart-stepper" in client.get(reverse("cart")).content.decode()
    # Stock down to one is not a renewal: the field stays, so an edit in progress is kept.
    Plan.objects.filter(pk=delivered.plan_id).update(stock_quantity=1)
    assert "cart-stepper" in client.get(reverse("cart")).content.decode()


# Through checkout to the order


def test_checkout_records_which_item_the_order_renews(client, delivered):
    renew(client, delivered)
    buyer = delivered.order.user
    quote = payments.quote_checkout(user=buyer)
    order = payments.checkout(
        user=buyer, quote=quote.token, checkout_id=uuid.uuid4(), customer_inputs={}
    )
    [item] = order.items.all()
    assert item.renews_id == delivered.pk
    assert list(delivered.renewals.all()) == [item]


def test_placement_refuses_a_renewal_of_another_buyers_item(delivered):
    other = User.objects.create_user("other@example.test")
    with pytest.raises(ValidationError):
        services.place_order(
            user=other, lines=[OrderLine(delivered.plan, 1, renews_id=delivered.pk)]
        )


def test_placement_refuses_a_renewal_of_another_plan_or_more_than_one(delivered, plan):
    other = Plan.objects.create(
        product=plan.product,
        title="سه ماهه",
        sale_price=500000,
        cost_price=300000,
        duration_days=90,
        max_quantity=3,
    )
    for line in (
        OrderLine(other, 1, renews_id=delivered.pk),
        OrderLine(plan, 2, renews_id=delivered.pk),
    ):
        with pytest.raises(ValidationError):
            services.place_order(user=delivered.order.user, lines=[line])


def test_a_guest_cart_merged_at_sign_in_drops_a_renewal_of_someone_elses_item(delivered):
    stranger = User.objects.create_user("stranger@example.test")
    guest = Cart.objects.create(session_key="s" * 32)
    CartItem.objects.create(cart=guest, plan=delivered.plan, quantity=1, renews=delivered)
    merge_carts(user=stranger, guest_cart_id=guest.pk)
    line = CartItem.objects.get()
    assert (line.cart.user_id, line.renews_id) == (stranger.pk, None)


def test_a_guest_cart_merged_at_sign_in_keeps_a_renewal_of_the_buyers_own_item(delivered):
    guest = Cart.objects.create(session_key="s" * 32)
    CartItem.objects.create(cart=guest, plan=delivered.plan, quantity=1, renews=delivered)
    merge_carts(user=delivered.order.user, guest_cart_id=guest.pk)
    assert CartItem.objects.get().renews_id == delivered.pk


def test_a_new_purchase_merged_at_sign_in_replaces_a_renewal_that_closed(delivered):
    renewal_line(delivered)
    ended(delivered, 30)
    guest = Cart.objects.create(session_key="s" * 32)
    CartItem.objects.create(cart=guest, plan=delivered.plan, quantity=1)
    merge_carts(user=delivered.order.user, guest_cart_id=guest.pk)
    line = CartItem.objects.get()
    assert (line.quantity, line.renews_id) == (1, None)


def test_signing_in_reads_nothing_confidential_of_a_renewed_order(delivered):
    """A key that is missing or changed must not keep the customer from signing in."""
    renewal_line(delivered)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE orders_orderitem SET customer_input = 'unreadable' WHERE id = %s",
            [delivered.pk],
        )
    guest = Cart.objects.create(session_key="guest")
    CartItem.objects.create(cart=guest, plan=delivered.plan, quantity=1)
    merge_carts(user=delivered.order.user, guest_cart_id=guest.pk)
    assert CartItem.objects.get().renews_id == delivered.pk


# The operator's side


@pytest.fixture
def renewal(delivered, operator):
    order, [item] = paid_order(
        delivered.order.user, operator, [OrderLine(delivered.plan, 1, renews_id=delivered.pk)]
    )
    return item


def test_the_queue_has_a_renewal_tab_with_the_renewed_end_date(client, operator, renewal, plan):
    plain, _ = paid_order(
        User.objects.create_user("plain@example.test"), operator, [OrderLine(plan, 1)]
    )
    client.force_login(operator)
    page = client.get(reverse("admin:orders_order_changelist"), {"tab": "renewals"})
    html = page.content.decode()
    assert page.status_code == 200
    assert reverse("admin:orders_order_change", args=[renewal.order_id]) in html
    assert reverse("admin:orders_order_change", args=[plain.pk]) not in html
    assert format_jalali(renewal.renews.expires_at) in html
    assert "tab=renewals" in client.get(reverse("admin:orders_order_changelist")).content.decode()


def test_the_renewal_row_names_the_purchase_it_renews(client, operator, renewal):
    client.force_login(operator)
    html = client.get(reverse("admin:orders_order_changelist"), {"tab": "renewals"}).content
    number = to_persian_digits(renewal.renews.order.order_number)
    assert f"سفارش {number}" in html.decode()


def test_the_renewal_tab_holds_only_renewals_still_to_deliver(client, operator, renewal):
    deliver(renewal, operator, expires_at=timezone.localdate() + timedelta(days=40))
    client.force_login(operator)
    page = client.get(reverse("admin:orders_order_changelist"), {"tab": "renewals"})
    assert reverse("admin:orders_order_change", args=[renewal.order_id]) not in (
        page.content.decode()
    )
    counts = {tab["name"]: tab["count"] for tab in page.context["queue_tabs"]}
    assert counts["renewals"] == 0


def expiry_offered(client, operator, item):
    client.force_login(operator)
    page = client.get(reverse("admin:orders_order_deliver", args=[item.order_id, item.pk]))
    box = page.context["form"]["expires_on"]
    # What the operator reads in the box, not only the date behind it.
    shown = box.field.widget.format_value(box.value())
    assert f'value="{shown}"' in page.content.decode()
    return to_persian_digits(shown)


def test_delivering_a_renewal_continues_from_the_old_end_date(client, operator, renewal):
    end = renewal.renews.expires_at + timedelta(days=30)
    assert expiry_offered(client, operator, renewal) == format_jalali(end, with_month_name=False)


def renewal_note(client, operator, item):
    client.force_login(operator)
    page = client.get(reverse("admin:orders_order_deliver", args=[item.order_id, item.pk]))
    found = re.search(r"<section[^>]* data-renews>.*?</section>", page.content.decode(), re.S)
    return found[0] if found else ""


def test_the_delivery_page_of_a_renewal_names_the_old_order_and_whether_its_login_is_kept(
    client, operator, renewal, delivered
):
    note = renewal_note(client, operator, renewal)
    old = delivered.order
    assert f'href="{reverse("admin:orders_order_change", args=[old.pk])}' in note
    assert to_persian_digits(old.order_number) in note
    assert "اطلاعات تحویل آن سفارش تا تحویل این تمدید حذف نمی‌شود." in note
    assert "اطلاعات ورود را کامل اینجا بنویسید" in note
    # Only a renewal has an older login to lose.
    assert renewal_note(client, operator, delivered) == ""


def test_a_renewal_paid_after_the_old_login_was_deleted_says_so(
    client, operator, renewal, delivered
):
    OrderItem.objects.filter(pk=renewal.pk).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.EXPIRED_UNPAID
    )
    assert services.delete_expired_details(today=gone_day(delivered)) == 1
    OrderItem.objects.filter(pk=renewal.pk).update(
        status=OrderItem.Status.QUEUED, cancel_reason=None
    )
    note = renewal_note(client, operator, renewal)
    assert "اطلاعات تحویل آن سفارش حذف شده است." in note
    assert "اطلاعات ورود را کامل اینجا بنویسید" in note


def test_delivering_a_renewal_of_a_lapsed_item_starts_today(client, operator, renewal):
    OrderItem.objects.filter(pk=renewal.renews_id).update(
        expires_at=timezone.localdate() - timedelta(days=1)
    )
    end = timezone.localdate() + timedelta(days=30)
    assert expiry_offered(client, operator, renewal) == format_jalali(end, with_month_name=False)


def test_a_renewal_ending_today_continues_from_today(client, operator, renewal):
    OrderItem.objects.filter(pk=renewal.renews_id).update(expires_at=timezone.localdate())
    end = timezone.localdate() + timedelta(days=30)
    assert expiry_offered(client, operator, renewal) == format_jalali(end, with_month_name=False)


def test_a_renewal_of_a_cancelled_purchase_starts_today(client, operator, renewal):
    OrderItem.objects.filter(pk=renewal.renews_id).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.WARRANTY_REFUND
    )
    end = timezone.localdate() + timedelta(days=30)
    assert expiry_offered(client, operator, renewal) == format_jalali(end, with_month_name=False)
    page = client.get(reverse("admin:orders_order_change", args=[renewal.order_id]))
    line = page.content.decode().split(" data-renews>", 1)[1].split("</section>", 1)[0]
    assert str(OrderItem.Status.CANCELLED.label) in line


def test_a_renewal_paid_late_continues_from_the_one_bought_in_its_place(
    client, operator, delivered
):
    user, line = delivered.order.user, OrderLine(delivered.plan, 1, renews_id=delivered.pk)
    late = services.place_order(user=user, lines=[line])
    Order.objects.filter(pk=late.pk).update(unpaid_expires_at=timezone.now())
    assert services.expire_unpaid_orders() == 1
    _, [newer] = paid_order(user, operator, [line])
    end = timezone.localdate() + timedelta(days=40)
    deliver(newer, operator, expires_at=end)
    payments.record_manual_payment(
        order_id=late.pk, amount=late.total_amount, bank_ref="late", actor=operator
    )
    offered = expiry_offered(client, operator, late.items.get())
    assert offered == format_jalali(end + timedelta(days=30), with_month_name=False)


def test_an_item_already_renewed_offers_no_second_renewal_of_the_same_days(
    client, operator, renewal
):
    renewed = renewal.renews
    assert f'id="renew-{renewed.pk}"' not in detail(client, renewed).content.decode()
    with pytest.raises(ValidationError):
        services.place_order(
            user=renewed.order.user, lines=[OrderLine(renewed.plan, 1, renews_id=renewed.pk)]
        )


def test_a_cancelled_renewal_gives_the_offer_back(client, operator, renewal):
    OrderItem.objects.filter(pk=renewal.pk).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.OPERATOR
    )
    renewed = renewal.renews
    assert f'id="renew-{renewed.pk}"' in detail(client, renewed).content.decode()


# The warranty of the period that was bought

STOPPED = OrderItemEvent.ClaimReason.STOPPED


@pytest.fixture
def week(plan):
    """A plan sold as 30 days with the 7-day warranty."""
    Product.objects.filter(pk=plan.product_id).update(warranty="days_7")
    Plan.objects.filter(pk=plan.pk).update(duration_days=30)
    plan.refresh_from_db()


def test_a_renewal_delivered_early_has_its_warranty_in_the_month_it_bought(
    client, operator, week, renewal
):
    today = timezone.localdate()
    deliver(renewal, operator, expires_at=renewal.renews.expires_at + timedelta(days=30))
    renewal.refresh_from_db()
    # Ten days of the old subscription are left, so the new period starts on day 11.
    last = today + timedelta(days=11 + 7)
    assert renewal.warranty_ends_on == last
    assert STOPPED in services.available_claim_reasons(renewal)
    for day, offered in ((last, True), (last + timedelta(days=1), False)):
        now = timezone.make_aware(datetime.combine(day, time(12)))
        assert (STOPPED in services.available_claim_reasons(renewal, now=now)) is offered
    page = detail(client, renewal).content.decode()
    assert f"<dt>پایان گارانتی</dt><dd>{format_jalali(last)}</dd>" in page
    choice = page.split(f'name="reason" value="{STOPPED}"', 1)[1].split("</label>", 1)[0]
    assert f"تا پایان {format_jalali(last)}" in choice


def test_the_renewed_purchase_keeps_its_own_warranty(operator, week, delivered, renewal):
    before = delivered.warranty_ends_on
    deliver(renewal, operator, expires_at=delivered.expires_at + timedelta(days=30))
    delivered.refresh_from_db()
    assert delivered.warranty_ends_on == before


@pytest.mark.parametrize("ended", [1, 5])
def test_a_renewal_delivered_late_has_its_warranty_from_its_delivery(
    operator, week, renewal, ended
):
    today = timezone.localdate()
    OrderItem.objects.filter(pk=renewal.renews_id).update(expires_at=today - timedelta(days=ended))
    deliver(renewal, operator, expires_at=today + timedelta(days=30))
    renewal.refresh_from_db()
    assert renewal.warranty_ends_on == today + timedelta(days=7)


def test_the_old_subscriptions_last_day_is_no_day_of_the_renewal(operator, week, renewal):
    """Delivered that day, its first day is the next one, for the warranty and for the refund."""
    today = timezone.localdate()
    OrderItem.objects.filter(pk=renewal.renews_id).update(expires_at=today)
    deliver(renewal, operator, expires_at=today + timedelta(days=30))
    renewal.refresh_from_db()
    assert renewal.warranty_ends_on == today + timedelta(days=8)
    assert order_status.period_first_day(renewal, today) == today + timedelta(days=1)


def test_a_renewal_with_no_length_or_no_end_has_its_warranty_from_its_delivery(
    operator, week, renewal
):
    deliver(renewal, operator, expires_at=None)
    renewal.refresh_from_db()
    assert renewal.warranty_ends_on == timezone.localdate() + timedelta(days=7)
    snapshot = {**renewal.product_snapshot, "duration_days": None}
    renewal.product_snapshot, renewal.warranty_ends_on = snapshot, None
    renewal.first_expires_on = renewal.expires_at = timezone.localdate() + timedelta(days=90)
    assert order_status.warranty_last_day(renewal) == timezone.localdate() + timedelta(days=7)


def test_a_renewal_delivered_before_keeps_the_warranty_it_was_given(operator, week, renewal):
    given = timezone.localdate() + timedelta(days=7)
    deliver(renewal, operator, expires_at=renewal.renews.expires_at + timedelta(days=30))
    OrderItem.objects.filter(pk=renewal.pk).update(warranty_ends_on=given)
    renewal.refresh_from_db()
    assert order_status.warranty_last_day(renewal) == given


NEW_PERIOD = "تا ۷ روز پس از شروع دوره‌ی جدید"


def test_the_buyer_of_a_renewal_reads_when_its_warranty_starts(client, operator, week, delivered):
    renew(client, delivered)
    page = client.get(reverse("checkout")).content.decode()
    assert f"گارانتی: {NEW_PERIOD}" in page and "۷ روز پس از تحویل" not in page
    _, [item] = paid_order(
        delivered.order.user, operator, [OrderLine(delivered.plan, 1, renews_id=delivered.pk)]
    )
    page = detail(client, item).content.decode()
    assert NEW_PERIOD in page and "۷ روز پس از تحویل" not in page
    email = confirmation_context(item.order)
    assert [line["warranty"] for line in email["lines"]] == [NEW_PERIOD]
    # The purchase it renews was sold from its delivery.
    assert NEW_PERIOD not in detail(client, delivered).content.decode()


# How long after its end a subscription can be renewed

OVER = "مهلت تمدید این اشتراک تمام شده است. برای ادامه، اشتراک جدید بخرید."


def ended(item, days):
    """The subscription ended this many days ago."""
    end = timezone.localdate() - timedelta(days=days)
    OrderItem.objects.filter(pk=item.pk).update(expires_at=end, first_expires_on=end)
    item.refresh_from_db()


def renewal_line(item):
    cart, _ = Cart.objects.get_or_create(user=item.order.user)
    return CartItem.objects.create(cart=cart, plan=item.plan, quantity=1, renews=item)


def test_the_login_a_renewal_needs_is_kept_as_long_as_it_can_be_placed():
    assert services.RENEWAL_DAYS <= services.RETENTION_DAYS


def test_a_subscription_can_be_renewed_until_30_days_after_its_end(client, delivered):
    ended(delivered, 29)
    page = detail(client, delivered).content.decode()
    assert f'id="renew-{delivered.pk}"' in page and OVER not in page
    assert f"تا پایان {format_jalali(timezone.localdate())} می‌توانید تمدید کنید." in page
    assert renew(client, delivered).status_code == 302
    buyer = delivered.order.user
    quote = payments.quote_checkout(user=buyer)
    order = payments.checkout(
        user=buyer, quote=quote.token, checkout_id=uuid.uuid4(), customer_inputs={}
    )
    assert order.items.get().renews_id == delivered.pk


def test_from_the_30th_day_it_is_bought_new_instead(client, delivered):
    ended(delivered, 30)
    page = detail(client, delivered).content.decode()
    # A reminder's link still leads here, where the page says why it cannot be renewed.
    [place] = re.findall(rf'<(\w+) class="order-renew" id="renew-{delivered.pk}"', page)
    assert place == "div" and OVER in page
    assert f'href="{delivered.plan.product.get_absolute_url()}">خرید اشتراک جدید' in page
    refused = renew(client, delivered)
    assert refused.status_code == 400 and OVER in refused.content.decode()
    assert not CartItem.objects.exists()
    line = OrderLine(delivered.plan, 1, renews_id=delivered.pk)
    with pytest.raises(ValidationError, match="مهلت تمدید"):
        services.place_order(user=delivered.order.user, lines=[line])
    with pytest.raises(ValidationError, match="مهلت تمدید"):
        services.quote_order(user=delivered.order.user, lines=[line])


def test_the_last_day_to_renew_is_named_only_after_the_end(client, delivered):
    assert "می‌توانید تمدید کنید" not in detail(client, delivered).content.decode()
    ended(delivered, 0)
    assert "می‌توانید تمدید کنید" not in detail(client, delivered).content.decode()
    ended(delivered, 1)
    assert "می‌توانید تمدید کنید" in detail(client, delivered).content.decode()


@pytest.mark.parametrize("change", ["renewed", "not-renewable", "withdrawn"])
def test_nothing_is_said_where_a_new_purchase_is_not_the_answer(client, delivered, renewal, change):
    if change != "renewed":
        OrderItem.objects.filter(pk=renewal.pk).update(
            status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.OPERATOR
        )
        field = {"renewable": False} if change == "not-renewable" else {"status": "unavailable"}
        Product.objects.filter(pk=delivered.plan.product_id).update(**field)
    ended(delivered, 30)
    page = detail(client, delivered).content.decode()
    assert OVER not in page and 'id="order-renew"' not in page


def test_a_subscription_with_no_end_can_be_renewed_while_its_login_is_kept(client, delivered):
    OrderItem.objects.filter(pk=delivered.pk).update(expires_at=None, first_expires_on=None)
    delivered.refresh_from_db()
    assert f'id="renew-{delivered.pk}"' in detail(client, delivered).content.decode()
    assert services.delete_expired_details(today=timezone.localdate() + timedelta(days=99)) == 1
    assert reverse("cart-renew", args=[delivered.pk]) not in (
        detail(client, delivered).content.decode()
    )
    with pytest.raises(ValidationError, match="مهلت تمدید"):
        services.place_order(
            user=delivered.order.user,
            lines=[OrderLine(delivered.plan, 1, renews_id=delivered.pk)],
        )


def test_a_renewal_that_closed_in_the_cart_is_named_there_and_at_checkout(client, delivered):
    renewal_line(delivered)
    Plan.objects.filter(pk=delivered.plan_id).update(max_quantity=1)
    ended(delivered, 30)
    client.force_login(delivered.order.user)
    cart = client.get(reverse("cart"))
    html = cart.content.decode()
    assert OVER in html and "این مورد را از سبد خرید حذف کنید." in html
    assert not cart.context["cart"].ready and cart.context["cart"].total == 0
    page = client.get(reverse("checkout"))
    assert OVER in page.content.decode() and page.context["purchase"] is None
    assert CartItem.objects.count() == 1
    # Buying the plan again takes the closed renewal's place: the product page offers it.
    product = client.get(delivered.plan.product.get_absolute_url()).content.decode()
    button = '<button type="submit" class="btn btn--primary buybox__cta" aria-describedby="important-note">'
    assert f"{button}افزودن" in product
    assert client.post(reverse("cart-add"), {"plan": delivered.plan_id}).status_code == 302
    line = CartItem.objects.get()
    assert (line.quantity, line.renews_id) == (1, None)
    assert client.get(reverse("checkout")).context["purchase"] is not None


# The login a standing renewal continues


def gone_day(item):
    return item.expires_at + timedelta(days=services.RETENTION_DAYS)


@pytest.mark.parametrize(
    "status",
    [OrderItem.Status.PENDING_PAYMENT, OrderItem.Status.QUEUED, OrderItem.Status.AWAITING_INPUT],
)
def test_the_old_login_is_not_deleted_under_a_renewal_still_to_deliver(delivered, renewal, status):
    OrderItem.objects.filter(pk=renewal.pk).update(status=status)
    late = gone_day(delivered) + timedelta(days=20)
    assert services.delete_expired_details(today=late) == 0
    assert delivered.deliveries.exists()


def test_the_old_login_goes_once_the_renewal_is_delivered(delivered, renewal, operator):
    deliver(renewal, operator, expires_at=delivered.expires_at + timedelta(days=30))
    assert services.delete_expired_details(today=gone_day(delivered)) == 1
    assert not delivered.deliveries.exists() and renewal.deliveries.exists()


def test_the_old_login_goes_when_the_renewal_is_cancelled(delivered, renewal):
    OrderItem.objects.filter(pk=renewal.pk).update(
        status=OrderItem.Status.CANCELLED, cancel_reason=OrderItem.CancelReason.SUPPLY_FAILURE
    )
    assert services.delete_expired_details(today=gone_day(delivered)) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first", ["renewal", "deletion"])
def test_a_renewal_and_the_deletion_of_its_login_take_turns(delivered, monkeypatch, first):
    """With no end date, the login's last day and the last day to renew are one moment."""
    OrderItem.objects.filter(pk=delivered.pk).update(expires_at=None, first_expires_on=None)
    buyer, late = delivered.order.user, timezone.localdate() + timedelta(days=99)
    entered, release, pids = Event(), Event(), Queue()

    def hold(owner, name):
        original = getattr(owner, name)

        def held(*args, **kwargs):
            result = original(*args, **kwargs)
            entered.set()
            assert release.wait(10)
            return result

        monkeypatch.setattr(owner, name, held)

    def place():
        line = OrderLine(delivered.plan, 1, renews_id=delivered.pk)
        return services.place_order(user=buyer, lines=[line])

    def forget():
        return services.delete_expired_details(today=late)

    if first == "renewal":
        hold(services, "_check_renewals")
    else:
        hold(services.DeliveryField.objects.none().__class__, "delete")
    with ThreadPoolExecutor(max_workers=2) as pool:
        leading, following = (place, forget) if first == "renewal" else (forget, place)
        leader = pool.submit(in_connection, pids, leading)
        holder = pids.get(timeout=10)
        assert entered.wait(10)
        follower = pool.submit(in_connection, pids, following)
        waiter = pids.get(timeout=10)
        try:
            wait_for_lock(waiter, holder)
        finally:
            release.set()
        results = leader.result(timeout=10), follower.result(timeout=10)
    if first == "renewal":
        assert results[0].items.get().renews_id == delivered.pk and results[1] == 0
        assert delivered.deliveries.exists()
    else:
        assert results == (1, None)
        assert not delivered.deliveries.exists() and not delivered.renewals.exists()
