from typing import Any

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import MoneyField


class Payment(models.Model):
    class Method(models.TextChoices):
        MANUAL = "manual", _("خارج از درگاه")
        GATEWAY = "gateway", _("درگاه")

    class Status(models.TextChoices):
        CREATED = "created", _("پرداخت‌نشده")
        INITIATED = "initiated", _("در حال پرداخت")
        VERIFIED = "verified", _("تأییدشده")
        FAILED = "failed", _("ناموفق")
        ABANDONED = "abandoned", _("تکمیل‌نشده")
        UNDONE = "undone", _("ثبت اشتباه")

    order = models.ForeignKey(
        "orders.Order", on_delete=models.PROTECT, related_name="payments", verbose_name=_("سفارش")
    )
    method = models.CharField(_("روش پرداخت"), max_length=16, choices=Method.choices)
    status = models.CharField(
        _("وضعیت"), max_length=12, choices=Status.choices, default=Status.CREATED
    )
    amount = MoneyField(verbose_name=_("مبلغ دریافتی"))
    bank_ref = models.CharField(_("شماره‌ی پیگیری بانک"), max_length=64, blank=True, default="")
    matched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, verbose_name=_("ثبت‌کننده")
    )
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, editable=False)
    verified_at = models.DateTimeField(_("زمان تأیید"), null=True, blank=True, editable=False)
    # A trigger keeps an undone payment as it is, beside everything it was recorded with.
    undone_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("لغوکننده‌ی ثبت"),
    )
    undone_at = models.DateTimeField(_("زمان لغو ثبت"), null=True, blank=True, editable=False)
    undo_reason = models.TextField(_("دلیل لغو ثبت"), blank=True, default="", db_default="")

    class Meta:
        verbose_name = _("پرداخت")
        verbose_name_plural = _("پرداخت‌ها")
        ordering = ["created_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=Q(status="verified"),
                name="payment_one_verified_per_order",
            ),
            models.CheckConstraint(condition=Q(amount__gt=0), name="payment_amount_positive"),
            models.CheckConstraint(
                condition=Q(method__in=["manual", "gateway"]), name="payment_method_valid"
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        "created",
                        "initiated",
                        "verified",
                        "failed",
                        "abandoned",
                        "undone",
                    ]
                ),
                name="payment_status_valid",
            ),
            models.CheckConstraint(
                condition=~Q(method="manual") | (Q(matched_by__isnull=False) & ~Q(bank_ref="")),
                name="payment_manual_has_reference",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status__in=["verified", "undone"], verified_at__isnull=False)
                    | (~Q(status__in=["verified", "undone"]) & Q(verified_at__isnull=True))
                ),
                name="payment_verification_has_time",
            ),
            models.CheckConstraint(
                condition=(
                    Q(status="undone", undone_by__isnull=False, undone_at__isnull=False)
                    & ~Q(undo_reason="")
                )
                | (
                    ~Q(status="undone")
                    & Q(undone_by__isnull=True, undone_at__isnull=True, undo_reason="")
                ),
                name="payment_undoing_complete",
            ),
        ]

    def __str__(self) -> str:
        return str(self.order)


class Refund(models.Model):
    """Money owed back for one cancelled paid item, then the transfer that returned it.

    Database triggers keep it: never deleted, an owed refund changes only by becoming executed,
    an executed one only by becoming owed again once a `ReturnedTransfer` keeps its facts, it
    never exceeds its item's paid amount nor the order's refunds its verified payment, and no item
    is REFUNDED without an executed one.
    """

    class Status(models.TextChoices):
        OWED = "owed", _("در انتظار واریز")
        EXECUTED = "executed", _("واریزشده")

    class Destination(models.TextChoices):
        CARD = "card", _("کارت")
        SHEBA = "sheba", _("شبا")

    order_item = models.OneToOneField(
        "orders.OrderItem",
        on_delete=models.PROTECT,
        related_name="refund",
        verbose_name=_("محصول سفارش"),
    )
    amount = MoneyField(verbose_name=_("مبلغ بازپرداخت"))
    status = models.CharField(
        _("وضعیت"), max_length=10, choices=Status.choices, default=Status.OWED
    )
    # Empty only for the system's 21-day cancellation (ADR-0009), which a trigger enforces.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("ثبت‌کننده"),
    )
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, editable=False)
    # Only the kind and the last four digits: the bank's own record proves where it went.
    destination_kind = models.CharField(
        _("نوع مقصد"), max_length=8, choices=Destination.choices, blank=True, default=""
    )
    destination_last4 = models.CharField(
        _("چهار رقم آخر مقصد"), max_length=4, blank=True, default=""
    )
    bank_ref = models.CharField(_("شماره‌ی پیگیری بانک"), max_length=64, blank=True, default="")
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("واریزکننده"),
    )
    executed_at = models.DateTimeField(_("زمان واریز"), null=True, blank=True)

    class Meta:
        verbose_name = _("بازپرداخت")
        verbose_name_plural = _("بازپرداخت‌ها")
        ordering = ["created_at", "pk"]
        constraints = [
            models.CheckConstraint(condition=Q(amount__gt=0), name="refund_amount_positive"),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="owed",
                        destination_kind="",
                        destination_last4="",
                        bank_ref="",
                        executed_by__isnull=True,
                        executed_at__isnull=True,
                    )
                    | (
                        Q(
                            status="executed",
                            destination_kind__in=["card", "sheba"],
                            destination_last4__regex=r"^[0-9]{4}$",
                            executed_by__isnull=False,
                            executed_at__isnull=False,
                        )
                        & ~Q(bank_ref="")
                    )
                ),
                name="refund_execution_complete",
            ),
        ]

    def __str__(self) -> str:
        return str(self.order_item)


