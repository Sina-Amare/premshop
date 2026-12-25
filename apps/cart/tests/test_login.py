import re
from datetime import timedelta
from unittest.mock import patch

import pytest
import time_machine
from django.conf import settings
from django.test import Client
from django.utils import timezone

from apps.cart.models import Cart, CartItem
from apps.cart.services import GUEST_CART_ID
from apps.catalog.models import Plan
from apps.core import sms
from apps.core.middleware import PANEL_COOKIE
from apps.orders.models import Order

pytestmark = pytest.mark.django_db


def mailed_code() -> str:
    found = re.search(r"\b\d{6}\b", sms.outbox[-1][1])
    assert found, "no code in the sign-in message"
    return found.group()


def sign_in_by_code(client, phone: str, *, follow: bool = False, **extra):
    client.post("/login/code/", {"phone": phone, **extra})
    return client.post("/login/code/verify/", {"code": mailed_code()}, follow=follow)


def test_real_login_rotates_the_session_and_keeps_the_cart(client, buyer, plan):
    client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    guest = Cart.objects.get()
    guest_key, guest_id = client.session.session_key, guest.pk
    response = sign_in_by_code(client, buyer.phone, next="/cart/")
    assert response.status_code == 302
    assert response.url == "/cart/"
    assert client.session.session_key != guest_key
    assert GUEST_CART_ID not in client.session
    guest.refresh_from_db()
    assert guest.user_id == buyer.pk and guest.session_key is None
    assert guest.pk == guest_id and guest.items.get().quantity == 2


def test_code_login_combines_existing_cart_and_shows_reduction(client, buyer, plan):
    account = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=account, plan=plan, quantity=2)
    client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    response = sign_in_by_code(client, buyer.phone, follow=True, next="/cart/")
    assert (
        "تعداد بعضی محصولات سبد خریدتان را تا سقف خرید هر سفارش کم کردیم."
        in response.content.decode()
    )
    assert account.items.get().quantity == 3
    assert Cart.objects.count() == 1


@pytest.mark.parametrize("target", ["home", "product"])
def test_the_reduction_notice_shows_on_the_storefront_page_a_guest_signed_in_from(
    client, buyer, plan, target
):
    account = Cart.objects.create(user=buyer)
    CartItem.objects.create(cart=account, plan=plan, quantity=2)
    client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    here = "/" if target == "home" else plan.product.get_absolute_url()
    response = sign_in_by_code(client, buyer.phone, follow=True, next=here)
    assert response.redirect_chain[-1][0] == here
    assert response.content.decode().count("تعداد بعضی محصولات سبد خریدتان") == 1


def test_browser_restart_restores_guest_cart_but_other_browser_cannot_read_it(client, plan):
    response = client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    assert response.cookies[settings.SESSION_COOKIE_NAME]["max-age"] == 30 * 86400
    restarted = Client()
    restarted.cookies[settings.SESSION_COOKIE_NAME] = client.cookies[
        settings.SESSION_COOKIE_NAME
    ].value
    assert restarted.get("/cart/").context["cart"].lines[0].quantity == 2
    assert not Client().get("/cart/").context["cart"].lines


MONTH = timedelta(days=30)


@pytest.mark.parametrize("guest_cart", [False, True], ids=["no_cart", "guest_cart"])
def test_a_customers_sign_in_ends_thirty_days_after_it_however_often_they_come(
    client, buyer, plan, guest_cart
):
    """A guest cart gives its session thirty days from every change; signing in ends that."""
    with time_machine.travel(timezone.now(), tick=False) as clock:
        if guest_cart:
            client.post("/cart/add/", {"plan": plan.pk})
        response = sign_in_by_code(client, buyer.phone)
        assert response.cookies[settings.SESSION_COOKIE_NAME]["max-age"] == MONTH.total_seconds()
        client.post("/cart/add/", {"plan": plan.pk})
        for day in range(1, 30):
            clock.shift(timedelta(days=1))
            # Each writes the session: the checkout keeps its code there, and a new code its mark.
            code = client.post("/checkout/", {"action": "review", "discount_code": f"DAY{day}"})
            left = MONTH - timedelta(days=day)
            assert code.cookies[settings.SESSION_COOKIE_NAME]["max-age"] == left.total_seconds()
        clock.shift(timedelta(days=1, seconds=-1))
        assert client.get("/account/").status_code == 200
        clock.shift(timedelta(seconds=1))
        assert client.get("/account/")["Location"] == "/login/?next=/account/"


