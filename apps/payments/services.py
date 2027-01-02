"""Cart checkout; payment initiation and verification are separate operations."""

import hashlib
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, cast

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_variables
from psycopg.errors import UniqueViolation

from apps.accounts.models import User
from apps.accounts.otp import normalize_digits, normalize_email
from apps.cart.models import Cart, CartItem
from apps.catalog.inputs import normalize_customer_input
from apps.core import events
from apps.core.formatting import panel_jalali, panel_moment, panel_toman, to_latin_digits
from apps.orders import holiday
from apps.orders.models import Order, OrderItem
from apps.orders.selectors import current_unpaid_order
from apps.orders.services import (
    OrderLine,
    Purchase,
    UnpaidOrderExists,
    check_order_limit,
    expire_unpaid_orders,
    mark_item_owed_again,
    mark_item_refunded,
    mark_order_paid,
    mark_order_unpaid,
    payment_refusal,
    place_order,
    quote_order,
    replay_checkout,
    undo_payment_refusal,
)
from apps.payments.models import Payment, Refund, ReturnedTransfer, UnmatchedMoney
from apps.payments.selectors import sent_together

QUOTE_SALT = "payments.quote"
QUOTE_AGE = 15 * 60


def _payment_operator(actor: User, permission: str = "payments.add_payment") -> User:
    account = User.objects.filter(pk=actor.pk, is_active=True, is_staff=True).first()
    if account is None or not account.has_perms(
        [permission, "orders.change_order", "orders.change_orderitem"]
    ):
        raise PermissionDenied
    return account


def _owner(actor: User) -> User:
    """The shop's owner, whatever rights staff have."""
    account = User.objects.filter(
        pk=actor.pk, is_active=True, is_staff=True, is_superuser=True
    ).first()
    if account is None:
        raise PermissionDenied
    return account


def _payment_order(order_id: int) -> Order:
    owner_id = Order.objects.values_list("user_id", flat=True).get(pk=order_id)
    User.objects.select_for_update(no_key=True).get(pk=owner_id)
    return Order.objects.select_for_update().get(pk=order_id)


def _received_amount(amount: Decimal, expected: Decimal) -> None:
    if not isinstance(amount, Decimal) or not amount.is_finite() or amount != expected:
        raise ValidationError(
            _("مبلغ دریافتی باید با مبلغ نهایی سفارش برابر باشد."), code="amount_mismatch"
        )


def _bank_reference(bank_ref: str) -> str:
    if not isinstance(bank_ref, str) or not bank_ref.strip() or len(bank_ref) > 64:
        raise ValidationError(
            _("شماره‌ی پیگیری بانک را وارد کنید. این شماره حداکثر ۶۴ کاراکتر دارد.")
        )
    return to_latin_digits(bank_ref.strip())


def _destination(kind: str, last4: str) -> str:
    """The last four digits of where money was sent; no more of the number is ever kept."""
    if isinstance(last4, str):
        last4 = last4.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    if (
        kind not in Refund.Destination.values
        or not isinstance(last4, str)
        or not re.fullmatch(r"[0-9]{4}", last4)
    ):
        raise ValidationError(_("کارت یا شبا را انتخاب کنید و چهار رقم آخر شماره‌اش را وارد کنید."))
    return last4


def _whole_toman(amount: Decimal) -> bool:
    return (
        isinstance(amount, Decimal)
        and amount.is_finite()
        and amount > 0
        and amount == amount.to_integral_value()
    )


@sensitive_variables()
@transaction.atomic
def record_manual_payment(*, order_id: int, actor: User, amount: Decimal, bank_ref: str) -> Payment:
    account = _payment_operator(actor)
    order = _payment_order(order_id)
    _received_amount(amount, order.total_amount)
    bank_ref = _bank_reference(bank_ref)
    verified = order.payments.select_for_update().filter(status=Payment.Status.VERIFIED).first()
    if verified is not None:
        if (
            verified.method != Payment.Method.MANUAL
            or to_latin_digits(verified.bank_ref) != bank_ref
        ):
            raise ValidationError(_("پرداخت این سفارش قبلاً با مشخصات دیگری ثبت شده است."))
        return confirm_payment(payment_id=verified.pk, actor=account)
    if refusal := payment_refusal(order):
        raise ValidationError(refusal)
    payment = Payment.objects.create(
        order=order,
        method=Payment.Method.MANUAL,
        amount=order.total_amount,
        bank_ref=bank_ref,
        matched_by=account,
    )
    return confirm_payment(payment_id=payment.pk, actor=account)


