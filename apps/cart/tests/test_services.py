import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.backends.db import SessionStore
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.models import QuerySet
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.cart.models import Cart, CartItem
from apps.cart.services import (
    GUEST_CART_ID,
    add_to_cart,
    cart_count,
    cart_summary,
    get_cart,
    merge_carts,
    purge_guest_carts,
    remove_from_cart,
    set_quantity,
)
from apps.cart.tests.test_login import mailed_code, sign_in_by_code
from apps.catalog.models import Plan

pytestmark = pytest.mark.django_db


def request_for(user=None, session=None):
    request = RequestFactory().get("/cart/")
    request.user = user or AnonymousUser()
    request.session = session if session is not None else SessionStore()
    return request


def test_reading_empty_cart_does_not_create_anything():
    request = request_for()
    assert get_cart(request) is None
    assert cart_count(request) == 0
    assert cart_summary(None).total == 0
    assert not Cart.objects.exists()
    assert request.session.session_key is None


def test_cart_contains_only_identity_plan_quantity_and_timestamps(plan):
    request = request_for()
    add_to_cart(request, plan_id=plan.pk, quantity=2)
    assert {f.name for f in Cart._meta.fields} == {
        "id",
        "user",
        "session_key",
        "created_at",
        "updated_at",
    }
    assert {f.name for f in CartItem._meta.fields} == {
        "id",
        "cart",
        "plan",
        "quantity",
        "renews",
        "added_at",
    }
    cart = get_cart(request)
    assert cart.session_key == request.session.session_key
    assert request.session[GUEST_CART_ID] == cart.pk
    assert request.session.get_expiry_age() == 30 * 86400


@pytest.mark.parametrize("quantity", [0, -1, 4, True, 1.5, "2", None])
def test_invalid_add_does_not_create_cart_or_session(plan, quantity):
    request = request_for()
    with pytest.raises(ValidationError):
        add_to_cart(request, plan_id=plan.pk, quantity=quantity)
    assert not Cart.objects.exists()
    assert request.session.session_key is None


def test_increment_limits_updates_removal_and_fresh_prices(plan):
    request = request_for()
    add_to_cart(request, plan_id=plan.pk)
    add_to_cart(request, plan_id=plan.pk)
    cart = get_cart(request)
    assert cart.items.get().quantity == 2
    with pytest.raises(ValidationError):
        add_to_cart(request, plan_id=plan.pk, quantity=2)
    assert cart.items.get().quantity == 2
    with pytest.raises(ValidationError):
        set_quantity(request, plan_id=plan.pk, quantity=4)
    assert cart.items.get().quantity == 2
    plan.sale_price = Decimal("250000")
    plan.promo_price = Decimal("180000")
    plan.save()
    summary = cart_summary(cart)
    assert summary.lines[0].unit_price == Decimal("180000")
    assert summary.total == Decimal("360000")
    set_quantity(request, plan_id=plan.pk, quantity=1)
    assert cart_count(request) == 1
    set_quantity(request, plan_id=plan.pk, quantity=0)
    assert not cart.items.exists()
    remove_from_cart(request, plan_id=plan.pk)


def test_input_plan_has_one_unit_and_changed_ceiling_is_flagged(plan):
    request = request_for()
    add_to_cart(request, plan_id=plan.pk, quantity=3)
    plan.max_quantity = 1
    plan.requires_customer_input = True
    plan.save()
    assert cart_summary(get_cart(request)).lines[0].quantity_invalid
    with pytest.raises(ValidationError):
        set_quantity(request, plan_id=plan.pk, quantity=2)
    set_quantity(request, plan_id=plan.pk, quantity=1)
    with pytest.raises(ValidationError):
        add_to_cart(request, plan_id=plan.pk)


@pytest.mark.parametrize("unavailable", ["plan", "draft", "missing"])
def test_unavailable_plan_cannot_be_added_or_updated(plan, unavailable):
    request = request_for()
    add_to_cart(request, plan_id=plan.pk)
    if unavailable == "plan":
        type(plan).objects.filter(pk=plan.pk).update(is_available=False)
    elif unavailable == "draft":
        type(plan.product).objects.filter(pk=plan.product_id).update(status="draft")
    else:
        plan.pk += 1000
    with pytest.raises(ValidationError):
        add_to_cart(request, plan_id=plan.pk)
    with pytest.raises(ValidationError):
        set_quantity(request, plan_id=plan.pk, quantity=2)
    assert get_cart(request).items.get().quantity == 1