def test_a_sign_in_that_ends_midway_leads_back_to_the_page_with_the_cart(client, buyer, plan):
    second = Plan.objects.create(
        product=plan.product,
        title="سه ماهه",
        cost_price=1,
        sale_price=500000,
        max_quantity=3,
        input_type=Plan.InputType.NONE,
        telegram_required=False,
    )
    with time_machine.travel(timezone.now(), tick=False) as clock:
        sign_in_by_code(client, buyer.phone)
        client.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
        page = client.get("/checkout/")
        order = {
            "action": "checkout",
            "quote": page.context["form"]["quote"].value(),
            "checkout_id": page.context["form"]["checkout_id"].value(),
            "email": "buyer@gmail.com",
        }
        clock.shift(MONTH)
        # Not filed: the page asks for the sign-in, and says so.
        response = client.post(
            "/checkout/", order, headers={"referer": "http://testserver/checkout/"}
        )
        assert response["Location"] == "/login/?next=/checkout/"
        assert (
            "درخواستتان ثبت نشد." in client.get(response["Location"], follow=True).content.decode()
        )
        assert not Order.objects.exists()
        # What they add before signing in again joins what they had.
        client.post("/cart/add/", {"plan": second.pk})
        response = sign_in_by_code(client, buyer.phone, follow=True, next="/checkout/")
    assert response.redirect_chain[-1][0] == "/checkout/"
    assert [(line.plan_id, line.quantity) for line in response.context["cart"].lines] == [
        (plan.pk, 2),
        (second.pk, 1),
    ]
    assert response.context["quote"] is not None


def test_logout_does_not_expose_account_cart_to_the_next_visitor(client, buyer, plan):
    client.force_login(buyer)
    client.post("/cart/add/", {"plan": plan.pk})
    client.post("/logout/")
    assert not client.get("/cart/").context["cart"].lines
    assert CartItem.objects.get().quantity == 1


def test_failed_merge_leaves_the_original_guest_session_usable(client, buyer, plan):
    client.post("/cart/add/", {"plan": plan.pk})
    original_key = client.session.session_key
    client.post("/login/code/", {"phone": buyer.phone})
    with patch("apps.cart.signals.merge_carts", side_effect=RuntimeError("merge failed")):
        with pytest.raises(RuntimeError):
            client.post("/login/code/verify/", {"code": mailed_code()})
    assert client.session.session_key == original_key
    assert client.session[GUEST_CART_ID] == Cart.objects.get().pk
    assert client.get("/cart/").context["cart"].lines[0].quantity == 1


def test_the_panel_sign_in_leaves_the_shops_guest_cart_alone(client, buyer, plan):
    """The panel's sign-in opens a session of its own, so the shop's guest cart is
    neither merged into an operator's account nor lost."""
    client.post("/cart/add/", {"plan": plan.pk})
    original_key = client.session.session_key
    from apps.accounts import totp

    buyer.is_staff = True
    buyer.save(update_fields=["is_staff"])
    secret, _ = totp.provision_for_user(buyer)

    client.post(
        "/admin/login/",
        {
            "username": buyer.phone,
            "password": "CartPassword!2026",
            "otp_code": totp.code_at(secret),
        },
    )

    assert PANEL_COOKIE in client.cookies
    assert client.session.session_key == original_key
    assert client.session[GUEST_CART_ID] == Cart.objects.get().pk
    assert client.get("/cart/").context["cart"].lines[0].quantity == 1