@transaction.atomic
def confirm_payment(*, payment_id: int, actor: User) -> Payment:
    account = _payment_operator(actor)
    order = _payment_order(Payment.objects.values_list("order_id", flat=True).get(pk=payment_id))
    payment = Payment.objects.select_for_update().get(pk=payment_id, order=order)
    _received_amount(payment.amount, order.total_amount)
    if payment.status == Payment.Status.VERIFIED:
        return payment
    if payment.method != Payment.Method.MANUAL or payment.status != Payment.Status.CREATED:
        raise ValidationError(
            _("این پرداخت را نمی‌توانید به‌عنوان پرداخت خارج از درگاه تأیید کنید.")
        )
    _bank_reference(payment.bank_ref)
    if payment.matched_by_id != account.pk:
        raise PermissionDenied
    # Before the time is stamped, so a holiday cannot end between it and the clock's start.
    holiday.lock()
    payment.status, payment.verified_at = Payment.Status.VERIFIED, timezone.now()
    payment.save(update_fields=["status", "verified_at"])
    mark_order_paid(order=order, payment=payment, actor=account)
    return payment


PAYMENT_UNDONE = _("ثبت این پرداخت قبلاً لغو شده است.")


@transaction.atomic
def undo_payment(*, payment_id: int, actor: User, reason: str) -> Payment:
    """A manual payment recorded on the wrong order."""
    account = _owner(actor)
    reason = _short_note(reason)
    if not reason:
        raise ValidationError(_("بنویسید چرا ثبت این پرداخت را لغو می‌کنید."))
    order = _payment_order(Payment.objects.values_list("order_id", flat=True).get(pk=payment_id))
    payment = Payment.objects.select_for_update().get(
        pk=payment_id,
        order=order,
        method=Payment.Method.MANUAL,
        status__in=[Payment.Status.VERIFIED, Payment.Status.UNDONE],
    )
    if payment.status == Payment.Status.UNDONE:
        raise ValidationError(PAYMENT_UNDONE)
    # Every change of an item's status waits for the order's lock, held since above.
    if refusal := undo_payment_refusal(order.items.defer("customer_input")):
        raise ValidationError(refusal)
    payment.status, payment.undone_by = Payment.Status.UNDONE, account
    payment.undone_at, payment.undo_reason = timezone.now(), reason
    payment.save(update_fields=["status", "undone_by", "undone_at", "undo_reason"])
    # Money of the list that this payment counted is in the account all the same.
    payment.unmatched_money.update(
        status=UnmatchedMoney.Status.OPEN, payment=None, closed_by=None, closed_at=None
    )
    mark_order_unpaid(order=order, actor=account, note=reason)
    from apps.orders import operator_events

    operator_events.record_payment_undone(order, payment)
    return payment


SENT_EARLY = _("طبق این تاریخ و ساعت، پول پیش از ثبت لغو خرید (%(moment)s) واریز شده است.")
SENT_BEFORE_RETURN = _("طبق این تاریخ، پول پیش از برگشت واریز قبلی (%(day)s) واریز شده است.")


def sent_early(refunds: Sequence[Refund], executed_at: datetime) -> str | None:
    """What to ask when the transfer was made before its money became owed, or owed again."""
    came_back = [row.returned_on for refund in refunds for row in refund.returned.all()]
    if came_back and timezone.localdate(executed_at) < (day := max(came_back)):
        return SENT_BEFORE_RETURN % {"day": panel_jalali(day)}
    # The bank-time field displays seconds, not the database's fractional seconds.
    owed_since = max(refund.created_at for refund in refunds).replace(microsecond=0)
    # Only a wrong clock dates a debt ahead of now, and it is still owed.
    if executed_at < owed_since <= timezone.now():
        return SENT_EARLY % {"moment": panel_moment(owed_since, seconds=True)}
    return None