def test_an_unreviewed_plan_is_refused_before_it_reaches_checkout(plan):
    type(plan).objects.filter(pk=plan.pk).update(input_type="unreviewed")
    request = request_for()
    with pytest.raises(ValidationError, match="از پشتیبانی تلگرام") as refused:
        add_to_cart(request, plan_id=plan.pk)
    assert "فعلاً فقط از پشتیبانی تلگرام می‌توانید بخرید" in refused.value.messages[0]
    named = f"«{plan.title}، \u2068{plan.product}\u2069»"
    assert named in refused.value.messages[0], "the shop names a plan its own way round"
    assert get_cart(request) is None or not get_cart(request).items.exists()


def test_guest_reference_is_not_used_as_authorization(plan, buyer):
    original = request_for()
    add_to_cart(original, plan_id=plan.pk)
    stranger = request_for()
    stranger.session[GUEST_CART_ID] = get_cart(original).pk
    assert get_cart(stranger) is None
    remove_from_cart(stranger, plan_id=plan.pk)
    assert get_cart(original).items.get().quantity == 1
    account = request_for(buyer)
    remove_from_cart(account, plan_id=plan.pk)
    assert get_cart(original).items.exists()


def test_a_merge_takes_its_products_before_their_plans(plan, buyer):
    """As the panel's form does. The other way round, each could wait for the other for good."""
    item = add_to_cart(request_for(), plan_id=plan.pk)
    with CaptureQueriesContext(connection) as seen:
        merge_carts(user=buyer, guest_cart_id=item.cart_id)
    locks = [q["sql"] for q in seen if "FOR UPDATE" in q["sql"]]
    tables = [re.search(r'FROM "(\w+)"', sql)[1] for sql in locks]
    assert tables.index("catalog_product") < tables.index("catalog_plan")


def test_claim_preserves_rows_and_merge_is_atomic_idempotent_and_capped(plan, buyer):
    request = request_for()
    item = add_to_cart(request, plan_id=plan.pk, quantity=2)
    guest_id, added_at = item.cart_id, item.added_at
    merge_carts(user=buyer, guest_cart_id=guest_id)
    item.refresh_from_db()
    assert item.cart_id == guest_id and item.added_at == added_at
    assert Cart.objects.get(pk=guest_id).user_id == buyer.pk
    assert Cart.objects.get(pk=guest_id).session_key is None
    another = request_for()
    second = add_to_cart(another, plan_id=plan.pk, quantity=2)
    with patch.object(Cart, "delete", side_effect=RuntimeError), pytest.raises(RuntimeError):
        merge_carts(user=buyer, guest_cart_id=second.cart_id)
    assert CartItem.objects.get(pk=item.pk).quantity == 2
    assert Cart.objects.filter(pk=second.cart_id).exists()
    assert merge_carts(user=buyer, guest_cart_id=second.cart_id) is True
    merge_carts(user=buyer, guest_cart_id=second.cart_id)
    assert CartItem.objects.get(pk=item.pk).quantity == 3
    assert Cart.objects.count() == 1


def test_claim_applies_current_ceiling(plan, buyer):
    request = request_for()
    item = add_to_cart(request, plan_id=plan.pk, quantity=3)
    type(plan).objects.filter(pk=plan.pk).update(max_quantity=1)
    assert merge_carts(user=buyer, guest_cart_id=item.cart_id) is True
    item.refresh_from_db()
    assert item.quantity == 1


@pytest.mark.parametrize("values", [{}, {"user_id": 999, "session_key": "both"}])
def test_database_rejects_ambiguous_owner(values, buyer):
    if "user_id" in values:
        values["user_id"] = buyer.pk
    with pytest.raises(IntegrityError), transaction.atomic():
        Cart.objects.create(**values)


def test_database_rejects_duplicate_owners_lines_and_invalid_quantities(plan, buyer):
    cart = Cart.objects.create(user=buyer)
    item = CartItem.objects.create(cart=cart, plan=plan)
    for operation in (
        lambda: Cart.objects.create(user=buyer),
        lambda: CartItem.objects.create(cart=cart, plan=plan),
        lambda: CartItem.objects.filter(pk=item.pk).update(quantity=0),
        lambda: CartItem.objects.filter(pk=item.pk).update(quantity=11),
    ):
        with pytest.raises(IntegrityError), transaction.atomic():
            operation()
    Cart.objects.create(session_key="unique")
    with pytest.raises(IntegrityError), transaction.atomic():
        Cart.objects.create(session_key="unique")


