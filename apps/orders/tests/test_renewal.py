import re
import uuid
from datetime import timedelta

import pytest
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.cart.services import merge_carts
from apps.catalog.models import Plan, Product
from apps.core.formatting import format_jalali, to_persian_digits
from apps.orders import services
from apps.orders.models import Order, OrderItem
from apps.orders.services import OrderLine
from apps.orders.tests.test_delivery import deliver
from apps.orders.tests.test_input_clock import operator as operator
from apps.orders.tests.test_paid_cancellation import paid_order
from apps.orders.tests.test_replacement import claim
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
    found = re.search(r"<p[^>]* data-renews>.*?</p>", page.content.decode(), re.S)
    return found[0] if found else ""


def test_the_delivery_page_of_a_renewal_names_the_old_order_and_when_its_login_goes(
    client, operator, renewal, delivered
):
    note = renewal_note(client, operator, renewal)
    old = delivered.order
    assert f'href="{reverse("admin:orders_order_change", args=[old.pk])}' in note
    assert to_persian_digits(old.order_number) in note
    gone = delivered.expires_at + timedelta(days=30)
    assert format_jalali(gone) in note and "اطلاعات ورود را کامل اینجا بنویسید" in note
    assert services.delete_expired_details(today=gone) == 1
    # Only a renewal has an older login to lose.
    assert renewal_note(client, operator, delivered) == ""


def test_an_open_claim_on_the_renewed_order_leaves_no_day_to_name(
    client, operator, renewal, delivered
):
    claim(delivered, operator)
    note = renewal_note(client, operator, renewal)
    assert "تاریخ حذف" not in note and "اطلاعات ورود را کامل اینجا بنویسید" in note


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
    line = page.content.decode().split("<div data-renews>", 1)[1].split("</div>", 1)[0]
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