@sensitive_variables()
@transaction.atomic
def execute_refunds(
    *,
    order_id: int,
    refund_ids: Sequence[int],
    actor: User,
    amount: Decimal,
    destination_kind: str,
    destination_last4: str,
    bank_ref: str,
    executed_at: datetime,
    early: bool = False,
) -> list[Refund]:
    """`early` says the operator knows the transfer was made before the cancellation was entered."""
    account = _payment_operator(actor, "payments.change_refund")
    if (
        not isinstance(refund_ids, (list, tuple))
        or not refund_ids
        or any(type(pk) is not int or pk <= 0 for pk in refund_ids)
        or len(set(refund_ids)) != len(refund_ids)
    ):
        raise ValidationError(_("انتخاب کنید کدام بازپرداخت‌ها را واریز کرده‌اید."))
    bank_ref = _bank_reference(bank_ref)
    destination_last4 = _destination(destination_kind, destination_last4)
    if (
        not isinstance(executed_at, datetime)
        or timezone.is_naive(executed_at)
        or executed_at > timezone.now()
    ):
        raise ValidationError(
            _("زمان واریز هنوز نرسیده است. زمانی را بنویسید که پول را واریز کرده‌اید.")
        )
    order = _payment_order(order_id)
    if not order.payments.select_for_update().filter(status=Payment.Status.VERIFIED).exists():
        raise ValidationError(_("این سفارش پرداخت تأییدشده ندارد."))
    item_ids = Refund.objects.filter(pk__in=refund_ids, order_item__order=order).values(
        "order_item_id"
    )
    items = {
        item.pk: item
        for item in OrderItem.objects.select_for_update()
        .filter(order=order, pk__in=item_ids)
        .defer("customer_input")
        .order_by("pk")
    }
    refunds = list(
        Refund.objects.select_for_update()
        .filter(pk__in=refund_ids, order_item_id__in=items)
        .order_by("pk")
    )
    if len(refunds) != len(refund_ids):
        raise ValidationError(_("فقط بازپرداخت‌های همین سفارش را انتخاب کنید."))
    if any(refund.status != Refund.Status.OWED for refund in refunds):
        raise ValidationError(
            _("واریز یکی از بازپرداخت‌های انتخابی قبلاً ثبت شده است. واریز جدیدی ثبت نشد.")
        )
    if any(items[refund.order_item_id].status != OrderItem.Status.CANCELLED for refund in refunds):
        raise ValidationError(_("یکی از محصولات انتخابی در انتظار بازپرداخت نیست."))
    if not _whole_toman(amount):
        raise ValidationError(_("مبلغ واریز باید با جمع بازپرداخت‌های انتخاب‌شده یکی باشد."))
    total = sum(refund.amount for refund in refunds)
    if amount != total:
        raise ValidationError(
            _("جمع بازپرداخت‌های انتخاب‌شده %(total)s است، ولی مبلغ واردشده %(amount)s است."),
            code="amount_mismatch",
            params={"total": panel_toman(total), "amount": panel_toman(amount)},
        )
    # As in `sent_early`: an order dated ahead of now was dated by a wrong clock.
    if executed_at < order.created_at.replace(microsecond=0) <= timezone.now():
        raise ValidationError(
            _("این زمان پیش از ثبت سفارش است. تاریخ و ساعت رسید بانک را بنویسید."),
            code="before_order",
        )
    if not early and (said := sent_early(refunds, executed_at)):
        raise ValidationError(said, code="before_debt")
    moves = []
    for refund in refunds:
        refund.status = Refund.Status.EXECUTED
        refund.destination_kind, refund.destination_last4 = destination_kind, destination_last4
        refund.bank_ref, refund.executed_by, refund.executed_at = bank_ref, account, executed_at
        refund.save(
            update_fields=[
                "status",
                "destination_kind",
                "destination_last4",
                "bank_ref",
                "executed_by",
                "executed_at",
            ]
        )
        moves.append(
            mark_item_refunded(item=items[refund.order_item_id], refund=refund, actor=account)
        )
    from apps.orders import operator_events

    operator_events.record_refunds_executed(
        order, refunds, first_event_id=moves[0].pk, executed_at=executed_at
    )
    return refunds


