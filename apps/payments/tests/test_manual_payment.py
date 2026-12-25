from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from apps.accounts.models import User
from apps.catalog.models import Plan
from apps.orders.clock import delivery_deadline
from apps.orders.models import DiscountCode, Order, OrderItemEvent
from apps.orders.services import (
    OrderLine,
    cancel_paid_item,
    cancel_unpaid_order,
    delete_expired_details,
    expire_unpaid_orders,
    place_order,
)
from apps.payments import services
from apps.payments.models import Payment, Refund

pytestmark = pytest.mark.django_db


@pytest.fixture
def operator():
    return User.objects.create_superuser("operator@example.test")


@pytest.fixture
def order(buyer, plan):
    Plan.objects.filter(pk=plan.pk).update(stock_quantity=2)
    DiscountCode.objects.create(code="SAVE", kind="fixed", value=100, max_uses=1)
    return place_order(user=buyer, lines=[OrderLine(plan, 2)], discount_code="SAVE")


def lapse(order):
    """The sweep cancels it: its units go back to stock and its code can be used again."""
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    assert expire_unpaid_orders() == 1
    order.refresh_from_db()


@pytest.fixture
def lapsed(order):
    lapse(order)
    return order


def claims(order):
    """What the order holds: units left on its plan, and uses of its code."""
    plan = Plan.objects.get(pk=order.items.first().plan_id)
    return plan.stock_quantity, DiscountCode.objects.get(code="SAVE").used_count


def record(order, operator, **changes):
    return services.record_manual_payment(
        **{
            "order_id": order.pk,
            "actor": operator,
            "amount": order.total_amount,
            "bank_ref": "bank-reference-123",
            **changes,
        }
    )


def test_confirmation_uses_saved_total_and_preserves_claims_on_replay(order, operator):
    Plan.objects.filter(pk=order.items.first().plan_id).update(sale_price=1)
    payment = record(order, operator)
    assert payment.method == "manual" and payment.status == "verified"
    assert payment.amount == Decimal("399900") and payment.bank_ref == "bank-reference-123"
    assert payment.matched_by_id == operator.pk and payment.verified_at is not None
    assert record(order, operator).pk == payment.pk
    items = list(order.items.all())
    assert all(item.status == "QUEUED" and item.paid_at == payment.verified_at for item in items)
    events = OrderItemEvent.objects.filter(order_item__order=order, to_status="QUEUED")
    assert events.count() == 2
    assert all(event.actor == "operator" and event.actor_user_id == operator.pk for event in events)
    assert not events.exclude(note="").exists()
    assert Plan.objects.get(pk=items[0].plan_id).stock_quantity == 0
    assert DiscountCode.objects.get(code="SAVE").used_count == 1
    assert not order.discountredemption.released_at
    assert expire_unpaid_orders() == 0
    assert Payment.objects.count() == 1


@pytest.mark.parametrize(
    "amount",
    [
        Decimal("399899"),
        Decimal("399901"),
        Decimal("0"),
        Decimal("1.1"),
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("1e30"),
        "399900",
        True,
    ],
)
def test_invalid_or_mismatched_amount_writes_nothing(order, operator, amount):
    with pytest.raises(ValidationError):
        record(order, operator, amount=amount)
    assert not Payment.objects.exists()
    assert not order.items.exclude(status="PENDING_PAYMENT").exists()
    assert OrderItemEvent.objects.count() == 2


@pytest.mark.parametrize("reference", ["", "  ", None, "x" * 65])
def test_reference_is_required_and_bounded(order, operator, reference):
    with pytest.raises(ValidationError):
        record(order, operator, bank_ref=reference)
    assert not Payment.objects.exists()


def test_a_reference_typed_in_persian_digits_is_stored_in_latin_ones(order, operator):
    payment = record(order, operator, bank_ref=" TR-۱۲۳٤ ")
    assert payment.bank_ref == "TR-1234"
    assert record(order, operator, bank_ref="TR-1234") == payment
    # One recorded before the digits were turned is the same reference still.
    Payment.objects.update(bank_ref="TR-۱۲۳۴")
    assert record(order, operator, bank_ref="TR-۱۲۳۴") == payment


