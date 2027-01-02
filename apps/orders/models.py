"""Purchase facts, unpaid items and their permanent history."""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import connection, models
from django.db.models import F, Q
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import MoneyField
from apps.core.fields import EncryptedTextField
from apps.core.formatting import to_panel_digits

SUPPORT_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
# How long an unpaid order keeps others from a supplier's units. The customer has a whole day to
# pay, and the shop's own stock waits as long.
SUPPLIER_HOLD = timedelta(hours=2)


def support_token() -> str:
    return "".join(secrets.choice(SUPPORT_ALPHABET) for _ in range(12))


def next_order_number() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval('orders_order_number_seq')")
        return int(cursor.fetchone()[0])


def tracking_token() -> str:
    return secrets.token_urlsafe(16)


def unpaid_deadline() -> datetime:
    return timezone.now() + timedelta(hours=24)


class DiscountCode(models.Model):
    class Kind(models.TextChoices):
        PERCENT = "percent", _("درصدی")
        FIXED = "fixed", _("مبلغ ثابت")

    class Scope(models.TextChoices):
        ALL = "all", _("همه‌ی محصولات")
        SELECTED = "selected", _("محصولات انتخاب‌شده")

    code = models.CharField(
        _("کد"), max_length=8, unique=True, validators=[RegexValidator(r"\A[A-Z0-9]{4,8}\Z")]
    )
    kind = models.CharField(_("نوع"), max_length=8, choices=Kind.choices)
    value = MoneyField(verbose_name=_("مقدار"))
    scope = models.CharField(
        _("روی کدام محصولات"), max_length=8, choices=Scope.choices, default=Scope.ALL
    )
    products = models.ManyToManyField("catalog.Product", verbose_name=_("محصولات"), blank=True)
    max_uses = models.PositiveIntegerField(_("حداکثر تعداد استفاده"), null=True, blank=True)
    used_count = models.PositiveIntegerField(_("تعداد استفاده، بدون سفارش‌های لغوشده"), default=0)
    per_user_limit = models.PositiveIntegerField(
        _("حداکثر استفاده برای هر مشتری"), null=True, blank=True
    )
    min_order_amount = MoneyField(verbose_name=_("حداقل مبلغ سفارش"), null=True, blank=True)
    valid_from = models.DateTimeField(_("شروع اعتبار"), null=True, blank=True)
    valid_until = models.DateTimeField(_("پایان اعتبار"), null=True, blank=True)
    is_active = models.BooleanField(_("فعال"), default=True)
    created_at = models.DateTimeField(_("زمان ایجاد"), auto_now_add=True)

    class Meta:
        verbose_name = _("کد تخفیف")
        verbose_name_plural = _("کدهای تخفیف")
        constraints = [
            models.CheckConstraint(
                condition=Q(code__regex=r"^[A-Z0-9]{4,8}$"), name="discount_code_format"
            ),
            models.CheckConstraint(
                condition=Q(kind__in=["percent", "fixed"]), name="discount_kind_valid"
            ),
            models.CheckConstraint(
                condition=Q(scope__in=["all", "selected"]), name="discount_scope_valid"
            ),
            models.CheckConstraint(condition=Q(value__gt=0), name="discount_value_positive"),
            models.CheckConstraint(
                condition=~Q(kind="percent") | Q(value__lte=100),
                name="discount_percent_at_most_100",
            ),
            models.CheckConstraint(
                condition=Q(max_uses__isnull=True) | Q(max_uses__gt=0),
                name="discount_max_uses_positive",
            ),
            models.CheckConstraint(
                condition=Q(per_user_limit__isnull=True) | Q(per_user_limit__gt=0),
                name="discount_user_limit_positive",
            ),
            models.CheckConstraint(
                condition=Q(min_order_amount__isnull=True) | Q(min_order_amount__gte=0),
                name="discount_minimum_not_negative",
            ),
            models.CheckConstraint(
                condition=Q(valid_from__isnull=True)
                | Q(valid_until__isnull=True)
                | Q(valid_from__lt=F("valid_until")),
                name="discount_window_valid",
            ),
        ]

    def __str__(self) -> str:
        return self.code

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)