TRANSFER_RETURNED = _("برگشت این واریز قبلاً ثبت شده است.")


@transaction.atomic
def return_transfer(
    *, refund_id: int, actor: User, returned_on: date, expected_event_id: int
) -> list[Refund]:
    """The bank sent a refund back, so all that its transfer carried is owed again. What the
    transfer said is kept beside each refund, on the day it was made."""
    account = _owner(actor)
    order = _payment_order(
        Refund.objects.values_list("order_item__order_id", flat=True).get(pk=refund_id)
    )
    items = {
        item.pk: item
        for item in order.items.select_for_update().defer("customer_input").order_by("pk")
    }
    refunds = list(
        Refund.objects.select_for_update().filter(order_item_id__in=items).order_by("pk")
    )
    refund = next(row for row in refunds if row.pk == refund_id)
    if refund.status != Refund.Status.EXECUTED:
        raise ValidationError(TRANSFER_RETURNED)
    if items[refund.order_item_id].events.latest("pk").pk != expected_event_id:
        # It came back and was sent again since: this press is about the first transfer.
        raise ValidationError(_("وضعیت محصول عوض شده است. صفحه را دوباره باز کنید."))
    together = sent_together(refund, refunds)
    sent_on = max(timezone.localdate(row.executed_at) for row in together)
    if returned_on < sent_on:
        raise ValidationError(
            _("این واریز در %(day)s انجام شده است و پول نمی‌تواند پیش از آن برگشته باشد."),
            code="returned_on",
            params={"day": panel_jalali(sent_on)},
        )
    if returned_on > timezone.localdate():
        raise ValidationError(
            _("این روز هنوز نرسیده است. روزی را بنویسید که پول به حساب فروشگاه برگشته است."),
            code="returned_on",
        )
    now, moves = timezone.now(), []
    for row in together:
        ReturnedTransfer.objects.create(
            refund=row,
            amount=row.amount,
            destination_kind=row.destination_kind,
            destination_last4=row.destination_last4,
            bank_ref=row.bank_ref,
            executed_by_id=cast(int, row.executed_by_id),
            executed_at=cast(datetime, row.executed_at),
            returned_on=returned_on,
            created_by=account,
            created_at=now,
        )
        moves.append(mark_item_owed_again(item=items[row.order_item_id], actor=account))
        row.status = Refund.Status.OWED
        row.destination_kind = row.destination_last4 = row.bank_ref = ""
        row.executed_by = row.executed_at = None
        row.save(
            update_fields=[
                "status",
                "destination_kind",
                "destination_last4",
                "bank_ref",
                "executed_by",
                "executed_at",
            ]
        )
    # One transfer, one message, whatever it carried.
    events.emit("refund_returned", moves[0].pk, order.pk)
    from apps.orders import operator_events

    operator_events.record_refunds_returned(
        order, together, first_event_id=moves[0].pk, returned_on=returned_on, at=now
    )
    return together


MONEY_LISTED = _("همین پول قبلاً در پول‌های بلاتکلیف ثبت شده است.")
MONEY_CLOSED = _("تکلیف این پول قبلاً مشخص شده است.")


@sensitive_variables()
@transaction.atomic
def list_unmatched_money(
    *,
    actor: User,
    amount: Decimal,
    bank_ref: str,
    arrived_on: date,
    order_id: int | None = None,
    note: str = "",
) -> UnmatchedMoney:
    """Money that reached the account and is no order's payment, or is more than its order costs."""
    account = _payment_operator(actor)
    bank_ref = _bank_reference(bank_ref)
    if not _whole_toman(amount):
        raise ValidationError(_("مبلغ را به تومان و بدون اعشار وارد کنید."), code="amount")
    if arrived_on > timezone.localdate():
        raise ValidationError(
            _("این روز هنوز نرسیده است. روزی را بنویسید که پول به حساب رسیده است."),
            code="arrived_on",
        )
    note = _short_note(note)
    try:
        with transaction.atomic():
            return UnmatchedMoney.objects.create(
                amount=amount,
                bank_ref=bank_ref,
                arrived_on=arrived_on,
                order_id=order_id,
                note=note,
                created_by=account,
            )
    except IntegrityError as error:
        # The same line of the bank's list, or two presses at once.
        if not isinstance(error.__cause__, UniqueViolation):
            raise
        raise ValidationError(MONEY_LISTED) from error