def test_purge_only_old_guests_and_can_repeat(plan, buyer):
    from django.core.management import call_command

    old = Cart.objects.create(session_key="old")
    CartItem.objects.create(cart=old, plan=plan)
    account = Cart.objects.create(user=buyer)
    fresh = Cart.objects.create(session_key="fresh")
    Cart.objects.filter(pk__in=[old.pk, account.pk]).update(
        updated_at=timezone.now() - timedelta(days=31)
    )
    call_command("purge_guest_carts")
    call_command("purge_guest_carts")
    assert set(Cart.objects.values_list("pk", flat=True)) == {account.pk, fresh.pk}


def test_a_stopped_purge_keeps_what_it_did(plan, monkeypatch):
    """All of them in one transaction, one by one, never ended once there were very many."""
    for n in range(7):
        CartItem.objects.create(cart=Cart.objects.create(session_key=f"old-{n}"), plan=plan)
    Cart.objects.update(updated_at=timezone.now() - timedelta(days=31))
    delete, calls = QuerySet.delete, []

    def stop_at_the_second(rows):
        calls.append(rows)
        if len(calls) == 2:
            raise RuntimeError("stopped")
        return delete(rows)

    with monkeypatch.context() as patch:
        patch.setattr(QuerySet, "delete", stop_at_the_second)
        with pytest.raises(RuntimeError, match="stopped"):
            purge_guest_carts(batch=3)
    assert Cart.objects.count() == 4

    assert purge_guest_carts(batch=2) == 4
    assert not CartItem.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_adds_and_merges_do_not_lose_units(plan, buyer):
    def add(_):
        close_old_connections()
        try:
            add_to_cart(request_for(buyer), plan_id=plan.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(add, range(2)))
    assert CartItem.objects.get().quantity == 2
    guest = request_for()
    item = add_to_cart(guest, plan_id=plan.pk)

    def merge(_):
        close_old_connections()
        try:
            merge_carts(user=buyer, guest_cart_id=item.cart_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(merge, range(2)))
    assert CartItem.objects.get().quantity == 3
    assert Cart.objects.count() == 1


def test_account_cart_is_shared_by_two_sessions(plan, buyer):
    first, second = Client(), Client()
    first.force_login(buyer)
    second.force_login(buyer)
    first.post("/cart/add/", {"plan": plan.pk, "quantity": 2})
    assert second.get("/cart/").context["cart"].lines[0].quantity == 2


def test_already_started_guest_edit_cannot_recreate_a_cart_after_login(client, plan, buyer):
    client.post("/cart/add/", {"plan": plan.pk})
    stale = request_for(session=SessionStore(session_key=client.session.session_key))
    assert stale.session[GUEST_CART_ID] == Cart.objects.get().pk
    sign_in_by_code(client, buyer.phone)
    with pytest.raises(ValidationError):
        add_to_cart(stale, plan_id=plan.pk)
    assert Cart.objects.count() == 1
    assert CartItem.objects.get(cart__user=buyer).quantity == 1


def test_first_add_is_merged_even_if_login_already_cached_the_session(client, plan, buyer):
    from apps.accounts import services

    client.post("/login/code/", {"phone": buyer.phone})
    key = client.session.session_key
    guest = request_for(session=SessionStore(session_key=key))
    real_login = services.complete_code_login

    def login_after_concurrent_add(request, email, code):
        assert request.session.get(GUEST_CART_ID) is None
        add_to_cart(guest, plan_id=plan.pk)
        return real_login(request, email, code)

    with patch.object(services, "complete_code_login", login_after_concurrent_add):
        response = client.post("/login/code/verify/", {"code": mailed_code()})
    assert response.status_code == 302
    assert Cart.objects.count() == 1
    assert CartItem.objects.get(cart__user=buyer).quantity == 1


