"""An account places at most ORDERS_PER_DAY orders in any 24 hours, cancelled ones too."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from queue import Queue
from threading import Event

import pytest
import time_machine
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.cart.models import Cart, CartItem
from apps.core import support
from apps.orders import services as orders
from apps.orders.clock import TEHRAN
from apps.orders.models import Order
from apps.orders.tests.test_lifecycle_concurrency import in_connection, wait_for_lock
from apps.payments import services

pytestmark = pytest.mark.django_db(transaction=True)

LIMIT = orders.ORDERS_PER_DAY
FIRST = datetime(2026, 11, 9, 12, 0, 30, tzinfo=TEHRAN)
AGAIN = "۱۹ آبان ۱۴۰۵، ساعت ۱۲:۰۱"  # a day after the first order, to the next whole minute


def place(buyer, plan):
    return orders.place_order(user=buyer, lines=[orders.OrderLine(plan, 1)])


def place_and_cancel(buyer, plan, count):
    """One order an hour from FIRST on, each cancelled before the next."""
    for hour in range(count):
        with time_machine.travel(FIRST + timedelta(hours=hour), tick=False):
            orders.cancel_unpaid_order(order_id=place(buyer, plan).pk, actor=buyer)


@pytest.fixture
def cart(buyer, plan):
    cart = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=cart, plan=plan)
    return cart


def test_the_next_order_waits_until_a_day_after_the_first_of_ten(buyer, plan):
    place_and_cancel(buyer, plan, LIMIT)
    day = FIRST + timedelta(hours=24)
    with time_machine.travel(day - timedelta(seconds=1), tick=False):
        with pytest.raises(ValidationError, match=f"از {AGAIN} دوباره") as refused:
            place(buyer, plan)
        assert refused.value.code == "order_limit"
        # Another buyer is not counted with this one.
        place(User.objects.create_user("other@example.test"), plan)
    with time_machine.travel(day, tick=False):
        orders.cancel_unpaid_order(order_id=place(buyer, plan).pk, actor=buyer)
        # The day slides: the second of the ten still counts.
        with pytest.raises(ValidationError, match="ساعت ۱۳:۰۱ دوباره"):
            place(buyer, plan)


def test_the_same_checkout_sent_again_is_not_another_order(buyer, plan, cart):
    place_and_cancel(buyer, plan, LIMIT - 1)
    with time_machine.travel(FIRST + timedelta(hours=LIMIT), tick=False):
        form = {
            "user": buyer,
            "quote": services.quote_checkout(user=buyer).token,
            "checkout_id": uuid.uuid4(),
            "customer_inputs": {},
        }
        order = services.checkout(**form)
        assert services.checkout(**form).pk == order.pk
    assert Order.objects.count() == LIMIT


def test_an_unpaid_order_is_named_before_the_limit(buyer, plan, cart):
    place_and_cancel(buyer, plan, LIMIT - 1)
    with time_machine.travel(FIRST + timedelta(hours=LIMIT), tick=False):
        place(buyer, plan)
        for ask in (lambda: place(buyer, plan), lambda: services.quote_checkout(user=buyer)):
            with pytest.raises(orders.UnpaidOrderExists):
                ask()


def test_checkout_says_when_to_come_back_before_the_form_and_keeps_the_cart(
    client, buyer, plan, cart
):
    place_and_cancel(buyer, plan, LIMIT)
    with time_machine.travel(FIRST + timedelta(hours=12), tick=False):
        client.force_login(buyer)
        page = client.get(reverse("checkout"))
    body = page.content.decode()
    main = body.split('<div class="wrap cart-page checkout-page">', 1)[1].split("</main>", 1)[0]
    assert page.status_code == 200
    assert "تا ۱۰ سفارش" in main and f"از {AGAIN} دوباره" in main
    assert "سبد خریدتان تا آن زمان حفظ می‌شود" in main
    assert f'href="{support.details()["telegram_url"]}"' in main
    assert f'href="{reverse("cart")}"' in main
    assert 'id="checkout-form"' not in main
    assert cart.items.count() == 1


@pytest.mark.parametrize("changed", [False, True])
def test_a_form_opened_before_the_last_order_is_refused_and_keeps_the_cart(
    client, buyer, plan, cart, changed
):
    place_and_cancel(buyer, plan, LIMIT - 1)
    with time_machine.travel(FIRST + timedelta(hours=LIMIT), tick=False):
        client.force_login(buyer)
        form = client.get(reverse("checkout")).context["form"].initial
        orders.cancel_unpaid_order(order_id=place(buyer, plan).pk, actor=buyer)
        if changed:
            cart.items.update(quantity=2)
        answer = client.post(
            reverse("checkout"),
            {
                "action": "checkout",
                "quote": form["quote"],
                "checkout_id": form["checkout_id"],
            },
        )
    assert answer.status_code == 409 and f"از {AGAIN} دوباره" in answer.content.decode()
    # One word about it, not "see the new price and order again" or a refused email beside it.
    assert answer.context["error"] == ""
    assert 'role="alert"' in answer.content.decode()
    assert Order.objects.count() == LIMIT and cart.items.count() == 1


def test_an_empty_cart_says_it_is_empty(client, buyer, plan):
    place_and_cancel(buyer, plan, LIMIT)
    with time_machine.travel(FIRST + timedelta(hours=12), tick=False):
        client.force_login(buyer)
        body = client.get(reverse("checkout")).content.decode()
    assert "سبد خرید شما خالی است" in body and "تا ۱۰ سفارش" not in body


def test_two_orders_at_once_cannot_both_be_the_tenth(buyer, plan):
    for _ in range(LIMIT - 1):
        orders.cancel_unpaid_order(order_id=place(buyer, plan).pk, actor=buyer)
    entered, release, pids = Event(), Event(), Queue()

    def tenth():
        # Cancelled before the other is let in, so only the limit is left to refuse it.
        with transaction.atomic():
            orders.cancel_unpaid_order(order_id=place(buyer, plan).pk, actor=buyer)
            entered.set()
            assert release.wait(10)

    def another():
        with pytest.raises(ValidationError) as refused:
            place(buyer, plan)
        return refused.value.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(in_connection, pids, tenth)
        holder = pids.get(timeout=10)
        assert entered.wait(10)
        follower = pool.submit(in_connection, pids, another)
        waiter = pids.get(timeout=10)
        try:
            wait_for_lock(waiter, holder)
        finally:
            release.set()
        leader.result(timeout=10)
        assert follower.result(timeout=10) == "order_limit"
    assert Order.objects.filter(created_at__gt=timezone.now() - timedelta(days=1)).count() == LIMIT