_CARD = re.compile(r"(?<!\d)\d{4}(?:[\W_]{0,3}\d{4}){3}(?!\d)")
_SHEBA = re.compile(r"(?<!\d)\d{2}(?:[\W_]{0,3}\d{4}){5}[\W_]{0,3}\d{2}(?!\d)")


def _is_card(written: str) -> bool:
    """The check digit every bank card has, which four order numbers in a row seldom do."""
    digits = [int(one) for one in written if one.isdigit()][::-1]
    return sum(digits[::2] + [sum(divmod(2 * one, 10)) for one in digits[1::2]]) % 10 == 0


def _short_note(note: str) -> str:
    note = note.strip()
    if len(note) > 2000:
        raise ValidationError(_("متن یادداشت را کوتاه‌تر کنید."), code="note")
    if _SHEBA.search(note) or any(_is_card(found) for found in _CARD.findall(note)):
        raise ValidationError(
            _("شماره‌ی کامل کارت یا شبا را اینجا ننویسید. چهار رقم آخر کافی است."), code="note"
        )
    return note


def _open_money(money_id: int) -> UnmatchedMoney:
    """The row, held until it is closed. The last lock, after an order's and its payment's."""
    row = UnmatchedMoney.objects.select_for_update().get(pk=money_id)
    if row.status != UnmatchedMoney.Status.OPEN:
        raise ValidationError(MONEY_CLOSED)
    return row


def _close_money(row: UnmatchedMoney, account: User, status: str, **facts: Any) -> UnmatchedMoney:
    facts = {**facts, "status": status, "closed_by": account, "closed_at": timezone.now()}
    for name, value in facts.items():
        setattr(row, name, value)
    row.save(update_fields=list(facts))
    return row


@transaction.atomic
def use_unmatched_money(*, money_id: int, actor: User, order_id: int) -> UnmatchedMoney:
    """The money was for this order, whose payment now counts it."""
    account = _payment_operator(actor)
    order = _payment_order(order_id)
    payment = order.payments.select_for_update().filter(status=Payment.Status.VERIFIED).first()
    if payment is None:
        raise ValidationError(
            _("پرداخت این سفارش هنوز ثبت نشده است. اول آن را در صفحه‌ی سفارش ثبت کنید."),
            code="order",
        )
    row = _open_money(money_id)
    if row.arrived_on > timezone.localdate(cast(datetime, payment.verified_at)):
        raise ValidationError(
            _("این پول بعد از ثبت پرداخت این سفارش رسیده است، پس در آن پرداخت حساب نشده است."),
            code="order",
        )
    left = payment.amount - sum(payment.unmatched_money.values_list("amount", flat=True))
    if row.amount > left:
        # shortcut: a row is used whole, so the owner enters the rest again; split it here if
        # that comes up often.
        raise ValidationError(
            _(
                "این پول از پرداخت سفارش بیشتر است (%(left)s). مدیر فروشگاه باید این ردیف را «ثبت"
                " اشتباه» کند و فقط %(rest)s باقی‌مانده را دوباره بنویسد."
            ),
            code="order",
            params={"left": panel_toman(left), "rest": panel_toman(row.amount - left)},
        )
    return _close_money(row, account, UnmatchedMoney.Status.USED, payment=payment)


@sensitive_variables()
@transaction.atomic
def return_unmatched_money(
    *,
    money_id: int,
    actor: User,
    returned_on: date,
    destination_kind: str,
    destination_last4: str,
    bank_ref: str,
) -> UnmatchedMoney:
    """The shop sent the money back to whoever it came from."""
    account = _payment_operator(actor)
    bank_ref = _bank_reference(bank_ref)
    destination_last4 = _destination(destination_kind, destination_last4)
    row = _open_money(money_id)
    if returned_on < row.arrived_on:
        raise ValidationError(
            _("این پول در %(day)s رسیده است و نمی‌توانید پیش از آن برگردانده باشید."),
            code="returned_on",
            params={"day": panel_jalali(row.arrived_on)},
        )
    if returned_on > timezone.localdate():
        raise ValidationError(
            _("این روز هنوز نرسیده است. روزی را بنویسید که پول را واریز کرده‌اید."),
            code="returned_on",
        )
    return _close_money(
        row,
        account,
        UnmatchedMoney.Status.RETURNED,
        returned_on=returned_on,
        destination_kind=destination_kind,
        destination_last4=destination_last4,
        return_ref=bank_ref,
    )