@pytest.mark.django_db(transaction=True)
def test_login_waits_for_guest_write_then_merges_the_fresh_session(plan, buyer):
    import time
    from queue import Queue
    from threading import Event

    from django.db import connection

    from apps.accounts import otp
    from apps.accounts.services import code_subject, complete_code_login

    session = SessionStore()
    session.save()
    key = session.session_key
    login_request = request_for(session=SessionStore(session_key=key))
    code = otp.issue(code_subject(login_request, buyer.phone)).code
    assert login_request.session.get(GUEST_CART_ID) is None
    written, release = Event(), Event()
    pids = Queue()

    def compete(login):
        close_old_connections()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pids.put(cursor.fetchone()[0])
                cursor.execute("SET statement_timeout = '12s'")
            if login:
                user = complete_code_login(login_request, buyer.phone, code)
                login_request.session.save()
                return user.pk
            with transaction.atomic():
                add_to_cart(request_for(session=SessionStore(session_key=key)), plan_id=plan.pk)
                written.set()
                assert release.wait(10)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        guest = pool.submit(compete, False)
        guest_pid = pids.get(timeout=10)
        assert written.wait(10)
        login = pool.submit(compete, True)
        login_pid = pids.get(timeout=10)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_blocking_pids(%s)", [login_pid])
                    if guest_pid in cursor.fetchone()[0]:
                        break
                time.sleep(0.01)
            else:
                pytest.fail("Login did not wait for the guest session write.")
        finally:
            release.set()
        guest.result(timeout=10)
        assert login.result(timeout=10) == buyer.pk
    assert Cart.objects.count() == 1
    assert CartItem.objects.get(cart__user=buyer).quantity == 1


def test_changing_a_line_that_is_gone_says_so_instead_of_reporting_success(plan):
    """A stale tab pressed «+» on a line another tab had removed and was told
    the quantity had been updated."""
    request = request_for()
    with pytest.raises(ValidationError, match="از سبد خرید حذف شده است"):
        set_quantity(request, plan_id=plan.pk, quantity=2)
    add_to_cart(request, plan_id=plan.pk)
    remove_from_cart(request, plan_id=plan.pk)
    with pytest.raises(ValidationError, match="از سبد خرید حذف شده است"):
        set_quantity(request, plan_id=plan.pk, quantity=2)


@pytest.mark.parametrize("action", ["add", "quantity", "remove", "merge"])
def test_deactivation_after_request_start_preserves_both_carts(plan, buyer, action):
    request = request_for(buyer)
    add_to_cart(request, plan_id=plan.pk)
    guest = request_for()
    add_to_cart(guest, plan_id=plan.pk)
    guest_cart = get_cart(guest)
    before = list(CartItem.objects.order_by("pk").values_list("pk", "cart_id", "quantity"))
    type(buyer).objects.filter(pk=buyer.pk).update(is_active=False)
    assert buyer.is_active
    operations = {
        "add": lambda: add_to_cart(request, plan_id=plan.pk),
        "quantity": lambda: set_quantity(request, plan_id=plan.pk, quantity=2),
        "remove": lambda: remove_from_cart(request, plan_id=plan.pk),
        "merge": lambda: merge_carts(user=buyer, guest_cart_id=guest_cart.pk),
    }
    with pytest.raises(PermissionDenied):
        operations[action]()
    assert list(CartItem.objects.order_by("pk").values_list("pk", "cart_id", "quantity")) == before
    assert Cart.objects.filter(pk=guest_cart.pk, user__isnull=True).exists()


@pytest.mark.parametrize("change", ["add", "set"])
def test_a_plan_deleted_in_the_same_moment_is_not_available(plan, buyer, change):
    request, plan_id = request_for(buyer), plan.pk
    Cart.objects.create(user=buyer)
    from apps.cart import services

    locked = services._locked_cart

    def deleted_meanwhile(*args, **kwargs):
        plan.delete()
        return locked(*args, **kwargs)

    with (
        patch.object(services, "_locked_cart", deleted_meanwhile),
        pytest.raises(ValidationError, match="این سرویس فعلاً موجود نیست"),
    ):
        if change == "add":
            add_to_cart(request, plan_id=plan_id)
        else:
            set_quantity(request, plan_id=plan_id, quantity=1)


def test_a_guest_signs_in_while_a_plan_of_the_cart_is_deleted(buyer, plan, monkeypatch):
    """The merge reads the lines, waits for the plan, and finds it gone."""
    request = request_for()
    add_to_cart(request, plan_id=plan.pk, quantity=1)
    guest = Cart.objects.get()
    locked = Plan.objects.select_for_update

    def deleted_meanwhile(*args, **kwargs):
        Plan.objects.filter(pk=plan.pk).delete()
        return locked(*args, **kwargs)

    monkeypatch.setattr(Plan.objects, "select_for_update", deleted_meanwhile)
    assert merge_carts(user=buyer, guest_cart_id=guest.pk) is False
    assert Cart.objects.get().user_id == buyer.pk and not CartItem.objects.exists()