class Order(models.Model):
    class Channel(models.TextChoices):
        WEB = "web", _("سایت")
        BOT = "bot", _("ربات")
        LEGACY = "legacy", _("سفارش قبلی")

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="orders",
        verbose_name=_("مشتری"),
    )
    order_number = models.BigIntegerField(
        _("شماره‌ی سفارش"), default=next_order_number, unique=True, editable=False
    )
    tracking_token = models.CharField(
        max_length=32, default=tracking_token, unique=True, editable=False
    )
    checkout_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    submission_digest = models.CharField(max_length=64, blank=True, default="", editable=False)
    unpaid_expires_at = models.DateTimeField(default=unpaid_deadline, db_index=True)
    expiry_last_attempt_at = models.DateTimeField(null=True, blank=True, editable=False)
    cancelled_at = models.DateTimeField(null=True, blank=True, editable=False)
    consent_text = models.TextField(blank=True, default="", editable=False)
    consent_version = models.CharField(max_length=20, blank=True, default="", editable=False)
    consent_accepted_at = models.DateTimeField(null=True, editable=False)
    discount_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    policy_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    placement_email = models.EmailField(
        _("ایمیل زمان خرید"), blank=True, default="", editable=False
    )
    # A delivery code by SMS goes here only while it is still the account's number.
    placement_phone = models.CharField(
        _("شماره‌ی موبایل زمان خرید"), max_length=20, blank=True, default="", editable=False
    )
    subtotal = MoneyField(verbose_name=_("جمع محصولات"))
    discount_code = models.ForeignKey(DiscountCode, on_delete=models.PROTECT, null=True, blank=True)
    discount_amount = MoneyField(verbose_name=_("تخفیف"), default=0)
    total_amount = MoneyField(verbose_name=_("مبلغ نهایی"))
    channel = models.CharField(
        _("مسیر ثبت"), max_length=8, choices=Channel.choices, default=Channel.WEB
    )
    created_at = models.DateTimeField(_("زمان ثبت"), default=timezone.now, editable=False)

    class Meta:
        verbose_name = _("سفارش")
        verbose_name_plural = _("سفارش‌ها")
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(subtotal__gte=0) & Q(discount_amount__gte=0) & Q(total_amount__gte=0),
                name="order_amounts_not_negative",
            ),
            models.CheckConstraint(
                condition=Q(total_amount=F("subtotal") - F("discount_amount")),
                name="order_total_matches_ledger",
            ),
            models.CheckConstraint(
                condition=Q(channel__in=["web", "bot", "legacy"]), name="order_channel_valid"
            ),
        ]

    def __str__(self) -> str:
        return gettext("سفارش %(number)s") % {"number": to_panel_digits(self.order_number)}


class OrderSupportIdentifier(models.Model):
    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, primary_key=True, related_name="support_identifier"
    )
    support_token = EncryptedTextField(default=support_token, editable=False)

    def __str__(self) -> str:
        return f"Support identifier for order {self.order_id}"

    @property
    def grouped_token(self) -> str:
        return " ".join(self.support_token[n : n + 4] for n in (0, 4, 8))