def test_replay_cannot_replace_reference_or_bypass_amount_check(order, operator):
    original = record(order, operator)
    for changes in ({"bank_ref": "different"}, {"amount": Decimal("1")}):
        with pytest.raises(ValidationError):
            record(order, operator, **changes)
    original.refresh_from_db()
    assert original.bank_ref == "bank-reference-123"
    assert Payment.objects.count() == 1
    assert OrderItemEvent.objects.filter(to_status="QUEUED").count() == 2


@pytest.mark.parametrize("state", ["cancelled", "missing_input", "unknown"])
def test_ineligible_orders_cannot_be_confirmed(order, operator, state):
    if state == "cancelled":
        cancel_unpaid_order(order_id=order.pk, actor=operator, note="لغو آزمایشی")
    else:
        item = order.items.first()
        facts = item.product_snapshot.copy()
        if state == "missing_input":
            facts.update(input_type="email", requires_customer_input=True)
        else:
            facts.pop("telegram_required")
        item.product_snapshot = facts
        item.save(update_fields=["product_snapshot"])
    previous = list(order.items.values_list("status", flat=True))
    with pytest.raises(ValidationError):
        record(order, operator)
    assert not Payment.objects.exists()
    assert list(order.items.values_list("status", flat=True)) == previous


def test_a_late_payment_opens_the_order_again_and_takes_back_what_it_held(lapsed, operator):
    assert lapsed.cancelled_at is not None and claims(lapsed) == (2, 0)
    payment = record(lapsed, operator)
    assert record(lapsed, operator).pk == payment.pk
    lapsed.refresh_from_db()
    assert payment.status == "verified" and lapsed.cancelled_at is None
    for item in lapsed.items.all():
        assert (item.status, item.cancel_reason, item.stock_debited) == ("QUEUED", None, True)
        # The clock starts with the payment, never with the order's own date.
        assert item.paid_at == payment.verified_at
        assert item.due_at == delivery_deadline(
            paid_at=payment.verified_at, delivery_hours=item.product_snapshot["delivery_hours"]
        )
    assert claims(lapsed) == (0, 1)
    assert lapsed.discountredemption.released_at is None
    opened = OrderItemEvent.objects.filter(order_item__order=lapsed, from_status="CANCELLED")
    assert (
        list(opened.values_list("to_status", "actor", "actor_user"))
        == [("QUEUED", "operator", operator.pk)] * 2
    )
    assert expire_unpaid_orders() == 0


def test_money_already_sent_opens_an_order_its_customer_cancelled(order, operator):
    """Checkout asks for the open order to be paid or cancelled, so a customer waiting for
    the payment to be confirmed may cancel it."""
    cancel_unpaid_order(order_id=order.pk, actor=order.user)
    assert claims(order) == (2, 0)
    payment = record(order, operator)
    order.refresh_from_db()
    assert payment.status == "verified" and order.cancelled_at is None
    assert set(order.items.values_list("status", "cancel_reason", "stock_debited")) == {
        ("QUEUED", None, True)
    }
    assert claims(order) == (0, 1)


def test_a_payment_between_the_deadline_and_the_sweep_takes_nothing_twice(order, operator):
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now())
    record(order, operator)
    assert set(order.items.values_list("status", "stock_debited")) == {("QUEUED", True)}
    assert claims(order) == (0, 1)
    assert expire_unpaid_orders() == 0