@transaction.atomic
def drop_unmatched_money(*, money_id: int, actor: User, reason: str) -> UnmatchedMoney:
    """It never came, or was entered wrongly, so the shop owes it to nobody."""
    account = _owner(actor)
    reason = _short_note(reason)
    if not reason:
        raise ValidationError(_("بنویسید چرا این ردیف اشتباه است."), code="note")
    return _close_money(
        _open_money(money_id), account, UnmatchedMoney.Status.MISTAKE, reason=reason
    )


@dataclass(frozen=True)
class CheckoutQuote:
    purchase: Purchase
    token: str


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _cart_digest(cart: Cart, items: list[CartItem]) -> str:
    return hashlib.sha256(
        _json(
            [
                cart.pk,
                cart.updated_at.isoformat(),
                [[item.pk, item.plan_id, item.quantity, item.renews_id] for item in items],
            ]
        ).encode()
    ).hexdigest()


def _changed() -> ValidationError:
    return ValidationError(
        "اطلاعات سبد خرید تغییر کرده است. قیمت و شرایط جدید را ببینید و دوباره سفارش را ثبت کنید.",
        code="quote_changed",
    )


def _code_changed() -> ValidationError:
    return ValidationError(
        "با تغییر کد تخفیف، مبلغ نهایی عوض شد. دوباره «ثبت سفارش» را بزنید.",
        code="unapplied_discount",
    )


def _account(user: User, *, lock: bool) -> User:
    query = User.objects.select_for_update(no_key=True) if lock else User.objects.all()
    account = query.filter(pk=user.pk, is_active=True).first() if user.pk else None
    if account is None:
        raise PermissionDenied
    return account


def quote_checkout(*, user: User, discount_code: str = "") -> CheckoutQuote:
    account = _account(user, lock=False)
    if existing := current_unpaid_order(account):
        raise UnpaidOrderExists(existing)
    cart = Cart.objects.filter(user=account).first()
    items = list(cart.items.select_related("plan").order_by("pk")) if cart else []
    if cart is None or not items:
        raise ValidationError("سبد خرید شما خالی است.")
    check_order_limit(account)
    purchase = quote_order(
        user=account,
        lines=[OrderLine(item.plan, item.quantity, renews_id=item.renews_id) for item in items],
        discount_code=discount_code,
    )
    payload = {
        "version": 2,
        "user": account.pk,
        "cart": cart.pk,
        "cart_digest": _cart_digest(cart, items),
        "terms": purchase.terms_digest(),
        "code": purchase.code.code if purchase.code else "",
        "inputs": [[line.plan.pk, line.plan.input_type] for line in purchase.lines],
    }
    return CheckoutQuote(purchase, signing.dumps(payload, salt=QUOTE_SALT, compress=True))


def prepare_checkout(*, user: User) -> None:
    """An explicit review POST can release this customer's overdue claims."""
    account = _account(user, lock=False)
    expire_unpaid_orders(user_id=account.pk)