class ReturnedTransfer(models.Model):
    """A refund's transfer that the bank sent back: what `Refund` said of it before the money was
    owed again. Triggers write it only for a transfer that is on the refund now, once, and never
    change or delete it."""

    refund = models.ForeignKey(
        Refund, on_delete=models.PROTECT, related_name="returned", verbose_name=_("بازپرداخت")
    )
    amount = MoneyField(verbose_name=_("مبلغ بازپرداخت"))
    destination_kind = models.CharField(
        _("نوع مقصد"), max_length=8, choices=Refund.Destination.choices
    )
    destination_last4 = models.CharField(_("چهار رقم آخر مقصد"), max_length=4)
    bank_ref = models.CharField(_("شماره‌ی پیگیری بانک"), max_length=64)
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name=_("واریزکننده"),
    )
    executed_at = models.DateTimeField(_("زمان واریز"))
    # A day and not a moment: the bank's list is compared by day, and gives a return no more.
    returned_on = models.DateField(_("تاریخ برگشت پول"))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name=_("ثبت‌کننده"),
    )
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, editable=False)

    class Meta:
        verbose_name = _("واریز برگشتی")
        verbose_name_plural = _("واریزهای برگشتی")
        ordering = ["created_at", "pk"]

    def __str__(self) -> str:
        return str(self.refund)


_NOT_RETURNED: dict[str, Any] = {
    "returned_on__isnull": True,
    "destination_kind": "",
    "destination_last4": "",
    "return_ref": "",
}


class UnmatchedMoney(models.Model):
    """Money in the shop's account that no payment counts: a stranger's, or what came beyond an
    order's total. The shop owes it until it is closed.

    A trigger lets no row go and keeps what was recorded. A row is closed once; only money that
    was used for a payment since undone is open again.
    """

    class Status(models.TextChoices):
        OPEN = "open", _("بلاتکلیف")
        USED = "used", _("استفاده‌شده برای سفارش")
        RETURNED = "returned", _("برگردانده‌شده")
        MISTAKE = "mistake", _("ثبت اشتباه")

    amount = MoneyField(verbose_name=_("مبلغ"))
    bank_ref = models.CharField(_("شماره‌ی پیگیری بانک"), max_length=64)
    arrived_on = models.DateField(_("تاریخ رسیدن پول"))
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="unmatched_money",
        verbose_name=_("سفارش"),
    )
    note = models.TextField(_("یادداشت"), blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name=_("ثبت‌کننده"),
    )
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, editable=False)
    status = models.CharField(_("وضعیت"), max_length=8, choices=Status.choices, default=Status.OPEN)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("تعیین‌تکلیف‌کننده"),
    )
    closed_at = models.DateTimeField(_("زمان تعیین تکلیف"), null=True, blank=True)
    # Used: the payment that counts this money.
    payment = models.ForeignKey(
        Payment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="unmatched_money",
        verbose_name=_("پرداخت"),
    )
    # Returned: what the bank's receipt says.
    returned_on = models.DateField(_("تاریخ واریز"), null=True, blank=True)
    destination_kind = models.CharField(
        _("نوع مقصد"), max_length=8, choices=Refund.Destination.choices, blank=True, default=""
    )
    destination_last4 = models.CharField(
        _("چهار رقم آخر مقصد"), max_length=4, blank=True, default=""
    )
    return_ref = models.CharField(_("شماره‌ی پیگیری واریز"), max_length=64, blank=True, default="")
    # A mistake: why.
    reason = models.TextField(_("دلیل"), blank=True, default="")

    class Meta:
        verbose_name = _("پول بلاتکلیف")
        verbose_name_plural = _("پول‌های بلاتکلیف")
        ordering = ["arrived_on", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gt=0) & ~Q(bank_ref=""), name="unmatched_money_has_facts"
            ),
            # The same line of the bank's list, entered twice. One transfer can bring the same
            # amount for two orders, each on a row of its own.
            models.UniqueConstraint(
                fields=["bank_ref", "amount", "arrived_on", "order"],
                condition=~Q(status="mistake"),
                nulls_distinct=False,
                name="unmatched_money_listed_once",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="open",
                        closed_by__isnull=True,
                        closed_at__isnull=True,
                        payment__isnull=True,
                        reason="",
                        **_NOT_RETURNED,
                    )
                    | Q(
                        status="used",
                        closed_by__isnull=False,
                        closed_at__isnull=False,
                        payment__isnull=False,
                        reason="",
                        **_NOT_RETURNED,
                    )
                    | (
                        Q(
                            status="returned",
                            closed_by__isnull=False,
                            closed_at__isnull=False,
                            payment__isnull=True,
                            reason="",
                            returned_on__gte=models.F("arrived_on"),
                            destination_kind__in=["card", "sheba"],
                            destination_last4__regex=r"^[0-9]{4}$",
                        )
                        & ~Q(return_ref="")
                    )
                    | (
                        Q(
                            status="mistake",
                            closed_by__isnull=False,
                            closed_at__isnull=False,
                            payment__isnull=True,
                            **_NOT_RETURNED,
                        )
                        & ~Q(reason="")
                    )
                ),
                name="unmatched_money_closing_complete",
            ),
        ]

    def __str__(self) -> str:
        return self.bank_ref