@pytest.mark.parametrize(
    "left, after, debited",
    [(5, 3, [True, True]), (1, 0, [True, False]), (0, 0, [False] * 2), (None, None, [False] * 2)],
)
def test_a_late_payment_takes_only_the_units_that_are_left(lapsed, operator, left, after, debited):
    Plan.objects.update(stock_quantity=left, supplier_stock=left)
    record(lapsed, operator)
    plan = Plan.objects.get(pk=lapsed.items.first().plan_id)
    assert (plan.stock_quantity, plan.supplier_stock) == (after, after)
    # A later cancellation returns only what was really taken.
    assert list(lapsed.items.order_by("pk").values_list("stock_debited", flat=True)) == debited


def test_a_late_payment_keeps_its_discount_after_the_code_has_run_out(lapsed, operator):
    DiscountCode.objects.update(used_count=1)
    assert record(lapsed, operator).amount == lapsed.total_amount == Decimal("399900")
    assert claims(lapsed) == (0, 2)


def test_a_late_order_that_cannot_be_supplied_owes_its_whole_payment(lapsed, operator):
    Plan.objects.update(stock_quantity=0)
    payment = record(lapsed, operator)
    for item in lapsed.items.all():
        cancel_paid_item(
            order_id=lapsed.pk,
            item_id=item.pk,
            actor=operator,
            expected_event_id=item.events.latest("pk").pk,
            reason="supply_failure",
            note="تأمین نشد",
        )
    assert sum(refund.amount for refund in Refund.objects.all()) == payment.amount
    assert claims(lapsed) == (0, 0)


def test_a_late_payment_that_fails_leaves_the_order_cancelled(lapsed, operator):
    with patch("apps.orders.services.delivery_deadline", side_effect=RuntimeError("clock failed")):
        with pytest.raises(RuntimeError, match="clock failed"):
            record(lapsed, operator)
    lapsed.refresh_from_db()
    assert lapsed.cancelled_at is not None and not Payment.objects.exists()
    assert set(lapsed.items.values_list("status", "cancel_reason", "paid_at")) == {
        ("CANCELLED", "expired_unpaid", None)
    }
    assert claims(lapsed) == (2, 0) and lapsed.discountredemption.released_at is not None


@pytest.mark.parametrize("telegram_required", [False, True])
def test_a_late_payment_is_refused_once_the_details_it_needs_are_deleted(
    buyer, plan, operator, telegram_required
):
    plan.input_type, plan.max_quantity, plan.telegram_required = "email", 1, telegram_required
    plan.save()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1, "target@example.test")])
    lapse(order)
    assert delete_expired_details(timezone.localdate() + timedelta(days=30)) == 1
    with pytest.raises(ValidationError) as exc_info:
        record(order, operator)
    message = " ".join(exc_info.value.messages)
    assert "۳۰ روز" in message and "حذف شده" in message and "سفارش جدید" in message
    assert order.items.get().status == "CANCELLED" and not Payment.objects.exists()


def test_collected_input_is_allowed_from_snapshot_not_current_plan(buyer, plan, operator):
    plan.input_type = "email"
    plan.max_quantity = 1
    plan.save()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1, "target@example.test")])
    Plan.objects.filter(pk=plan.pk).update(telegram_required=True)
    assert record(order, operator).status == "verified"


@pytest.mark.parametrize("kind", ["customer", "unpermitted", "inactive", "stale"])
def test_service_checks_stored_active_operator_and_permissions(order, operator, buyer, kind):
    actor = buyer if kind == "customer" else operator
    if kind == "unpermitted":
        actor = User.objects.create_user("staff@example.test", is_staff=True)
    if kind == "inactive":
        User.objects.filter(pk=actor.pk).update(is_active=False)
    if kind == "stale":
        User.objects.filter(pk=actor.pk).update(is_superuser=False, is_staff=False)
    with pytest.raises(PermissionDenied):
        record(order, actor)
    assert not Payment.objects.exists()


def test_scoped_operator_permissions_are_sufficient(order):
    actor = User.objects.create_user("permitted@example.test", is_staff=True)
    for app, codename in (
        ("orders", "change_order"),
        ("orders", "change_orderitem"),
        ("payments", "add_payment"),
    ):
        actor.user_permissions.add(
            Permission.objects.get(content_type__app_label=app, codename=codename)
        )
    assert record(order, actor).matched_by_id == actor.pk