def _payload(token: str, user: User) -> dict[str, Any]:
    try:
        if not isinstance(token, str) or len(token) > 20000:
            raise signing.BadSignature
        payload = signing.loads(token, salt=QUOTE_SALT)
        if (
            not isinstance(payload, dict)
            or payload.get("version") != 2
            or payload.get("user") != user.pk
            or type(payload.get("cart")) is not int
            or not re.fullmatch(r"[0-9a-f]{64}", payload.get("cart_digest", ""))
            or not re.fullmatch(r"[0-9a-f]{64}", payload.get("terms", ""))
            or not isinstance(payload.get("code"), str)
            or not isinstance(payload.get("inputs"), list)
            or not 1 <= len(payload["inputs"]) <= 100
            or any(
                not isinstance(line, list)
                or len(line) != 2
                or type(line[0]) is not int
                or line[1] not in ("none", "email", "username")
                for line in payload["inputs"]
            )
            or len({line[0] for line in payload["inputs"]}) != len(payload["inputs"])
        ):
            raise signing.BadSignature
        return payload
    except signing.BadSignature, ValueError, TypeError:
        raise ValidationError(
            "صفحه‌ی ثبت سفارش را دوباره باز کنید تا آخرین اطلاعات سفارش را ببینید."
        ) from None


def _check_quote_age(token: str) -> None:
    try:
        signing.loads(token, salt=QUOTE_SALT, max_age=QUOTE_AGE)
    except signing.SignatureExpired:
        raise ValidationError(
            "این صفحه بیش از ۱۵ دقیقه باز مانده بود. قیمت و موجودی را دوباره ببینید و «ثبت سفارش» را بزنید.",
            code="quote_changed",
        ) from None


@transaction.atomic
def checkout(
    *,
    user: User,
    quote: str,
    checkout_id: uuid.UUID,
    customer_inputs: Mapping[str, str | None],
    email: str = "",
    discount_code: str | None = None,
    save_email: bool = False,
) -> Order:
    """`save_email` gives this order's address to an account that has none."""
    account = _account(user, lock=True)
    payload = _payload(quote, account)
    if discount_code is not None and (
        not isinstance(discount_code, str)
        or len(discount_code) > 32
        or normalize_digits(discount_code).upper() != payload["code"]
    ):
        # Still refused: the total shown was quoted without the code now in the field.
        raise _code_changed()
    if not isinstance(checkout_id, uuid.UUID) or not isinstance(customer_inputs, Mapping):
        raise ValidationError("اطلاعات ثبت سفارش درست نیست.")
    allowed = {str(line[0]) for line in payload["inputs"]}
    if set(customer_inputs) - allowed:
        raise ValidationError("اطلاعات ثبت سفارش درست نیست.")
    try:
        inputs = {
            str(plan_id): normalize_customer_input(kind, customer_inputs.get(str(plan_id)))
            for plan_id, kind in payload["inputs"]
        }
    except ValidationError as exc:
        # The form marks the field itself, so the page need not repeat it at the top.
        raise ValidationError(exc.messages[0], code="customer_input") from None
    if not isinstance(email, str):
        raise ValidationError("این ایمیل درست نیست.")
    email = normalize_email(email)
    submission = _json(
        {
            "quote": payload,
            "inputs": inputs,
            "email": email,
        }
    )
    digests = [
        salted_hmac("payments.checkout", submission, secret=secret, algorithm="sha256").hexdigest()
        for secret in [settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS]
    ]
    stored = (
        Order.objects.filter(checkout_id=checkout_id, user=account)
        .values_list(
            "submission_digest",
            flat=True,
        )
        .first()
    )
    digest = next(
        (value for value in digests if stored and constant_time_compare(stored, value)), digests[0]
    )
    if replay := replay_checkout(user=account, checkout_id=checkout_id, submission_digest=digest):
        return replay
    _check_quote_age(quote)
    if existing := current_unpaid_order(account):
        raise UnpaidOrderExists(existing)
    cart = Cart.objects.select_for_update().filter(pk=payload["cart"], user=account).first()
    items = list(cart.items.select_related("plan").order_by("pk")) if cart else []
    if cart is None or not items or _cart_digest(cart, items) != payload["cart_digest"]:
        raise _changed()
    order = place_order(
        user=account,
        lines=[
            OrderLine(
                item.plan, item.quantity, inputs.get(str(item.plan_id)), renews_id=item.renews_id
            )
            for item in items
        ],
        email=email,
        discount_code=payload["code"],
        checkout_id=checkout_id,
        submission_digest=digest,
        expected_terms=payload["terms"],
        save_email=save_email,
    )
    _check_quote_age(quote)
    cart.items.all().delete()
    Cart.objects.filter(pk=cart.pk).update(updated_at=timezone.now())
    return order