class OrderItem(models.Model):
    class Status(models.TextChoices):
        PENDING_PAYMENT = "PENDING_PAYMENT", _("در انتظار پرداخت")
        QUEUED = "QUEUED", _("در صف تحویل")
        AWAITING_INPUT = "AWAITING_INPUT", _("منتظر اطلاعات مشتری")
        DELIVERED = "DELIVERED", _("تحویل‌شده")
        REPLACEMENT_REQUESTED = "REPLACEMENT_REQUESTED", _("درخواست تعویض")
        CANCELLED = "CANCELLED", _("لغوشده")
        REFUNDED = "REFUNDED", _("بازپرداخت‌شده")

    class CancelReason(models.TextChoices):
        EXPIRED_UNPAID = "expired_unpaid", _("مهلت پرداخت تمام شده")
        CUSTOMER_BEFORE_PAYMENT = "customer_before_payment", _("درخواست مشتری پیش از پرداخت")
        CUSTOMER_AFTER_PAYMENT = "customer_after_payment", _("درخواست مشتری پس از پرداخت")
        SUPPLY_FAILURE = "supply_failure", _("تأمین نشد")
        INPUT_TIMEOUT = "input_timeout", _("اطلاعات فعال‌سازی دریافت نشده")
        WARRANTY_REFUND = "warranty_refund", _("بازپرداخت گارانتی")
        OPERATOR = "operator", _("پشتیبانی لغو کرد")

    class InputNotice(models.IntegerChoices):
        NONE = 0, _("بدون یادآوری")
        REMINDER = 1, _("یادآوری")
        FINAL = 2, _("آخرین یادآوری")

    order = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="items", verbose_name=_("سفارش")
    )
    plan = models.ForeignKey("catalog.Plan", on_delete=models.PROTECT, verbose_name=_("پلن"))
    status = models.CharField(
        _("وضعیت"), max_length=24, choices=Status.choices, default=Status.PENDING_PAYMENT
    )
    price_snapshot = MoneyField(verbose_name=_("قیمت فروش زمان خرید"))
    # Frozen at placement: a plan can later move to another product, so which items a
    # code covered cannot be worked out again.
    discount_share = MoneyField(verbose_name=_("سهم تخفیف"), default=0, editable=False)
    cost_snapshot = MoneyField(verbose_name=_("قیمت تأمین زمان خرید"))
    product_snapshot = models.JSONField(_("اطلاعات زمان خرید"))
    customer_input = EncryptedTextField(blank=True, default="")
    stock_debited = models.BooleanField(default=False, editable=False)
    paid_at = models.DateTimeField(_("زمان تأیید پرداخت"), null=True, blank=True, editable=False)
    due_at = models.DateTimeField(
        _("مهلت تحویل"), null=True, blank=True, editable=False, db_index=True
    )
    input_received_at = models.DateTimeField(
        _("زمان دریافت اطلاعات فعال‌سازی"), null=True, blank=True, editable=False
    )
    input_requested_at = models.DateTimeField(
        _("زمان درخواست اطلاعات"), null=True, blank=True, editable=False
    )
    sla_paused_at = models.DateTimeField(
        _("زمان توقف مهلت تحویل"), null=True, blank=True, editable=False
    )
    # What was wrong with the details the customer gave, in words the customer reads. It lives
    # as long as the question: the receipt of new details, or retention, clears it.
    input_question = models.CharField(
        _("پیام به مشتری درباره‌ی اطلاعات"),
        max_length=300,
        blank=True,
        default="",
        db_default="",
        editable=False,
    )
    # The last notice of the input-timeout ladder in the current waiting episode (ADR-0009).
    input_notice = models.PositiveSmallIntegerField(
        _("یادآوری اطلاعات"), choices=InputNotice.choices, default=0, editable=False
    )
    # Set with the final warning: the day it promised must not move afterwards.
    input_cancel_on = models.DateField(_("روز لغو خودکار"), null=True, editable=False)
    cancel_reason = models.CharField(  # noqa: DJ001 - no reason until cancellation
        _("دلیل لغو"), max_length=32, choices=CancelReason.choices, null=True, blank=True
    )
    delivered_at = models.DateTimeField(_("زمان تحویل"), null=True, blank=True, editable=False)
    expires_at = models.DateField(_("پایان اشتراک"), null=True, blank=True, editable=False)
    first_expires_on = models.DateField(_("پایان اشتراک در تحویل اول"), null=True, editable=False)
    warranty_ends_on = models.DateField(_("پایان گارانتی زمان تحویل"), null=True, editable=False)
    actual_cost = MoneyField(
        verbose_name=_("قیمت تأمین واقعی"), null=True, blank=True, editable=False
    )
    # The purchase this one extends. PROTECT: items are never deleted, and a renewal that
    # lost its link would leave the operator renewing an unknown account.
    renews = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        editable=False,
        related_name="renewals",
        verbose_name=_("تمدید"),
    )
    created_at = models.DateTimeField(_("زمان ثبت"), auto_now_add=True)

    class Meta:
        verbose_name = _("محصول سفارش")
        verbose_name_plural = _("محصولات سفارش")
        ordering = ["pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(actual_cost__isnull=True) | Q(actual_cost__gte=0),
                name="order_item_actual_cost_not_negative",
            ),
            models.CheckConstraint(
                condition=~Q(status__in=["DELIVERED", "REPLACEMENT_REQUESTED"])
                | Q(delivered_at__isnull=False),
                name="order_item_delivery_recorded",
            ),
            models.CheckConstraint(
                condition=Q(sla_paused_at__isnull=True) | Q(due_at__isnull=False),
                name="order_item_pause_requires_deadline",
            ),
            models.CheckConstraint(
                condition=Q(
                    status__in=[
                        "PENDING_PAYMENT",
                        "QUEUED",
                        "AWAITING_INPUT",
                        "DELIVERED",
                        "REPLACEMENT_REQUESTED",
                        "CANCELLED",
                        "REFUNDED",
                    ]
                ),
                name="order_item_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(price_snapshot__gte=0) & Q(cost_snapshot__gte=0),
                name="order_item_prices_not_negative",
            ),
            models.CheckConstraint(
                condition=Q(discount_share__gte=0) & Q(discount_share__lte=F("price_snapshot")),
                name="order_item_discount_share_within_price",
            ),
            models.CheckConstraint(
                condition=Q(cancel_reason__isnull=True)
                | Q(
                    cancel_reason__in=[
                        "expired_unpaid",
                        "customer_before_payment",
                        "customer_after_payment",
                        "supply_failure",
                        "input_timeout",
                        "warranty_refund",
                        "operator",
                    ]
                ),
                name="order_item_cancel_reason_valid",
            ),
            models.CheckConstraint(
                condition=~Q(status__in=["CANCELLED", "REFUNDED"]) | Q(cancel_reason__isnull=False),
                name="order_item_cancel_has_reason",
            ),
            models.CheckConstraint(
                condition=Q(input_notice__in=[0, 1, 2]), name="order_item_input_notice_valid"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.order} · {self.product_snapshot.get('name', '')}"

    @property
    def paid_amount(self) -> Decimal:
        return self.price_snapshot - self.discount_share

    @property
    def clock_requires_input(self) -> bool:
        return bool(
            self.product_snapshot.get("requires_customer_input")
            or self.product_snapshot.get("telegram_required")
        )