def test_event_failure_rolls_back_payment_items_and_times(order, operator):
    with patch.object(OrderItemEvent.objects, "create", side_effect=RuntimeError("write failed")):
        with pytest.raises(RuntimeError, match="write failed"):
            record(order, operator)
    assert not Payment.objects.exists()
    assert not order.items.exclude(status="PENDING_PAYMENT", paid_at=None).exists()
    assert Plan.objects.get(pk=order.items.first().plan_id).stock_quantity == 0
    assert DiscountCode.objects.get(code="SAVE").used_count == 1


def test_deadlines_use_saved_hours_and_survive_replay(order, operator, monkeypatch):
    saved = list(order.items.values_list("product_snapshot__delivery_hours", flat=True))
    product = order.items.first().plan.product
    product.delivery_hours = 1 if saved[0] != 1 else 2
    product.save()
    payment = record(order, operator)
    deadlines = list(order.items.values_list("due_at", flat=True))
    assert deadlines == [
        delivery_deadline(paid_at=payment.verified_at, delivery_hours=hours) for hours in saved
    ]
    monkeypatch.setattr(timezone, "now", lambda: payment.verified_at + timedelta(days=3))
    assert record(order, operator).pk == payment.pk
    assert list(order.items.values_list("due_at", flat=True)) == deadlines


def test_collected_details_have_a_recorded_receipt_and_start_at_payment(buyer, plan, operator):
    plan.input_type, plan.max_quantity = "email", 1
    plan.save()
    order = place_order(user=buyer, lines=[OrderLine(plan, 1, "target@example.test")])
    item = order.items.get()
    assert item.input_received_at is not None and item.due_at is None
    payment = record(order, operator)
    item.refresh_from_db()
    assert item.input_received_at <= payment.verified_at
    assert item.due_at == delivery_deadline(
        paid_at=payment.verified_at,
        delivery_hours=item.product_snapshot["delivery_hours"],
        requires_input=True,
        input_received_at=item.input_received_at,
    )


def test_deadline_failure_rolls_back_all_financial_and_state_writes(order, operator):
    with patch("apps.orders.services.delivery_deadline", side_effect=RuntimeError("clock failed")):
        with pytest.raises(RuntimeError, match="clock failed"):
            record(order, operator)
    assert not Payment.objects.exists()
    assert not order.items.exclude(status="PENDING_PAYMENT", paid_at=None, due_at=None).exists()
    assert OrderItemEvent.objects.count() == 2


def test_database_blocks_a_second_verified_payment_and_protects_history(order, operator):
    payment = record(order, operator)
    with transaction.atomic(), pytest.raises(IntegrityError):
        Payment.objects.create(
            order=order,
            method="manual",
            status="verified",
            amount=payment.amount,
            bank_ref="another",
            matched_by=operator,
            verified_at=timezone.now(),
        )
    with pytest.raises(ProtectedError):
        order.delete()
    with pytest.raises(ProtectedError):
        operator.delete()


def test_confirmation_entry_checks_payment_and_order_amount(order, operator):
    payment = Payment.objects.create(
        order=order, method="manual", amount=1, bank_ref="ref", matched_by=operator
    )
    with pytest.raises(ValidationError):
        services.confirm_payment(payment_id=payment.pk, actor=operator)
    payment.refresh_from_db()
    assert payment.status == "created" and payment.verified_at is None
    assert not order.items.exclude(status="PENDING_PAYMENT").exists()


def test_replay_after_unpaid_deadline_keeps_original_confirmation(order, operator):
    payment = record(order, operator)
    Order.objects.filter(pk=order.pk).update(unpaid_expires_at=timezone.now() - timedelta(days=1))
    assert record(order, operator).pk == payment.pk
    assert expire_unpaid_orders() == 0