class Review(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", _("در انتظار بررسی")
        PUBLISHED = "published", _("منتشرشده")
        HIDDEN = "hidden", _("پنهان‌شده")

    order_item = models.OneToOneField(OrderItem, on_delete=models.CASCADE)
    rating = models.PositiveSmallIntegerField()
    text = models.CharField(max_length=1000, blank=True)
    status = models.CharField(max_length=9, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        verbose_name = _("نظر")
        verbose_name_plural = _("بررسی نظرها")
        constraints = [
            models.CheckConstraint(
                condition=Q(rating__range=(1, 5)), name="review_rating_one_to_five"
            ),
            models.CheckConstraint(
                condition=Q(status__in=["pending", "published", "hidden"]),
                name="review_status_valid",
            ),
        ]

    def __str__(self) -> str:
        return gettext("نظر %(number)s") % {"number": to_panel_digits(self.pk)}


class CredentialAccessLog(models.Model):
    class Source(models.TextChoices):
        PANEL = "panel", _("پنل")
        CUSTOMER = "customer", _("مشتری")

    class Target(models.TextChoices):
        CUSTOMER_INPUT = "customer_input", _("اطلاعات فعال‌سازی")
        DELIVERY = "delivery", _("اطلاعات تحویل")
        CLAIM_DETAIL = "claim_detail", _("توضیح درخواست تعویض")

    order_item = models.ForeignKey(OrderItem, on_delete=models.PROTECT)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    ip = models.GenericIPAddressField(null=True)
    target = models.CharField(max_length=16, choices=Target.choices)
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.PANEL)
    created_at = models.DateTimeField(default=timezone.now, editable=False, db_index=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = _("دیدن اطلاعات محرمانه")
        verbose_name_plural = _("تاریخچه‌ی دیدن اطلاعات محرمانه")
        constraints = [
            models.CheckConstraint(
                condition=Q(target__in=["customer_input", "delivery", "claim_detail"]),
                name="credential_access_target_valid",
            ),
            models.CheckConstraint(
                condition=Q(source__in=["panel", "customer"]),
                name="credential_access_source_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.order_item_id} / {self.user_id} / {self.created_at.isoformat()}"


class OrderEmailRecovery(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT)
    email = models.EmailField()
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    telegram_id = models.BigIntegerField()
    telegram_linked_at = models.DateTimeField()
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    def __str__(self) -> str:
        return f"{self.order_id} / {self.operator_id} / {self.created_at.isoformat()}"


class Holiday(models.Model):
    """Days the owner does not deliver: while one is open, delivery clocks stand still.

    The open row is the setting; the closed rows are the record of when it was used.
    """

    started_at = models.DateTimeField(_("شروع"), default=timezone.now, editable=False)
    started_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name=_("شروع‌کننده"),
        editable=False,
    )
    ended_at = models.DateTimeField(_("پایان"), null=True, blank=True, editable=False)
    ended_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        null=True,
        blank=True,
        verbose_name=_("پایان‌دهنده"),
        editable=False,
    )

    class Meta:
        verbose_name = _("تعطیلی")
        verbose_name_plural = _("تعطیلی‌ها")
        ordering = ["-started_at", "-pk"]
        constraints = [
            # NULLs would otherwise count as distinct, and two open holidays would pass.
            models.UniqueConstraint(
                fields=["ended_at"],
                condition=Q(ended_at__isnull=True),
                nulls_distinct=False,
                name="holiday_one_open",
            ),
            models.CheckConstraint(
                condition=Q(ended_at__isnull=True, ended_by__isnull=True)
                | Q(ended_at__isnull=False, ended_by__isnull=False),
                name="holiday_end_recorded_together",
            ),
            models.CheckConstraint(
                condition=Q(ended_at__isnull=True) | Q(ended_at__gte=F("started_at")),
                name="holiday_ends_after_it_starts",
            ),
        ]

    def __str__(self) -> str:
        return f"Holiday {self.pk} from {self.started_at.isoformat()}"


class OrderItemEvent(models.Model):
    class ClaimReason(models.TextChoices):
        DETAILS = "details_failed", _("اطلاعات ورود اکانت یا کد تحویل‌داده‌شده درست نیست.")
        SUBSCRIPTION = "subscription_mismatch", _("اشتراک فعال نیست یا نوع آن با سفارش فرق دارد.")
        STOPPED = "stopped_early", _("اشتراک کار می‌کرد، اما پیش از پایان گارانتی قطع شده است.")
        # The buyer's own words go in a ClaimDetail row, read only through a logged reveal.
        OTHER = "other", _("مشکل دیگری دارد.")

    class Actor(models.TextChoices):
        OPERATOR = "operator", _("پشتیبانی")
        CUSTOMER = "customer", _("مشتری")
        SYSTEM = "system", _("سیستم")

    order_item = models.ForeignKey(OrderItem, on_delete=models.PROTECT, related_name="events")
    from_status = models.CharField(  # noqa: DJ001 - creation has no previous state
        max_length=24, choices=OrderItem.Status.choices, null=True
    )
    to_status = models.CharField(max_length=24, choices=OrderItem.Status.choices)
    actor = models.CharField(max_length=12, choices=Actor.choices)
    actor_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True)
    note = models.TextField(blank=True, default="")
    claim_reason = models.CharField(
        max_length=32, choices=ClaimReason.choices, blank=True, default=""
    )
    # Set only on the pause and the resume a holiday writes, which the customer's history omits.
    holiday = models.ForeignKey(
        Holiday, on_delete=models.PROTECT, null=True, blank=True, related_name="events"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = _("تغییر وضعیت محصول سفارش")
        verbose_name_plural = _("تغییرهای وضعیت محصول سفارش")
        ordering = ["created_at", "pk"]
        constraints = [
            models.CheckConstraint(
                condition=Q(actor__in=["operator", "customer", "system"]),
                name="order_event_actor_valid",
            ),
            models.CheckConstraint(
                condition=Q(claim_reason="")
                | (
                    Q(
                        claim_reason__in=[
                            "details_failed",
                            "subscription_mismatch",
                            "stopped_early",
                            "other",
                        ]
                    )
                    & Q(
                        from_status__isnull=False,
                        from_status="DELIVERED",
                        to_status="REPLACEMENT_REQUESTED",
                    )
                    & (Q(actor="customer", note="") | (Q(actor="operator") & ~Q(note="")))
                ),
                name="order_event_claim_reason_valid",
            ),
            models.CheckConstraint(
                condition=Q(from_status__isnull=True) | Q(from_status__in=OrderItem.Status.values),
                name="order_event_from_status_valid",
            ),
            models.CheckConstraint(
                condition=Q(to_status__in=OrderItem.Status.values),
                name="order_event_to_status_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{to_panel_digits(self.order_item_id)} · {self.get_to_status_display()}"


class ClaimDetail(models.Model):
    """What is written on a replacement request: the buyer's words and Telegram handle, and the
    shop's answer when it says no.

    The words may hold account details, so they are encrypted and live in a row no history,
    timeline or panel page loads by the way: only the logged reveal reads them, and retention
    deletes the row with the item's other details (ADR-0007). The handle is how support reaches
    the buyer, so the panel shows it as it is. The answer is written for the buyer, who reads it
    on their signed-in order page; no email, SMS or bot message repeats it.
    """

    event = models.OneToOneField(
        OrderItemEvent, on_delete=models.CASCADE, related_name="claim_detail"
    )
    text = EncryptedTextField(_("توضیح مشتری"), null=True, blank=True)
    telegram = models.CharField(_("نام کاربری تلگرام مشتری"), max_length=32, blank=True, default="")
    answer = EncryptedTextField(_("پاسخ به مشتری"), null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"Claim detail for event {self.event_id}"


class Delivery(models.Model):
    """One set of account details, tied to the history row that delivered it.

    A replacement adds a set and never edits an earlier one; the latest is current.
    """

    order_item = models.ForeignKey(OrderItem, on_delete=models.PROTECT, related_name="deliveries")
    event = models.OneToOneField(OrderItemEvent, on_delete=models.PROTECT, related_name="delivery")
    note = EncryptedTextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]

    def __str__(self) -> str:
        return f"Delivery {self.pk} for item {self.order_item_id}"


class DeliveryField(models.Model):
    delivery = models.ForeignKey(Delivery, on_delete=models.CASCADE, related_name="fields")
    position = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=100)
    value = EncryptedTextField()

    class Meta:
        ordering = ["delivery", "position"]
        constraints = [
            models.UniqueConstraint(
                fields=["delivery", "position"], name="delivery_field_position_unique"
            )
        ]

    def __str__(self) -> str:
        return f"Field {self.position} of delivery {self.delivery_id}"


class DiscountRedemption(models.Model):
    discount_code = models.ForeignKey(DiscountCode, on_delete=models.PROTECT)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name=_("مشتری"), on_delete=models.PROTECT
    )
    order = models.OneToOneField(Order, verbose_name=_("سفارش"), on_delete=models.PROTECT)
    amount = MoneyField(verbose_name=_("مبلغ تخفیف"))
    created_at = models.DateTimeField(_("زمان استفاده"), auto_now_add=True)
    released_at = models.DateTimeField(
        _("زمان آزاد شدن استفاده"), null=True, blank=True, editable=False
    )

    class Meta:
        verbose_name = _("استفاده از کد تخفیف")
        verbose_name_plural = _("سابقه‌ی استفاده از کد تخفیف")
        constraints = [
            models.CheckConstraint(
                condition=Q(amount__gte=0), name="discount_redemption_not_negative"
            )
        ]
        indexes = [models.Index(fields=["discount_code", "user"])]

    def __str__(self) -> str:
        return str(self.order)


class UnpaidExpirySweep(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    last_success_at = models.DateTimeField(_("آخرین بررسی موفق"))
    processed_count = models.PositiveSmallIntegerField(_("سفارش‌های لغوشده"))
    overdue_count = models.PositiveIntegerField(_("سفارش‌های گذشته از مهلت"))

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name="unpaid_sweep_singleton")]

    def __str__(self) -> str:
        return "بررسی مهلت پرداخت"


class OperatorEvent(models.Model):
    """Transactional outbox for the private operator Telegram events channel.

    Every row commits inside the same transaction as the order or payment change it describes
    (or as a daily report entry) and stores only non-sensitive snapshot facts, never credentials,
    typed free text, or personal contact data (ADR-0008, ADR-0010).
    """

    class Kind(models.TextChoices):
        ORDER_PLACED = "order_placed", "order_placed"
        PAYMENT_CONFIRMED = "payment_confirmed", "payment_confirmed"
        PAYMENT_UNDONE = "payment_undone", "payment_undone"
        INPUT_RECEIVED = "customer_input_received", "customer_input_received"
        DELIVERY_COMPLETED = "delivery_completed", "delivery_completed"
        CUSTOMER_CLAIM = "customer_claim", "customer_claim"
        ITEM_CANCELLED = "item_cancelled", "item_cancelled"
        UNPAID_CANCELLED = "unpaid_cancelled", "unpaid_cancelled"
        ITEM_REFUNDED = "item_refunded", "item_refunded"
        REFUND_RETURNED = "refund_returned", "refund_returned"
        DAILY_REPORT = "daily_report", "daily_report"

    class Status(models.TextChoices):
        PENDING = "pending", "pending"
        SENDING = "sending", "sending"
        SENT = "sent", "sent"
        SKIPPED = "skipped", "skipped"
        FAILED = "failed", "failed"

    dedupe_key = models.CharField(max_length=120, unique=True, editable=False)
    kind = models.CharField(max_length=32, choices=Kind.choices, editable=False)
    order = models.ForeignKey(
        Order,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="operator_events",
        editable=False,
    )
    order_item = models.ForeignKey(
        OrderItem,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="operator_events",
        editable=False,
    )
    occurrence_id = models.BigIntegerField(null=True, blank=True, editable=False)
    event_at = models.DateTimeField(default=timezone.now, editable=False)
    report_day = models.DateField(null=True, blank=True, editable=False)
    payload = models.JSONField(default=dict, blank=True, editable=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, null=True, blank=True)
    attempt_token = models.CharField(max_length=32, blank=True, default="")
    lease_until = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=120, blank=True, default="")
    # Sends that may have arrived although no answer came.
    unsure_sends = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [
            models.Index(fields=["status", "next_attempt_at"], name="op_event_status_due_idx"),
            models.Index(fields=["status", "lease_until"], name="op_event_status_lease_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(
                    kind__in=[
                        "order_placed",
                        "payment_confirmed",
                        "payment_undone",
                        "customer_input_received",
                        "delivery_completed",
                        "customer_claim",
                        "item_cancelled",
                        "unpaid_cancelled",
                        "item_refunded",
                        "refund_returned",
                        "daily_report",
                    ]
                ),
                name="operator_event_kind_valid",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["pending", "sending", "sent", "skipped", "failed"]),
                name="operator_event_status_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind}:{self.dedupe_key}"
