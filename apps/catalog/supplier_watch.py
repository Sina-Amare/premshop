"""Monitored Plan supply links, operator price approval, and durable alert delivery.

Global lock order across all catalog and supplier services:
  1. SupplierSettings (id=1)
  2. SupplierSnapshot (pk asc, FOR NO KEY UPDATE so alert FK key-share locks never deadlock)
  3. SupplierRefreshJob (pk asc)
  4. Product (pk asc)
  5. Plan (pk asc)
  6. PlanWatchState (plan_id asc)
  7. PlanSupplierLink (pk asc)

Every service acquires only the subset it needs in strictly ascending order so
price approvals, refreshes, FX edits, link edits, and checkout cannot deadlock.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import pricing, supplier_feed
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSettings,
    SupplierSnapshot,
)
from apps.core import formatting, telegram

logger = logging.getLogger(__name__)

APPROVAL_TOKEN_SALT = "catalog.supplier_price_approval"  # noqa: S105  # nosec B105
APPROVAL_TOKEN_MAX_AGE_SECONDS = 1800
ALERT_LEASE_SECONDS = 30
ALERT_MAX_AUTO_ATTEMPTS = 6
ALERT_BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)
CONSECUTIVE_FAILURE_ALERT_THRESHOLD = 2
MIN_WATCH_INTERVAL_MINUTES = 5
MAX_WATCH_INTERVAL_MINUTES = 120
MIN_ALERT_THRESHOLD_PERCENT = 1
MAX_ALERT_THRESHOLD_PERCENT = 50
RESEND_PREFIX_HTML = "<b>ارسال مجدد (تأیید ارسال قبلی دریافت نشد)</b>"
_EMPTY_ATTEMPT = ""

CATALOG_FAILURE_CODES = frozenset(
    {
        "not_configured",
        "auth_failed",
        "rate_limited",
        "timeout",
        "redirect_refused",
        "upstream_error",
        "incomplete_feed",
        "empty_feed",
        "suspicious_drop",
        "secret_echoed",
        "invalid_payload",
        "worker_interrupted",
        "invalid_config",
    }
)

USABILITY_REASON_LABELS: dict[str, Any] = {
    "catalog_unverified": _("آخرین به‌روزرسانی تأمین‌کننده ناموفق بوده است."),
    "catalog_stale": _("فهرست تأمین‌کننده قدیمی شده است."),
    "catalog_never_fetched": _("فهرست این تأمین‌کننده هنوز دریافت نشده است."),
    "offer_inactive": _("این پیشنهاد از فهرست تأمین‌کننده حذف شده است."),
    "confirmed_oos": _("تأمین‌کننده این پیشنهاد را ناموجود اعلام کرده است."),
    "inferred_oos": _("پیشنهاد در آخرین فهرست موجودی تأمین‌کننده دیده نشد."),
    "stock_unknown": _("وضعیت موجودی این پیشنهاد مشخص نیست."),
    "manual_not_opted_in": _("پیشنهاد دستی است و به‌عنوان موجودی آماده تأیید نشده است."),
    "incompatible_min_quantity": _(
        "حداقل سفارش تأمین‌کننده بیشتر از ۱ است و سفارش تکی مشتری را پوشش نمی‌دهد."
    ),
    "incompatible_max_quantity": _("بیشترین سفارش تأمین‌کننده از حداکثر خرید این پلن کمتر است."),
    "insufficient_quantity": _("موجودی تأمین‌کننده از حداکثر خرید این پلن کمتر است."),
    "unverified": _("هنوز تأیید نکرده‌اید که این پیشنهاد با شرایط پلن یکی است."),
    "offer_drifted": _("مشخصات پیشنهاد تأمین‌کننده پس از تأیید تغییر کرده است."),
    "promise_drifted": _("شرایط محصول یا پلن فروشگاه پس از تأیید تغییر کرده است."),
    "incompatible_delivery": _("نوع تحویل یا اطلاعات موردنیاز این پیشنهاد با پلن یکی نیست."),
}


class WatchServiceError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        self.message = message or code
        super().__init__(self.message)


class StaleApprovalError(WatchServiceError):
    pass


class ApprovalValidationError(WatchServiceError):
    pass


@dataclass(frozen=True)
class OfferReading:
    state: str
    freshness: str
    error_code: str
    fetched_at: datetime | None
    age_minutes: int | None
    available: int | None
    has_wallet_warning: bool
    wallet_error_code: str


@dataclass(frozen=True)
class OfferComparison:
    rows: tuple[dict[str, str], ...]
    hard_issues: tuple[tuple[str, str], ...]
    warnings: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class LinkUsability:
    link: PlanSupplierLink
    item: SupplierItem
    supplier: SupplierSnapshot
    reading: OfferReading
    comparison: OfferComparison
    usable: bool
    reasons: tuple[str, ...]
    verification_status: str
    current_offer_fingerprint: str
    current_promise_fingerprint: str


@dataclass(frozen=True)
class LinkState:
    """What a link says about itself, in the same words and tone on every page."""

    key: str
    label: Any
    tone: str

    @property
    def can_be_confirmed(self) -> bool:
        """Whether confirming the comparison is the next step for this link."""
        return self.key in {"unverified", "drifted"}

    @property
    def needs_another_offer(self) -> bool:
        """Whether this offer cannot serve the plan at all, so confirming it is refused."""
        return self.key in {"mismatch", "removed"}


@dataclass(frozen=True)
class ListFreshness:
    """How many suppliers' lists are not up to date, and the page that shows only those."""

    total: int
    failed: int
    stale: int

    @property
    def behind(self) -> int:
        return self.failed + self.stale

    @property
    def url(self) -> str:
        """The suppliers' page on the tab that holds what was counted, or whole for both kinds."""
        tab = ""
        if self.failed and not self.stale:
            tab = "?status=attention"
        elif self.stale and not self.failed:
            tab = "?status=stale"
        return f"{reverse('admin:catalog_product_supplier')}{tab}"


@dataclass(frozen=True)
class CostEstimate:
    """Cost and profit from an offer that is not ready: said beside its reason, never alone."""

    cost: int
    margin: int
    # False when the list itself is old: then the figure is the last one known, not today's.
    is_current: bool


@dataclass(frozen=True)
class PlanSupplySummary:
    plan: Plan
    supply_state: str
    link_evals: tuple[LinkUsability, ...]
    primary_eval: LinkUsability | None
    ready_backups: tuple[LinkUsability, ...]
    margin_driving_eval: LinkUsability | None
    blocking_summary: str


@dataclass(frozen=True)
class SingleUnitCodeResult:
    code: str
    kind: str
    value: Decimal
    scope: str
    discount_amount: Decimal
    net_price: Decimal
    zero_total_refused: bool
    below_cost: bool
    loss_amount: Decimal


@dataclass(frozen=True)
class CartDependentCodeWarning:
    code: str
    kind: str
    value: Decimal
    scope: str
    min_order_amount: Decimal | None = None
    reason: str = "min_order_amount"


@dataclass(frozen=True)
class PlanMarginSummary:
    pre_code_price: Decimal
    sale_price: Decimal
    promo_price: Decimal | None
    promo_active: bool
    promo_scheduled: bool
    estimated_cost: int | None
    margin_toman: int | None
    margin_state: str
    driving_link_id: int | None
    driving_role: str
    scheduled_promo_below_cost: bool
    single_unit_codes: tuple[SingleUnitCodeResult, ...]
    cart_dependent_warnings: tuple[CartDependentCodeWarning, ...]


@dataclass(frozen=True)
class ApprovalResult:
    plan: Plan
    old_cost_price: Decimal
    old_sale_price: Decimal
    old_promo_price: Decimal | None
    estimated_cost: int


def watch_stale_after(interval_minutes: int) -> timedelta:
    """The strict limit: a price is approved, and a missed automatic check noticed, by this one.

    What a page says about a list follows `list_status` and its six hours instead.
    """
    return timedelta(minutes=max(45, int(interval_minutes) * 3))


def list_status(supplier: SupplierSnapshot, *, now: datetime | None = None) -> str:
    """The panel's one answer to «is this supplier's list up to date».

    ``manual``: entered by hand, so there is no list that could grow old. ``attention``: the
    last refresh failed, or there never was one. ``stale``: older than six hours. ``fresh``.
    The keys are those of the suppliers' own tabs, so a count can link to what it counted.
    """
    if not supplier_feed.is_api_configured_for(supplier.key):
        return "manual"
    freshness = supplier_feed.supplier_freshness_state(supplier, now=now)
    return "attention" if freshness in {"never", "unverified"} else freshness


def count_list_freshness(
    suppliers: Iterable[SupplierSnapshot] | None = None, *, now: datetime | None = None
) -> ListFreshness:
    """The suppliers whose list is not up to date, counted the same on every page."""
    ref = now or timezone.now()
    if suppliers is None:
        # The rows also hold the last raw answer and the logo, which a count never reads.
        suppliers = SupplierSnapshot.objects.only("id", "key", "fetched_at", "last_error_code")
    found = [list_status(supplier, now=ref) for supplier in suppliers]
    return ListFreshness(
        total=sum(status != "manual" for status in found),
        failed=found.count("attention"),
        stale=found.count("stale"),
    )


def get_watch_settings() -> SupplierSettings:
    row = SupplierSettings.objects.filter(id=1).first()
    if row is not None:
        return row
    with transaction.atomic():
        return supplier_feed._get_or_create_locked_settings()


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_offer_fingerprint(item: SupplierItem) -> str:
    """Hash fulfillment-critical supplier offer fields (excludes price and stock)."""
    payload = {
        "name": item.name,
        "description": item.description,
        "product_type": item.product_type,
        "access_type": item.access_type,
        "duration_days": item.duration_days,
        "duration_label": item.duration_label,
        "warranty_bucket": item.warranty_bucket,
        "warranty_min_days": item.warranty_min_days,
        "warranty_summary": item.warranty_summary,
        "structured_warranty_days": item.structured_warranty_days,
        "purchase_requirements": item.purchase_requirements or {},
        "region": item.region,
        "min_quantity": item.min_quantity,
        "max_quantity": item.max_quantity,
        "price_currency": item.price_currency,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_promise_fingerprint(plan: Plan) -> str:
    """Hash storefront fulfillment promises for a Plan and its Product.

    Iterates `.all()` on specs and sections so prefetched relations are honoured
    without issuing N+1 queries on list views.
    """
    product = plan.product
    specs = [
        [spec.title, spec.value]
        for spec in sorted(product.specs.all(), key=lambda s: (s.sort_order, s.pk or 0))
    ]
    promise_sections = [
        [sec.kind, sec.title, sec.body]
        for sec in sorted(product.sections.all(), key=lambda s: (s.sort_order, s.pk or 0))
        if sec.kind in {"includes", "before_buying", "after_payment"}
    ]
    payload = {
        "delivery_type": product.delivery_type,
        "warranty": product.warranty,
        "delivery_hours": product.delivery_hours,
        "renewable": product.renewable,
        "delivery_note": product.delivery_note,
        "usage_notes": product.usage_notes,
        "refund_note": product.refund_note,
        "plan_title": plan.title,
        "duration_days": plan.duration_days,
        "input_type": plan.input_type,
        "telegram_required": plan.telegram_required,
        "customer_input_label": plan.customer_input_label,
        "max_quantity": plan.max_quantity,
        "specs": specs,
        "promise_sections": promise_sections,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _offer_requires_customer_account(item: SupplierItem) -> bool:
    reqs = item.purchase_requirements if isinstance(item.purchase_requirements, dict) else {}
    return bool(reqs.get("customer_email") or reqs.get("customer_accounts")) or (
        item.product_type in {"upgrade_account", "slot"}
    )


def compare_plan_and_offer(plan: Plan, item: SupplierItem) -> OfferComparison:
    """Compare Plan customer promises against SupplierItem fulfillment facts."""
    product = plan.product
    hard_issues: list[tuple[str, str]] = []
    warnings: list[tuple[str, str]] = []

    if not item.is_active:
        hard_issues.append(("offer_inactive", str(USABILITY_REASON_LABELS["offer_inactive"])))

    if item.min_quantity != 1:
        hard_issues.append(
            (
                "incompatible_min_quantity",
                str(USABILITY_REASON_LABELS["incompatible_min_quantity"]),
            )
        )
    if item.max_quantity is not None and item.max_quantity < plan.max_quantity:
        hard_issues.append(
            (
                "incompatible_max_quantity",
                str(USABILITY_REASON_LABELS["incompatible_max_quantity"]),
            )
        )

    requires_customer_account = _offer_requires_customer_account(item)
    if (
        product.delivery_type == Product.DeliveryType.READY_ACCOUNT
        and plan.input_type == Plan.InputType.NONE
        and requires_customer_account
    ):
        hard_issues.append(
            ("incompatible_delivery", str(USABILITY_REASON_LABELS["incompatible_delivery"]))
        )
    elif (
        product.delivery_type == Product.DeliveryType.ON_CUSTOMER_ACCOUNT
        and not requires_customer_account
        and (item.product_type == "account" or item.access_type == "ready_account")
    ):
        hard_issues.append(
            (
                "incompatible_delivery",
                gettext(
                    "محصول روی اکانت شخصی فعال می‌شود ولی پیشنهاد تأمین‌کننده اکانت آماده است."
                ),
            )
        )

    # Duration comparison
    if plan.duration_days and item.duration_days:
        if abs(plan.duration_days - item.duration_days) > 3:
            warnings.append(
                (
                    "duration_mismatch",
                    gettext("مدت پلن با مدت ثبت‌شده در پیشنهاد تأمین‌کننده یکسان نیست."),
                )
            )

    # Warranty comparison
    promised_days = Product.Warranty.fixed_days(product.warranty)
    if product.warranty == Product.Warranty.FULL_PERIOD and plan.duration_days:
        promised_days = plan.duration_days
    if promised_days > 0:
        if item.warranty_bucket in {"none", "short"}:
            warnings.append(
                (
                    "warranty_shorter",
                    gettext("گارانتی پیشنهاد تأمین‌کننده از وعده‌ی گارانتی این محصول کمتر است."),
                )
            )
        elif item.warranty_min_days is not None and item.warranty_min_days < promised_days:
            warnings.append(
                (
                    "warranty_shorter",
                    gettext("حداقل روز گارانتی تأمین‌کننده کمتر از وعده‌ی محصول است."),
                )
            )
        elif item.warranty_bucket in {"conditional", "unknown"}:
            warnings.append(
                (
                    "warranty_conditional",
                    gettext(
                        "گارانتی تأمین‌کننده مشروط یا نامشخص است؛ متن توضیحات را کامل بخوانید."
                    ),
                )
            )

    offer_type_label = supplier_feed.product_type_label(item.product_type) or gettext("نامشخص")
    if item.access_type and item.access_type in supplier_feed.ACCESS_TYPE_LABELS:
        access_label = str(supplier_feed.ACCESS_TYPE_LABELS[item.access_type])
        if access_label != offer_type_label:
            offer_type_label = f"{offer_type_label} · {access_label}"
    plan_duration = (
        f"{formatting.to_panel_digits(plan.duration_days)} {gettext('روز')}"
        if plan.duration_days
        else gettext("بدون تاریخ پایان")
    )
    offer_duration = supplier_feed._format_duration_human(
        item.duration_days, item.duration_label
    ) or gettext("نامشخص")
    offer_warranty = str(
        supplier_feed.WARRANTY_LABELS.get(item.warranty_bucket, item.warranty_bucket)
    )
    if item.warranty_summary:
        # On its own line and isolated: the supplier's Latin text would mix with ours.
        offer_warranty = f"{offer_warranty}\n\u2068{item.warranty_summary}\u2069"
    offer_qty_text = f"{gettext('حداقل')} {formatting.to_panel_digits(item.min_quantity)}"
    if item.max_quantity is not None:
        offer_qty_text = f"{offer_qty_text} · {gettext('حداکثر')} {formatting.to_panel_digits(item.max_quantity)}"

    rows = (
        {
            "label": gettext("نوع تحویل و اطلاعات"),
            "plan": (
                f"{product.get_delivery_type_display()} · {plan.get_input_type_display()}"
                + (f" ({gettext('نیاز به تلگرام')})" if plan.telegram_required else "")
            ),
            "offer": offer_type_label,
        },
        {
            "label": gettext("مدت اعتبار"),
            "plan": plan_duration,
            "offer": offer_duration,
        },
        {
            "label": gettext("گارانتی"),
            "plan": (
                f"{product.get_warranty_display()}"
                + (f" · {product.refund_note}" if product.refund_note else "")
            ),
            "offer": offer_warranty,
        },
        {
            "label": gettext("تعداد در هر سفارش"),
            "plan": f"{gettext('حداکثر')} {formatting.to_panel_digits(plan.max_quantity)}",
            "offer": offer_qty_text,
        },
    )
    return OfferComparison(rows=rows, hard_issues=tuple(hard_issues), warnings=tuple(warnings))


def classify_offer_reading(
    item: SupplierItem,
    supplier: SupplierSnapshot,
    *,
    watch_interval_minutes: int | None = None,
    now: datetime | None = None,
    ignore_staleness: bool = False,
) -> OfferReading:
    """Classify one linked offer into five distinct reading states.

    Without an interval a list is old after the six hours every page goes by. The price
    approval and the automatic check pass theirs, which is stricter.
    Wallet-only failures (`wallet_error_code`) never degrade catalog freshness.
    """
    ref = now or timezone.now()
    stale_window = (
        supplier_feed.STALE_AFTER
        if watch_interval_minutes is None
        else watch_stale_after(watch_interval_minutes)
    )
    has_wallet_warning = bool(supplier.wallet_error_code)
    age_minutes = (
        max(0, int((ref - supplier.fetched_at).total_seconds() // 60))
        if supplier.fetched_at is not None
        else None
    )

    if supplier.fetched_at is None:
        return OfferReading(
            state="unknown",
            freshness="never",
            error_code=supplier.last_error_code,
            fetched_at=None,
            age_minutes=None,
            available=item.available,
            has_wallet_warning=has_wallet_warning,
            wallet_error_code=supplier.wallet_error_code,
        )
    if supplier.last_error_code:
        return OfferReading(
            state="unknown",
            freshness="unverified",
            error_code=supplier.last_error_code,
            fetched_at=supplier.fetched_at,
            age_minutes=age_minutes,
            available=item.available,
            has_wallet_warning=has_wallet_warning,
            wallet_error_code=supplier.wallet_error_code,
        )
    if not ignore_staleness and (ref - supplier.fetched_at) > stale_window:
        return OfferReading(
            state="unknown",
            freshness="stale",
            error_code="",
            fetched_at=supplier.fetched_at,
            age_minutes=age_minutes,
            available=item.available,
            has_wallet_warning=has_wallet_warning,
            wallet_error_code=supplier.wallet_error_code,
        )

    # Catalog is fresh: evaluate item-level stock reading.
    if not item.is_active:
        state = (
            "inferred_oos"
            if supplier.catalog_mode == SupplierSnapshot.CatalogMode.IN_STOCK_ONLY
            else "confirmed_oos"
        )
    elif item.stock_status == "in_stock" and item.available is not None and item.available >= 1:
        state = "fresh_in_stock"
    elif item.stock_status == "manual":
        state = "fresh_manual"
    elif item.stock_status == "out_of_stock":
        state = "inferred_oos" if item.stock_inferred_oos else "confirmed_oos"
    else:
        state = "unknown"

    return OfferReading(
        state=state,
        freshness="fresh",
        error_code="",
        fetched_at=supplier.fetched_at,
        age_minutes=age_minutes,
        available=item.available,
        has_wallet_warning=has_wallet_warning,
        wallet_error_code=supplier.wallet_error_code,
    )


def evaluate_link_usability(
    link: PlanSupplierLink,
    plan: Plan,
    *,
    watch_interval_minutes: int | None = None,
    now: datetime | None = None,
    ignore_staleness: bool = False,
) -> LinkUsability:
    """Apply one uniform usability rule to both primary and backup links."""
    ref = now or timezone.now()
    item = link.supplier_item
    supplier = item.supplier
    reading = classify_offer_reading(
        item,
        supplier,
        watch_interval_minutes=watch_interval_minutes,
        now=ref,
        ignore_staleness=ignore_staleness,
    )
    comparison = compare_plan_and_offer(plan, item)
    current_offer_fp = compute_offer_fingerprint(item)
    current_promise_fp = compute_promise_fingerprint(plan)

    reasons: list[str] = []
    if reading.freshness == "never":
        reasons.append("catalog_never_fetched")
    elif reading.freshness == "unverified":
        reasons.append("catalog_unverified")
    elif reading.freshness == "stale":
        reasons.append("catalog_stale")

    if not item.is_active:
        reasons.append("offer_inactive")
    elif reading.state == "confirmed_oos":
        reasons.append("confirmed_oos")
    elif reading.state == "inferred_oos":
        reasons.append("inferred_oos")
    elif reading.state == "unknown" and reading.freshness == "fresh":
        reasons.append("stock_unknown")
    elif reading.state == "fresh_manual" and not link.allow_manual_as_ready:
        reasons.append("manual_not_opted_in")
    elif reading.state == "fresh_in_stock" and (item.available or 0) < max(1, plan.max_quantity):
        reasons.append("insufficient_quantity")

    for issue_code, _msg in comparison.hard_issues:
        if issue_code not in reasons:
            reasons.append(issue_code)

    if link.verified_at is None:
        verification_status = "unverified"
        reasons.append("unverified")
    elif link.verified_offer_fingerprint != current_offer_fp:
        verification_status = "offer_drifted"
        reasons.append("offer_drifted")
    elif link.verified_promise_fingerprint != current_promise_fp:
        verification_status = "promise_drifted"
        reasons.append("promise_drifted")
    else:
        verification_status = "verified"

    return LinkUsability(
        link=link,
        item=item,
        supplier=supplier,
        reading=reading,
        comparison=comparison,
        usable=len(reasons) == 0,
        reasons=tuple(reasons),
        verification_status=verification_status,
        current_offer_fingerprint=current_offer_fp,
        current_promise_fingerprint=current_promise_fp,
    )


NO_SUPPLIER = LinkState("none", _("بدون تأمین‌کننده"), "attention")
BACKUP_READY = LinkState("backup_ready", _("جایگزین آماده"), "attention")
MISMATCH_CODES = frozenset(
    {"incompatible_min_quantity", "incompatible_max_quantity", "incompatible_delivery"}
)
# Why a confirmed offer cannot be bought now, short enough for a pill.
_BLOCKED_LABELS: dict[str, tuple[Any, str]] = {
    "confirmed_oos": (_("ناموجود"), "problem"),
    "inferred_oos": (_("احتمالاً ناموجود"), "problem"),
    "insufficient_quantity": (_("موجودی کمتر از سقف خرید پلن"), "problem"),
    "stock_unknown": (_("موجودی نامشخص"), "attention"),
    "manual_not_opted_in": (_("تحویل دستی پذیرفته نشده"), "attention"),
}


def link_state(ev: LinkUsability) -> LinkState:
    """The one state of a link between an offer and a plan, for every page that names it.

    What cannot be confirmed comes first: asking for a confirmation that the page then refuses
    sends the operator in a circle. A list that is only old comes last, since a refresh and
    nothing else settles it.
    """
    if MISMATCH_CODES.intersection(ev.reasons):
        return LinkState("mismatch", _("با پلن هم‌خوان نیست"), "problem")
    if "offer_inactive" in ev.reasons:
        return LinkState("removed", _("حذف‌شده از تأمین‌کننده"), "problem")
    if ev.verification_status == "unverified":
        return LinkState("unverified", _("در انتظار تأیید"), "attention")
    if ev.verification_status != "verified":
        return LinkState("drifted", _("نیاز به تأیید دوباره"), "attention")
    for code, (label, tone) in _BLOCKED_LABELS.items():
        if code in ev.reasons:
            return LinkState("blocked", label, tone)
    if ev.reasons:
        return LinkState("old_list", _("تأییدشده، فهرست قدیمی است"), "attention")
    return LinkState("ready", _("آماده"), "done")


def profit_basis(ev: LinkUsability) -> str:
    """What a profit over this offer's price is worth, for every page that shows one: "counted",
    an "estimate" while only a confirmation or a refresh is missing, or "none" where the offer
    cannot supply the plan."""
    key = link_state(ev).key
    if key == "ready":
        return "counted"
    # An unconfirmed offer keeps the state «در انتظار تأیید» even when it is out of stock.
    is_out_of_stock = {"confirmed_oos", "inferred_oos"}.intersection(ev.reasons)
    if key in {"unverified", "drifted", "old_list"} and not is_out_of_stock:
        return "estimate"
    return "none"


def plan_state(supply: PlanSupplySummary) -> LinkState:
    """The state of a plan's supply: its main supplier's, unless a backup can step in."""
    if supply.primary_eval is None:
        return NO_SUPPLIER
    if not supply.primary_eval.usable and supply.ready_backups:
        return BACKUP_READY
    return link_state(supply.primary_eval)


def evaluate_plan_supply(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    watch_interval_minutes: int | None = None,
    now: datetime | None = None,
    ignore_staleness: bool = False,
) -> PlanSupplySummary:
    ref = now or timezone.now()
    ordered = sorted(links, key=lambda lnk: (lnk.priority, lnk.pk or 0))
    evals = tuple(
        evaluate_link_usability(
            lnk,
            plan,
            watch_interval_minutes=watch_interval_minutes,
            now=ref,
            ignore_staleness=ignore_staleness,
        )
        for lnk in ordered
    )
    primary_eval = evals[0] if evals else None
    backup_evals = evals[1:] if len(evals) > 1 else ()
    ready_backups = tuple(ev for ev in backup_evals if ev.usable)

    if primary_eval is None:
        return PlanSupplySummary(
            plan=plan,
            supply_state=PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP,
            link_evals=(),
            primary_eval=None,
            ready_backups=(),
            margin_driving_eval=None,
            blocking_summary=gettext("هنوز هیچ تأمین‌کننده‌ای به این پلن متصل نشده است."),
        )

    if primary_eval.usable:
        return PlanSupplySummary(
            plan=plan,
            supply_state=PlanWatchState.SupplyState.PRIMARY_USABLE,
            link_evals=evals,
            primary_eval=primary_eval,
            ready_backups=ready_backups,
            margin_driving_eval=primary_eval,
            blocking_summary="",
        )

    primary_reason = str(
        USABILITY_REASON_LABELS.get(primary_eval.reasons[0], primary_eval.reasons[0])
        if primary_eval.reasons
        else ""
    )

    if ready_backups:
        return PlanSupplySummary(
            plan=plan,
            supply_state=PlanWatchState.SupplyState.PRIMARY_UNUSABLE_BACKUP_READY,
            link_evals=evals,
            primary_eval=primary_eval,
            ready_backups=ready_backups,
            margin_driving_eval=ready_backups[0],
            blocking_summary=primary_reason,
        )

    oos_states = {"confirmed_oos", "inferred_oos"}
    all_oos = primary_eval.reading.state in oos_states and all(
        ev.reading.state in oos_states for ev in backup_evals
    )
    if all_oos:
        return PlanSupplySummary(
            plan=plan,
            supply_state=PlanWatchState.SupplyState.ALL_SUPPLY_OOS,
            link_evals=evals,
            primary_eval=primary_eval,
            ready_backups=(),
            margin_driving_eval=None,
            blocking_summary=gettext("تأمین‌کننده‌ی اصلی و جایگزین‌ها موجودی ندارند."),
        )

    return PlanSupplySummary(
        plan=plan,
        supply_state=PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP,
        link_evals=evals,
        primary_eval=primary_eval,
        ready_backups=(),
        margin_driving_eval=None,
        blocking_summary=primary_reason,
    )


def evaluate_discount_risks(
    plan: Plan,
    *,
    pre_code_price: Decimal,
    estimated_cost: int | None,
    at: datetime,
    active_codes: Sequence[Any] | None = None,
) -> tuple[tuple[SingleUnitCodeResult, ...], tuple[CartDependentCodeWarning, ...]]:
    """Evaluate active eligible DiscountCodes using checkout's exact rules.

    Computes an exact post-code net price ONLY for a concrete 1-unit cart
    meeting `min_order_amount`. Cart-dependent codes (`min_order_amount >
    pre_code_price`) are reported as warnings without guessing multi-cart totals.
    """
    from apps.orders.models import DiscountCode

    if active_codes is None:
        codes: Sequence[Any] = list(
            DiscountCode.objects.filter(is_active=True)
            .filter(Q(valid_from__isnull=True) | Q(valid_from__lte=at))
            .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
            .filter(Q(max_uses__isnull=True) | Q(used_count__lt=F("max_uses")))
            .filter(Q(scope=DiscountCode.Scope.ALL) | Q(products=plan.product_id))
            .distinct()
            .order_by("code")
        )
    else:
        codes = [
            code
            for code in active_codes
            if code.scope == DiscountCode.Scope.ALL
            or any(p.pk == plan.product_id for p in code.products.all())
        ]

    single_unit: list[SingleUnitCodeResult] = []
    cart_dependent: list[CartDependentCodeWarning] = []
    cost_dec = Decimal(estimated_cost) if estimated_cost is not None else None

    for code in codes:
        if code.min_order_amount is not None and pre_code_price < code.min_order_amount:
            cart_dependent.append(
                CartDependentCodeWarning(
                    code=code.code,
                    kind=code.kind,
                    value=code.value,
                    scope=code.scope,
                    min_order_amount=code.min_order_amount,
                )
            )
            continue
        # Concrete 1-unit cart: whole-cart subtotal == eligible == pre_code_price.
        if code.kind == DiscountCode.Kind.PERCENT:
            raw_discount = (pre_code_price * code.value / Decimal(100)).quantize(
                Decimal(1), rounding=ROUND_HALF_UP
            )
        else:
            raw_discount = code.value
        discount = min(raw_discount, pre_code_price)
        net_price = pre_code_price - discount
        zero_refused = net_price == 0
        below_cost = not zero_refused and cost_dec is not None and net_price < cost_dec
        loss = (cost_dec - net_price) if (below_cost and cost_dec is not None) else Decimal(0)
        single_unit.append(
            SingleUnitCodeResult(
                code=code.code,
                kind=code.kind,
                value=code.value,
                scope=code.scope,
                discount_amount=discount,
                net_price=net_price,
                zero_total_refused=zero_refused,
                below_cost=below_cost,
                loss_amount=loss,
            )
        )
        # A code that zeroes out a 1-unit order is refused standalone (total == 0), but in
        # a mixed cart with another item whose total > 0 checkout accepts it and this line's
        # payable share can drop to 0 (or below cost), except for a 100% ALL-products code.
        if zero_refused and not (
            code.scope == DiscountCode.Scope.ALL
            and code.kind == DiscountCode.Kind.PERCENT
            and code.value >= Decimal(100)
        ):
            cart_dependent.append(
                CartDependentCodeWarning(
                    code=code.code,
                    kind=code.kind,
                    value=code.value,
                    scope=code.scope,
                    min_order_amount=code.min_order_amount,
                    reason="zero_line_in_mixed_cart",
                )
            )

    return tuple(single_unit), tuple(cart_dependent)


def evaluate_plan_margin(
    plan: Plan,
    driving_eval: LinkUsability | None,
    *,
    usdt_rate_toman: int | None,
    at: datetime | None = None,
    active_codes: Sequence[Any] | None = None,
) -> PlanMarginSummary:
    ref = at or timezone.now()
    pre_code = pricing.effective_price(plan, at=ref)
    promo_active = plan.promo_price is not None and plan.promo_window_open_at(ref)
    promo_scheduled = (
        plan.promo_price is not None
        and plan.promo_starts_at is not None
        and plan.promo_starts_at > ref
    )

    estimated_cost: int | None = None
    driving_link_id: int | None = None
    driving_role = "none"
    if driving_eval is not None and driving_eval.usable:
        driving_link_id = driving_eval.link.pk
        driving_role = "primary" if driving_eval.link.priority == 1 else "backup"
        usd_price = driving_eval.item.usd_equivalent_price
        if usd_price is not None and usdt_rate_toman is not None:
            estimated_cost = supplier_feed.estimate_toman(str(usd_price), usdt_rate_toman)

    if estimated_cost is None:
        margin_toman: int | None = None
        margin_state = PlanWatchState.MarginState.UNKNOWN
    else:
        margin_toman = int(pre_code) - estimated_cost
        margin_state = (
            PlanWatchState.MarginState.BELOW_COST_PRE_CODE
            if margin_toman < 0
            else PlanWatchState.MarginState.HEALTHY
        )

    scheduled_promo_below_cost = (
        promo_scheduled
        and estimated_cost is not None
        and plan.promo_price is not None
        and int(plan.promo_price) < estimated_cost
    )
    single_unit_codes, cart_dependent = evaluate_discount_risks(
        plan,
        pre_code_price=pre_code,
        estimated_cost=estimated_cost,
        at=ref,
        active_codes=active_codes,
    )
    return PlanMarginSummary(
        pre_code_price=pre_code,
        sale_price=plan.sale_price,
        promo_price=plan.promo_price,
        promo_active=promo_active,
        promo_scheduled=promo_scheduled,
        estimated_cost=estimated_cost,
        margin_toman=margin_toman,
        margin_state=margin_state,
        driving_link_id=driving_link_id,
        driving_role=driving_role,
        scheduled_promo_below_cost=scheduled_promo_below_cost,
        single_unit_codes=single_unit_codes,
        cart_dependent_warnings=cart_dependent,
    )


def estimate_before_ready(
    plan: Plan,
    supply: PlanSupplySummary,
    *,
    usdt_rate_toman: int | None,
    at: datetime | None = None,
) -> CostEstimate | None:
    """What the main supplier's price would leave, while only a confirmation or a refresh of
    its list is missing. An offer that does not fit or is out of stock has nothing to estimate.

    Alerts and the price approval never read this figure.
    """
    ev = supply.primary_eval
    if ev is None or usdt_rate_toman is None or supply.margin_driving_eval is not None:
        return None
    if ev.item.usd_equivalent_price is None or profit_basis(ev) != "estimate":
        return None
    cost = supplier_feed.estimate_toman(str(ev.item.usd_equivalent_price), usdt_rate_toman)
    if cost is None:
        return None
    price = pricing.effective_price(plan, at=at or timezone.now())
    return CostEstimate(
        cost=cost, margin=int(price) - cost, is_current=ev.reading.freshness == "fresh"
    )


def highest_counted_cost(
    chosen: LinkUsability | None,
    *summaries: PlanSupplySummary,
    usdt_rate_toman: int | None,
) -> tuple[LinkUsability, int] | None:
    """The highest cost a price based on ``chosen`` is weighed against, and whose cost it is.

    A price form may stand on a backup while a page or an alert counts with another supplier:
    the main one, whose list is too old only for the approval, or the first ready backup.
    """
    found: list[tuple[LinkUsability, int]] = []
    for ev in (chosen, *(summary.margin_driving_eval for summary in summaries)):
        if ev is None or ev.item.usd_equivalent_price is None or usdt_rate_toman is None:
            continue
        cost = supplier_feed.estimate_toman(str(ev.item.usd_equivalent_price), usdt_rate_toman)
        if cost is not None:
            found.append((ev, cost))
    return max(found, key=lambda pair: pair[1], default=None)


def _plan_review_url(plan_id: int) -> str:
    path = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_id})
    return settings.SITE_URL.rstrip("/") + path


def _watch_overview_url() -> str:
    path = reverse("admin:catalog_product_supplier_watch")
    return settings.SITE_URL.rstrip("/") + path


def _telegram_configured() -> bool:
    return bool(
        getattr(settings, "TELEGRAM_BOT_TOKEN", "")
        and getattr(settings, "OPERATOR_TELEGRAM_CHAT_ID", None) is not None
    )


def _schedule_alert_delivery() -> None:
    from apps.catalog import supplier_queue

    try:
        supplier_queue.deliver_supplier_alerts()
    except Exception:  # noqa: BLE001 — durable row stays in PostgreSQL for 1-min sweep
        logger.warning("Failed to trigger immediate supplier alert delivery", exc_info=False)


def _record_alert(
    *,
    dedupe_key: str,
    kind: str,
    severity: str,
    silent: bool,
    supplier: SupplierSnapshot,
    title: str,
    body_html: str,
    plan: Plan | None = None,
    link: PlanSupplierLink | None = None,
    refresh_job: SupplierRefreshJob | None = None,
    now: datetime,
) -> SupplierAlert | None:
    configured = _telegram_configured()
    defaults = {
        "kind": kind,
        "severity": severity,
        "silent": silent,
        "plan": plan,
        "link": link,
        "supplier": supplier,
        "refresh_job": refresh_job,
        "title": title[:220],
        "body_html": body_html,
        "status": SupplierAlert.Status.PENDING if configured else SupplierAlert.Status.SKIPPED,
        "next_attempt_at": now if configured else None,
        "last_error": "" if configured else "telegram_not_configured",
        "created_at": now,
    }
    try:
        with transaction.atomic():
            alert, created = SupplierAlert.objects.get_or_create(
                dedupe_key=dedupe_key[:180], defaults=defaults
            )
    except IntegrityError:
        return None
    if created and alert.status == SupplierAlert.Status.PENDING:
        transaction.on_commit(_schedule_alert_delivery)
    return alert if created else None


def _format_alert_body(
    *,
    headline: str,
    lines: Sequence[str],
    panel_url: str,
) -> str:
    escaped_lines = [f"<b>{html.escape(headline)}</b>"]
    escaped_lines.extend(html.escape(line) for line in lines if line)
    escaped_lines.append(f'<a href="{html.escape(panel_url, quote=True)}">بررسی در پنل</a>')
    return "\n".join(escaped_lines)


def _plan_is_monitored(plan: Plan) -> bool:
    return plan.product.status in (Product.Status.ACTIVE, Product.Status.UNAVAILABLE)


def _evaluate_plan_state_locked(
    *,
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    watch_state: PlanWatchState,
    settings_row: SupplierSettings,
    now: datetime,
    refresh_job: SupplierRefreshJob | None = None,
    emit_alerts: bool = True,
) -> int:
    """Evaluate Plan supply, margin, price moves, and drift under active locks."""
    # A missed automatic check is news after three of its own intervals. With the check off
    # nothing is missed, and a list is old when the panel's pages say so.
    interval = settings_row.watch_interval_minutes if settings_row.watch_enabled else None
    supply = evaluate_plan_supply(plan, links, watch_interval_minutes=interval, now=now)
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    margin = evaluate_plan_margin(
        plan, supply.margin_driving_eval, usdt_rate_toman=usdt_rate, at=now
    )

    created = 0
    monitored = emit_alerts and _plan_is_monitored(plan)
    panel_url = _plan_review_url(plan.pk)
    plan_label = f"{plan.product.name} · {plan.title}"

    # 1. Plan-level supply episode transitions (deduplicated across multiple suppliers).
    # While paused, age alone cannot start a supply episode, regardless of what triggered evaluation.
    aging_only_supply = False
    if (
        not settings_row.watch_enabled
        and supply.supply_state != watch_state.supply_state
        and any(ev.reading.freshness == "stale" for ev in supply.link_evals)
    ):
        non_stale_supply = evaluate_plan_supply(
            plan,
            links,
            watch_interval_minutes=interval,
            now=now,
            ignore_staleness=True,
        )
        aging_only_supply = non_stale_supply.supply_state == watch_state.supply_state

    if supply.supply_state != watch_state.supply_state and not aging_only_supply:
        prev_supply = watch_state.supply_state
        watch_state.supply_state = supply.supply_state
        watch_state.supply_episode_seq += 1
        if monitored and supply.primary_eval is not None:
            seq = watch_state.supply_episode_seq
            primary_sup = supply.primary_eval.supplier
            if supply.supply_state == PlanWatchState.SupplyState.PRIMARY_USABLE:
                if prev_supply != PlanWatchState.SupplyState.PRIMARY_USABLE:
                    title = f"بازگشت تأمین اصلی: {plan_label}"
                    body = _format_alert_body(
                        headline=title,
                        lines=[f"تأمین‌کننده: {primary_sup.label}"],
                        panel_url=panel_url,
                    )
                    created += (
                        _record_alert(
                            dedupe_key=f"plan:{plan.pk}:supply:ep{seq}:primary_usable",
                            kind=SupplierAlert.Kind.PRIMARY_RECOVERED,
                            severity=SupplierAlert.Severity.INFO,
                            silent=True,
                            supplier=primary_sup,
                            plan=plan,
                            link=supply.primary_eval.link,
                            refresh_job=refresh_job,
                            title=title,
                            body_html=body,
                            now=now,
                        )
                        is not None
                    )
            else:
                kind_map: dict[str, tuple[str, str]] = {
                    PlanWatchState.SupplyState.PRIMARY_UNUSABLE_BACKUP_READY: (
                        SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY,
                        f"اصلی غیرقابل‌استفاده (جایگزین آماده): {plan_label}",
                    ),
                    PlanWatchState.SupplyState.ALL_SUPPLY_OOS: (
                        SupplierAlert.Kind.ALL_SUPPLY_OOS,
                        f"همه‌ی تأمین‌کننده‌ها ناموجود: {plan_label}",
                    ),
                    PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP: (
                        SupplierAlert.Kind.NO_CONFIRMED_BACKUP,
                        f"بدون تأمین‌کننده‌ی آماده: {plan_label}",
                    ),
                }
                alert_kind, title = kind_map[supply.supply_state]
                detail_lines = [f"تأمین‌کننده‌ی اصلی: {primary_sup.label}"]
                if supply.blocking_summary:
                    detail_lines.append(f"علت: {supply.blocking_summary}")
                if supply.ready_backups:
                    b = supply.ready_backups[0]
                    detail_lines.append(
                        f"جایگزین آماده: {b.supplier.label} "
                        f"({supplier_feed.format_currency_amount(str(b.item.price_amount), b.item.price_currency)})"
                    )
                body = _format_alert_body(headline=title, lines=detail_lines, panel_url=panel_url)
                created += (
                    _record_alert(
                        dedupe_key=f"plan:{plan.pk}:supply:ep{seq}:{supply.supply_state}",
                        kind=alert_kind,
                        severity=SupplierAlert.Severity.URGENT,
                        silent=False,
                        supplier=primary_sup,
                        plan=plan,
                        link=supply.primary_eval.link,
                        refresh_job=refresh_job,
                        title=title,
                        body_html=body,
                        now=now,
                    )
                    is not None
                )

    # 2. Plan-level confirmed pre-code loss transitions (never from unusable/unknown quotes).
    if margin.margin_state != watch_state.margin_state:
        watch_state.margin_state = margin.margin_state
        watch_state.margin_episode_seq += 1
        if (
            monitored
            and margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
            and supply.margin_driving_eval is not None
            and margin.estimated_cost is not None
        ):
            seq = watch_state.margin_episode_seq
            drv = supply.margin_driving_eval
            loss = margin.estimated_cost - int(margin.pre_code_price)
            title = f"فروش زیر قیمت تأمین: {plan_label}"
            detail_lines = [
                f"منبع قیمت: {drv.supplier.label} ({'اصلی' if drv.link.priority == 1 else 'جایگزین'})",
                f"قیمت فعلی مشتری (پیش از کد تخفیف): {formatting.format_toman(margin.pre_code_price)}",
                f"قیمت لیست: {formatting.format_toman(plan.sale_price)}",
                f"قیمت تأمین تخمینی: {formatting.format_toman(margin.estimated_cost)}",
                f"ضرر در هر فروش: {formatting.format_toman(loss)}",
            ]
            body = _format_alert_body(headline=title, lines=detail_lines, panel_url=panel_url)
            created += (
                _record_alert(
                    dedupe_key=f"plan:{plan.pk}:margin:ep{seq}:below_cost_pre_code",
                    kind=SupplierAlert.Kind.BELOW_COST,
                    severity=SupplierAlert.Severity.URGENT,
                    silent=False,
                    supplier=drv.supplier,
                    plan=plan,
                    link=drv.link,
                    refresh_job=refresh_job,
                    title=title,
                    body_html=body,
                    now=now,
                )
                is not None
            )

    watch_state.save(
        update_fields=[
            "supply_state",
            "supply_episode_seq",
            "margin_state",
            "margin_episode_seq",
            "updated_at",
        ]
    )

    if not monitored:
        return created

    # 3. Verification drift alerts on any previously verified link.
    for ev in supply.link_evals:
        if ev.verification_status in {"offer_drifted", "promise_drifted"}:
            reason_text = (
                "مشخصات پیشنهاد تأمین‌کننده تغییر کرده است."
                if ev.verification_status == "offer_drifted"
                else "شرایط محصول یا پلن فروشگاه تغییر کرده است."
            )
            title = f"نیاز به تأیید دوباره: {plan_label}"
            body = _format_alert_body(
                headline=title,
                lines=[
                    f"تأمین‌کننده: {ev.supplier.label}",
                    f"پیشنهاد: {ev.item.name[:120]}",
                    reason_text,
                ],
                panel_url=panel_url,
            )
            created += (
                _record_alert(
                    dedupe_key=(
                        f"link:{ev.link.pk}:drift:"
                        f"{ev.current_offer_fingerprint[:12]}:{ev.current_promise_fingerprint[:12]}"
                    ),
                    kind=SupplierAlert.Kind.VERIFICATION_INVALIDATED,
                    severity=SupplierAlert.Severity.URGENT,
                    silent=False,
                    supplier=ev.supplier,
                    plan=plan,
                    link=ev.link,
                    refresh_job=refresh_job,
                    title=title,
                    body_html=body,
                    now=now,
                )
                is not None
            )

    # 4. Cumulative price-move alerts on the margin-driving usable link.
    price_driver = supply.margin_driving_eval
    if price_driver is not None and price_driver.usable:
        link = price_driver.link
        item = price_driver.item
        if (
            link.price_baseline_amount is not None
            and link.price_baseline_amount > 0
            and link.price_baseline_currency == item.price_currency
        ):
            pct = (
                (item.price_amount - link.price_baseline_amount)
                / link.price_baseline_amount
                * Decimal(100)
            )
            hike_threshold = Decimal(settings_row.price_alert_threshold_percent)
            drop_threshold = Decimal(settings_row.price_drop_alert_threshold_percent)
            baseline_epoch = int((link.price_baseline_at or now).timestamp())
            direction = ""
            if pct >= hike_threshold:
                direction = "hike"
            elif pct <= -drop_threshold:
                direction = "drop"
            if direction:
                old_disp = supplier_feed.format_currency_amount(
                    str(link.price_baseline_amount), link.price_baseline_currency
                )
                new_disp = supplier_feed.format_currency_amount(
                    str(item.price_amount), item.price_currency
                )
                pct_text = formatting.to_persian_digits(
                    f"{abs(pct).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}"
                )
                if direction == "hike":
                    title = f"افزایش قیمت تأمین‌کننده ({pct_text}٪): {plan_label}"
                    kind = SupplierAlert.Kind.PRICE_HIKE
                    severity = SupplierAlert.Severity.URGENT
                    silent = False
                else:
                    title = f"کاهش قیمت تأمین‌کننده ({pct_text}٪): {plan_label}"
                    kind = SupplierAlert.Kind.PRICE_DROP
                    severity = SupplierAlert.Severity.INFO
                    silent = True
                detail_lines = [
                    f"تأمین‌کننده: {price_driver.supplier.label}",
                    f"قیمت تأمین‌کننده: {old_disp} ← {new_disp}",
                ]
                if margin.estimated_cost is not None:
                    detail_lines.append(
                        f"قیمت تأمین تخمینی جدید: {formatting.format_toman(margin.estimated_cost)}"
                    )
                body = _format_alert_body(headline=title, lines=detail_lines, panel_url=panel_url)
                alert = _record_alert(
                    dedupe_key=(
                        f"link:{link.pk}:price:{baseline_epoch}:{direction}:{item.price_amount}"
                    ),
                    kind=kind,
                    severity=severity,
                    silent=silent,
                    supplier=price_driver.supplier,
                    plan=plan,
                    link=link,
                    refresh_job=refresh_job,
                    title=title,
                    body_html=body,
                    now=now,
                )
                if alert is not None:
                    created += 1
                    link.price_baseline_amount = item.price_amount
                    link.price_baseline_currency = item.price_currency
                    link.price_baseline_at = now
                    link.save(
                        update_fields=[
                            "price_baseline_amount",
                            "price_baseline_currency",
                            "price_baseline_at",
                            "updated_at",
                        ]
                    )

    return created


def _ensure_watch_state_locked(plan: Plan) -> PlanWatchState:
    row = PlanWatchState.objects.select_for_update().filter(plan_id=plan.pk).first()
    if row is not None:
        return row
    try:
        with transaction.atomic():
            PlanWatchState.objects.create(plan=plan)
    except IntegrityError:
        pass
    return PlanWatchState.objects.select_for_update().get(plan_id=plan.pk)


def _lock_and_evaluate_plans(
    plan_ids: Sequence[int],
    *,
    settings_row: SupplierSettings,
    now: datetime,
    refresh_job: SupplierRefreshJob | None = None,
    emit_alerts: bool = True,
) -> int:
    """Acquire locks 4 -> 5 -> 6 -> 7 in ascending pk order and evaluate each Plan."""
    unique_ids = sorted(set(plan_ids))
    if not unique_ids:
        return 0
    product_ids = sorted(
        set(Plan.objects.filter(pk__in=unique_ids).values_list("product_id", flat=True))
    )
    if not product_ids:
        return 0
    list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))
    locked_plans = list(
        Plan.objects.select_for_update(of=("self",))
        .select_related("product")
        .filter(pk__in=unique_ids)
        .order_by("pk")
    )
    if not locked_plans:
        return 0
    # Ensure PlanWatchState rows exist, then lock 6 -> 7 in ascending order.
    locked_plan_ids = [p.pk for p in locked_plans]
    states = {p.pk: _ensure_watch_state_locked(p) for p in locked_plans}
    locked_links = list(
        PlanSupplierLink.objects.select_for_update(of=("self",))
        .select_related("supplier_item", "supplier_item__supplier")
        .filter(plan_id__in=locked_plan_ids)
        .order_by("pk")
    )
    links_by_plan: dict[int, list[PlanSupplierLink]] = {pid: [] for pid in locked_plan_ids}
    for lnk in locked_links:
        links_by_plan[lnk.plan_id].append(lnk)

    created = 0
    for plan in locked_plans:
        plan_links = links_by_plan.get(plan.pk, [])
        if not plan_links:
            continue
        created += _evaluate_plan_state_locked(
            plan=plan,
            links=plan_links,
            watch_state=states[plan.pk],
            settings_row=settings_row,
            now=now,
            refresh_job=refresh_job,
            emit_alerts=emit_alerts,
        )
    return created


def evaluate_supplier_after_refresh(
    supplier: SupplierSnapshot,
    *,
    catalog_succeeded: bool,
    error_code: str,
    refresh_job: SupplierRefreshJob | None,
    finished: datetime,
) -> int:
    """Called inside `_publish_refresh_result_under_lock` while holding SupplierSnapshot lock.

    Never locks SupplierSettings (lock 1) after SupplierSnapshot (lock 2).
    """
    created = 0
    monitored_plan_ids = list(
        PlanSupplierLink.objects.filter(supplier_item__supplier_id=supplier.pk)
        .values_list("plan_id", flat=True)
        .distinct()
    )
    has_active_monitored_plan = PlanSupplierLink.objects.filter(
        supplier_item__supplier_id=supplier.pk,
        plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE],
    ).exists()

    if catalog_succeeded:
        prev_failed_at = supplier.first_failed_at
        was_alerted = supplier.unverified_alerted_at is not None
        if (
            supplier.consecutive_failures != 0
            or supplier.first_failed_at is not None
            or supplier.unverified_alerted_at is not None
            or supplier.stale_alerted_for_fetched_at is not None
        ):
            supplier.consecutive_failures = 0
            supplier.first_failed_at = None
            supplier.unverified_alerted_at = None
            supplier.stale_alerted_for_fetched_at = None
            supplier.save(
                update_fields=[
                    "consecutive_failures",
                    "first_failed_at",
                    "unverified_alerted_at",
                    "stale_alerted_for_fetched_at",
                ]
            )
        if was_alerted and has_active_monitored_plan:
            ep = int((prev_failed_at or finished).timestamp())
            title = f"رفع خطای به‌روزرسانی تأمین‌کننده: {supplier.label}"
            body = _format_alert_body(
                headline=title,
                lines=[
                    f"فهرست با {formatting.to_persian_digits(supplier.item_count)} پیشنهاد به‌روزرسانی شد."
                ],
                panel_url=_watch_overview_url(),
            )
            created += (
                _record_alert(
                    dedupe_key=f"supplier:{supplier.pk}:recovered:{ep}",
                    kind=SupplierAlert.Kind.SUPPLIER_RECOVERED,
                    severity=SupplierAlert.Severity.INFO,
                    silent=True,
                    supplier=supplier,
                    refresh_job=refresh_job,
                    title=title,
                    body_html=body,
                    now=finished,
                )
                is not None
            )
    elif error_code in CATALOG_FAILURE_CODES:
        supplier.consecutive_failures = min(1000, supplier.consecutive_failures + 1)
        if supplier.first_failed_at is None:
            supplier.first_failed_at = finished
        should_alert = (
            has_active_monitored_plan
            and supplier.consecutive_failures >= CONSECUTIVE_FAILURE_ALERT_THRESHOLD
            and supplier.unverified_alerted_at is None
        )
        if should_alert:
            supplier.unverified_alerted_at = finished
        supplier.save(
            update_fields=[
                "consecutive_failures",
                "first_failed_at",
                "unverified_alerted_at",
            ]
        )
        if should_alert:
            ep = int(supplier.first_failed_at.timestamp())
            title = f"خطای پیاپی به‌روزرسانی تأمین‌کننده: {supplier.label}"
            body = _format_alert_body(
                headline=title,
                lines=[
                    f"خطا: {supplier_feed.error_message(error_code)}",
                    "موجودی و قیمت پیشنهادهای این تأمین‌کننده تا رفع خطا نامشخص است.",
                ],
                panel_url=_watch_overview_url(),
            )
            created += (
                _record_alert(
                    dedupe_key=f"supplier:{supplier.pk}:unverified:{ep}",
                    kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED,
                    severity=SupplierAlert.Severity.URGENT,
                    silent=False,
                    supplier=supplier,
                    refresh_job=refresh_job,
                    title=title,
                    body_html=body,
                    now=finished,
                )
                is not None
            )

    if not monitored_plan_ids:
        return created

    settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
    created += _lock_and_evaluate_plans(
        monitored_plan_ids,
        settings_row=settings_row,
        now=finished,
        refresh_job=refresh_job,
        emit_alerts=True,
    )
    return created


def evaluate_linked_plans_after_rate_change(
    *, settings_row: SupplierSettings, now: datetime | None = None
) -> int:
    """Called inside `save_shared_usdt_rate` after locks 1 -> 2 are held."""
    ref = now or timezone.now()
    plan_ids = list(PlanSupplierLink.objects.values_list("plan_id", flat=True).distinct())
    return _lock_and_evaluate_plans(plan_ids, settings_row=settings_row, now=ref, emit_alerts=True)


def evaluate_product_promise_change(product_id: int, *, now: datetime | None = None) -> int:
    """Re-evaluate linked plans after Product or Plan promise edits in the panel."""
    ref = now or timezone.now()
    plan_ids = list(
        PlanSupplierLink.objects.filter(plan__product_id=product_id)
        .values_list("plan_id", flat=True)
        .distinct()
    )
    if not plan_ids:
        return 0
    with transaction.atomic():
        settings_row = supplier_feed._get_or_create_locked_settings()
        supplier_ids = sorted(
            set(
                PlanSupplierLink.objects.filter(plan_id__in=plan_ids).values_list(
                    "supplier_item__supplier_id", flat=True
                )
            )
        )
        if supplier_ids:
            list(
                SupplierSnapshot.objects.select_for_update(no_key=True)
                .filter(pk__in=supplier_ids)
                .order_by("pk")
            )
        return _lock_and_evaluate_plans(
            plan_ids, settings_row=settings_row, now=ref, emit_alerts=True
        )


def save_watch_settings(
    *,
    watch_enabled: bool,
    watch_interval_minutes: int,
    hike_threshold_percent: int,
    drop_threshold_percent: int,
) -> SupplierSettings:
    if not (MIN_WATCH_INTERVAL_MINUTES <= watch_interval_minutes <= MAX_WATCH_INTERVAL_MINUTES):
        raise WatchServiceError(
            "invalid_interval",
            gettext("فاصله‌ی بررسی‌ها باید بین ۵ تا ۱۲۰ دقیقه باشد."),
        )
    if not (MIN_ALERT_THRESHOLD_PERCENT <= hike_threshold_percent <= MAX_ALERT_THRESHOLD_PERCENT):
        raise WatchServiceError(
            "invalid_hike_threshold",
            gettext("هشدار افزایش قیمت باید بین ۱ تا ۵۰ درصد باشد."),
        )
    if not (MIN_ALERT_THRESHOLD_PERCENT <= drop_threshold_percent <= MAX_ALERT_THRESHOLD_PERCENT):
        raise WatchServiceError(
            "invalid_drop_threshold",
            gettext("هشدار کاهش قیمت باید بین ۱ تا ۵۰ درصد باشد."),
        )
    now = timezone.now()
    with transaction.atomic():
        row = supplier_feed._get_or_create_locked_settings()
        list(
            SupplierSnapshot.objects.select_for_update(no_key=True)
            .order_by("id")
            .values_list("pk", flat=True)
        )
        row.watch_enabled = watch_enabled
        row.watch_interval_minutes = watch_interval_minutes
        row.price_alert_threshold_percent = hike_threshold_percent
        row.price_drop_alert_threshold_percent = drop_threshold_percent
        row.save(
            update_fields=[
                "watch_enabled",
                "watch_interval_minutes",
                "price_alert_threshold_percent",
                "price_drop_alert_threshold_percent",
                "updated_at",
            ]
        )
        plan_ids = list(PlanSupplierLink.objects.values_list("plan_id", flat=True).distinct())
        if plan_ids:
            _lock_and_evaluate_plans(plan_ids, settings_row=row, now=now, emit_alerts=True)
        return row


def add_plan_link(
    plan_id: int,
    supplier_item_id: int,
    *,
    allow_manual_as_ready: bool = False,
) -> PlanSupplierLink:
    item_meta = SupplierItem.objects.filter(pk=supplier_item_id).values("id", "supplier_id").first()
    if item_meta is None:
        raise WatchServiceError("item_not_found", gettext("پیشنهاد انتخاب‌شده را پیدا نکردیم."))
    plan_meta = Plan.objects.filter(pk=plan_id).values("id", "product_id").first()
    if plan_meta is None:
        raise WatchServiceError("plan_not_found", gettext("پلن انتخاب‌شده را پیدا نکردیم."))

    now = timezone.now()
    with transaction.atomic():
        # Strict global order: 2 -> 4 -> 5 -> 6 -> 7
        SupplierSnapshot.objects.select_for_update(no_key=True).get(pk=item_meta["supplier_id"])
        item = SupplierItem.objects.select_related("supplier").get(pk=supplier_item_id)
        if item.supplier_id != item_meta["supplier_id"]:
            raise WatchServiceError("item_changed", gettext("اطلاعات پیشنهاد تغییر کرده است."))
        if not item.is_active:
            raise WatchServiceError(
                "offer_inactive", str(USABILITY_REASON_LABELS["offer_inactive"])
            )
        Product.objects.select_for_update().get(pk=plan_meta["product_id"])
        plan = (
            Plan.objects.select_for_update(of=("self",)).select_related("product").get(pk=plan_id)
        )
        if plan.product_id != plan_meta["product_id"]:
            raise WatchServiceError(
                "plan_changed", gettext("اطلاعات محصول این پلن تغییر کرده است.")
            )
        watch_state = _ensure_watch_state_locked(plan)
        existing_links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        is_first_link = len(existing_links) == 0
        if any(lnk.supplier_item_id == item.pk for lnk in existing_links):
            raise WatchServiceError(
                "already_linked", gettext("این پیشنهاد قبلاً به این پلن متصل شده است.")
            )
        next_priority = max((lnk.priority for lnk in existing_links), default=0) + 1
        link = PlanSupplierLink.objects.create(
            plan=plan,
            supplier_item=item,
            priority=next_priority,
            allow_manual_as_ready=allow_manual_as_ready,
            price_baseline_amount=item.price_amount,
            price_baseline_currency=item.price_currency,
            price_baseline_at=now,
        )
        settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
        _evaluate_plan_state_locked(
            plan=plan,
            links=[*existing_links, link],
            watch_state=watch_state,
            settings_row=settings_row,
            now=now,
            emit_alerts=not is_first_link,
        )
        return link


def verify_plan_link(
    link_id: int,
    *,
    user: Any,
    note: str = "",
    allow_manual_as_ready: bool = False,
    expected_offer_fingerprint: str | None = None,
    expected_promise_fingerprint: str | None = None,
) -> PlanSupplierLink:
    meta = (
        PlanSupplierLink.objects.filter(pk=link_id)
        .values(
            "id", "plan_id", "plan__product_id", "supplier_item_id", "supplier_item__supplier_id"
        )
        .first()
    )
    if meta is None:
        raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))

    now = timezone.now()
    with transaction.atomic():
        # Strict global order: 2 -> 4 -> 5 -> 6 -> 7
        SupplierSnapshot.objects.select_for_update(no_key=True).get(
            pk=meta["supplier_item__supplier_id"]
        )
        Product.objects.select_for_update().get(pk=meta["plan__product_id"])
        plan = (
            Plan.objects.select_for_update(of=("self",))
            .select_related("product")
            .get(pk=meta["plan_id"])
        )
        if plan.product_id != meta["plan__product_id"]:
            raise WatchServiceError(
                "plan_changed", gettext("اطلاعات محصول این پلن تغییر کرده است.")
            )
        watch_state = _ensure_watch_state_locked(plan)
        links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        link = next((lnk for lnk in links if lnk.pk == link_id), None)
        if link is None or link.supplier_item.supplier_id != meta["supplier_item__supplier_id"]:
            raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))

        current_offer_fp = compute_offer_fingerprint(link.supplier_item)
        current_promise_fp = compute_promise_fingerprint(plan)
        if (
            expected_offer_fingerprint is not None
            and expected_offer_fingerprint != current_offer_fp
        ):
            raise WatchServiceError(
                "offer_changed_since_review",
                gettext(
                    "مشخصات پیشنهاد تأمین‌کننده از زمان باز کردن صفحه تغییر کرده است. صفحه را دوباره باز کنید."
                ),
            )
        if (
            expected_promise_fingerprint is not None
            and expected_promise_fingerprint != current_promise_fp
        ):
            raise WatchServiceError(
                "promise_changed_since_review",
                gettext(
                    "شرایط محصول یا پلن فروشگاه از زمان باز کردن صفحه تغییر کرده است. صفحه را دوباره باز کنید."
                ),
            )

        comparison = compare_plan_and_offer(plan, link.supplier_item)
        if comparison.hard_issues:
            raise WatchServiceError(comparison.hard_issues[0][0], comparison.hard_issues[0][1])

        link.verified_at = now
        link.verified_by = user
        link.verified_offer_fingerprint = current_offer_fp
        link.verified_promise_fingerprint = current_promise_fp
        link.verification_note = (note or "").strip()[:240]
        link.allow_manual_as_ready = bool(allow_manual_as_ready)
        link.price_baseline_amount = link.supplier_item.price_amount
        link.price_baseline_currency = link.supplier_item.price_currency
        link.price_baseline_at = now
        link.save(
            update_fields=[
                "verified_at",
                "verified_by",
                "verified_offer_fingerprint",
                "verified_promise_fingerprint",
                "verification_note",
                "allow_manual_as_ready",
                "price_baseline_amount",
                "price_baseline_currency",
                "price_baseline_at",
                "updated_at",
            ]
        )
        SupplierAlert.objects.filter(
            link_id=link.pk,
            kind=SupplierAlert.Kind.VERIFICATION_INVALIDATED,
            acknowledged_at__isnull=True,
        ).update(acknowledged_at=now)
        settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
        _evaluate_plan_state_locked(
            plan=plan,
            links=links,
            watch_state=watch_state,
            settings_row=settings_row,
            now=now,
            emit_alerts=True,
        )
        return link


def _normalize_priorities_locked(ordered_links: Sequence[PlanSupplierLink]) -> None:
    if not ordered_links:
        return
    # Shift to a temporary range first so swapping priorities never collides on UniqueConstraint.
    for idx, lnk in enumerate(ordered_links, start=1):
        lnk.priority = 10000 + idx
    PlanSupplierLink.objects.bulk_update(ordered_links, ["priority"])
    for idx, lnk in enumerate(ordered_links, start=1):
        lnk.priority = idx
    PlanSupplierLink.objects.bulk_update(ordered_links, ["priority"])


def set_primary_link(link_id: int) -> PlanSupplierLink:
    meta = (
        PlanSupplierLink.objects.filter(pk=link_id)
        .values("id", "plan_id", "plan__product_id")
        .first()
    )
    if meta is None:
        raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
    now = timezone.now()
    with transaction.atomic():
        Product.objects.select_for_update().get(pk=meta["plan__product_id"])
        plan = (
            Plan.objects.select_for_update(of=("self",))
            .select_related("product")
            .get(pk=meta["plan_id"])
        )
        watch_state = _ensure_watch_state_locked(plan)
        links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        target = next((lnk for lnk in links if lnk.pk == link_id), None)
        if target is None:
            raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
        reordered = [target, *[lnk for lnk in links if lnk.pk != link_id]]
        _normalize_priorities_locked(reordered)
        settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
        _evaluate_plan_state_locked(
            plan=plan,
            links=reordered,
            watch_state=watch_state,
            settings_row=settings_row,
            now=now,
            emit_alerts=True,
        )
        return target


def move_plan_link(link_id: int, direction: str) -> PlanSupplierLink:
    if direction not in {"up", "down"}:
        raise WatchServiceError("invalid_direction", gettext("انتخاب جابه‌جایی درست نیست."))
    meta = (
        PlanSupplierLink.objects.filter(pk=link_id)
        .values("id", "plan_id", "plan__product_id")
        .first()
    )
    if meta is None:
        raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
    now = timezone.now()
    with transaction.atomic():
        Product.objects.select_for_update().get(pk=meta["plan__product_id"])
        plan = (
            Plan.objects.select_for_update(of=("self",))
            .select_related("product")
            .get(pk=meta["plan_id"])
        )
        watch_state = _ensure_watch_state_locked(plan)
        links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        idx = next((i for i, lnk in enumerate(links) if lnk.pk == link_id), None)
        if idx is None:
            raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
        swap_idx = idx - 1 if direction == "up" else idx + 1
        if 0 <= swap_idx < len(links):
            links[idx], links[swap_idx] = links[swap_idx], links[idx]
            _normalize_priorities_locked(links)
        settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
        _evaluate_plan_state_locked(
            plan=plan,
            links=links,
            watch_state=watch_state,
            settings_row=settings_row,
            now=now,
            emit_alerts=True,
        )
        return links[swap_idx if 0 <= swap_idx < len(links) else idx]


def remove_plan_link(link_id: int) -> None:
    meta = (
        PlanSupplierLink.objects.filter(pk=link_id)
        .values("id", "plan_id", "plan__product_id")
        .first()
    )
    if meta is None:
        raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
    now = timezone.now()
    with transaction.atomic():
        Product.objects.select_for_update().get(pk=meta["plan__product_id"])
        plan = (
            Plan.objects.select_for_update(of=("self",))
            .select_related("product")
            .get(pk=meta["plan_id"])
        )
        watch_state = PlanWatchState.objects.select_for_update().filter(plan_id=plan.pk).first()
        links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        target = next((lnk for lnk in links if lnk.pk == link_id), None)
        if target is None:
            raise WatchServiceError("link_not_found", gettext("اتصال موردنظر را پیدا نکردیم."))
        remaining = [lnk for lnk in links if lnk.pk != link_id]
        target.delete()
        if not remaining:
            if watch_state is not None:
                # Keep the row so episode sequences remain monotonic across unlink/relink
                # and historical SupplierAlert dedupe keys never suppress a future outage.
                watch_state.supply_state = (
                    PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
                )
                watch_state.margin_state = PlanWatchState.MarginState.UNKNOWN
                watch_state.save(update_fields=["supply_state", "margin_state", "updated_at"])
            return
        _normalize_priorities_locked(remaining)
        ws = watch_state or _ensure_watch_state_locked(plan)
        settings_row = SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)
        _evaluate_plan_state_locked(
            plan=plan,
            links=remaining,
            watch_state=ws,
            settings_row=settings_row,
            now=now,
            emit_alerts=True,
        )


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dec_or_none(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def build_approval_token(
    plan: Plan,
    link: PlanSupplierLink,
    *,
    usdt_rate_toman: int | None,
    at: datetime | None = None,
) -> str:
    """Sign the exact Plan, promo, quote, FX, and verification state reviewed by the operator."""
    ref = at or timezone.now()
    item = link.supplier_item
    supplier = item.supplier
    payload = {
        "plan_id": plan.pk,
        "product_id": plan.product_id,
        "link_id": link.pk,
        "link_priority": link.priority,
        "supplier_id": supplier.pk,
        "supplier_item_id": item.pk,
        "price_amount": str(item.price_amount),
        "price_currency": item.price_currency,
        "usd_equivalent_price": _dec_or_none(item.usd_equivalent_price),
        "stock_status": item.stock_status,
        "available": item.available,
        "is_active": item.is_active,
        "fetched_at": _iso_or_none(supplier.fetched_at),
        "last_error_code": supplier.last_error_code,
        "verified_at": _iso_or_none(link.verified_at),
        "verified_offer_fingerprint": link.verified_offer_fingerprint,
        "verified_promise_fingerprint": link.verified_promise_fingerprint,
        "usdt_rate_toman": usdt_rate_toman,
        "cost_price": str(plan.cost_price),
        "sale_price": str(plan.sale_price),
        "promo_price": _dec_or_none(plan.promo_price),
        "promo_starts_at": _iso_or_none(plan.promo_starts_at),
        "promo_ends_at": _iso_or_none(plan.promo_ends_at),
        "price_confirmed_at": _iso_or_none(plan.price_confirmed_at),
        "promo_active_at_render": plan.promo_window_open_at(ref),
    }
    return signing.dumps(payload, salt=APPROVAL_TOKEN_SALT)


def parse_toman_amount(raw: str, *, allow_blank: bool = False) -> Decimal | None:
    cleaned = str(raw or "").strip().translate(supplier_feed._ALL_DIGITS_TO_LATIN)
    cleaned = cleaned.replace(",", "").replace("٬", "")
    if not cleaned:
        if allow_blank:
            return None
        raise ApprovalValidationError("missing_amount", gettext("مبلغ را وارد کنید."))
    if not cleaned.isascii() or not cleaned.isdigit() or len(cleaned) > 12:
        raise ApprovalValidationError(
            "invalid_amount", gettext("مبلغ را به تومان و بدون اعشار وارد کنید.")
        )
    try:
        return Decimal(cleaned)
    except InvalidOperation:
        raise ApprovalValidationError(
            "invalid_amount", gettext("مبلغ را به تومان و بدون اعشار وارد کنید.")
        ) from None


# What an approval writes into the product's and the plan's history about the supplier. The owner
# reads it on the plan's supply page; everybody else's history leaves these lines out.
APPROVED_OFFER = "پیشنهاد مرجع:"
APPROVED_QUOTE = "نقل‌قول تأمین‌کننده:"
APPROVED_COST = "قیمت تأمین"
APPROVED_LOSS = "تأیید آگاهانه‌ی فروش زیر قیمت تأمین"


def public_change_message(raw: str, *, with_cost: bool) -> str:
    """A history entry as somebody other than the owner may read it: which supplier, at what
    quote and rate, is the owner's; the cost is for whoever may change it (ADR-0014)."""
    try:
        message = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(message, list):
        return raw
    hidden: tuple[str, ...] = (APPROVED_OFFER, APPROVED_QUOTE)
    if not with_cost:
        hidden += (APPROVED_COST, APPROVED_LOSS)
    for entry in message:
        changed = entry.get("changed") if isinstance(entry, dict) else None
        if isinstance(changed, dict) and isinstance(changed.get("fields"), list):
            # The key stays even when empty: LogEntry.get_change_message reads it.
            changed["fields"] = [f for f in changed["fields"] if not str(f).startswith(hidden)]
    return json.dumps(message, ensure_ascii=False)


def _log_price_approval_audit(
    *,
    user: Any,
    plan: Plan,
    product: Product,
    link: PlanSupplierLink,
    usdt_rate_toman: int,
    estimated_cost: int,
    old_cost: Decimal,
    old_sale: Decimal,
    old_promo: Decimal | None,
    promo_action: str,
    confirm_loss: bool,
) -> None:
    item = link.supplier_item
    supplier = item.supplier
    with translation.override(None):
        quote_disp = supplier_feed.format_currency_amount(
            str(item.price_amount), item.price_currency
        )
        old_promo_disp = "خالی" if old_promo is None else formatting.panel_toman(old_promo)
        new_promo_disp = (
            "خالی" if plan.promo_price is None else formatting.panel_toman(plan.promo_price)
        )
        fields: list[str] = [
            f"{APPROVED_OFFER} {supplier.key} ({supplier.label}) · {item.product_id} — {item.name[:80]}",
            f"{APPROVED_QUOTE} {quote_disp} · نرخ تتر: {formatting.panel_toman(usdt_rate_toman)} · برآورد: {formatting.panel_toman(estimated_cost)}",
            f"{APPROVED_COST} از {formatting.panel_toman(old_cost)} به {formatting.panel_toman(plan.cost_price)}",
            f"قیمت فروش از {formatting.panel_toman(old_sale)} به {formatting.panel_toman(plan.sale_price)}",
        ]
        if old_promo != plan.promo_price or promo_action != "keep":
            fields.append(f"قیمت تخفیفی از {old_promo_disp} به {new_promo_disp}")
        if confirm_loss:
            fields.append(APPROVED_LOSS)

        plan_ct = ContentType.objects.get_for_model(Plan)
        product_ct = ContentType.objects.get_for_model(Product)
        user_id = getattr(user, "pk", None)
        if user_id is None:
            return
        LogEntry.objects.log_actions(
            user_id=user_id,
            queryset=Plan.objects.filter(pk=plan.pk),
            action_flag=CHANGE,
            change_message=json.dumps([{"changed": {"fields": fields}}], ensure_ascii=False),
            single_object=True,
        )
        LogEntry.objects.create(
            user_id=user_id,
            content_type=product_ct,
            object_id=str(product.pk),
            object_repr=str(product)[:200],
            action_flag=CHANGE,
            change_message=json.dumps(
                [
                    {
                        "changed": {
                            "name": str(Plan._meta.verbose_name),
                            "object": str(plan),
                            "fields": fields,
                        }
                    }
                ],
                ensure_ascii=False,
            ),
        )
        _ = plan_ct


def apply_supplier_price_approval(
    *,
    token: str,
    user: Any,
    new_cost_price: Decimal,
    new_sale_price: Decimal,
    promo_action: str = "keep",
    new_promo_price: Decimal | None = None,
    confirm_loss: bool = False,
    now: datetime | None = None,
    before_save_hook: Callable[[], None] | None = None,
) -> ApprovalResult:
    """Validate and apply an operator-approved price update under global locks 1 -> 2 -> 4 -> 5 -> 6 -> 7."""
    try:
        snap = signing.loads(
            token, salt=APPROVAL_TOKEN_SALT, max_age=APPROVAL_TOKEN_MAX_AGE_SECONDS
        )
    except signing.SignatureExpired:
        raise StaleApprovalError(
            "token_expired",
            gettext("مهلت این فرم تمام شده است. صفحه را دوباره باز کنید."),
        ) from None
    except signing.BadSignature:
        raise StaleApprovalError(
            "invalid_token",
            gettext("این فرم دیگر معتبر نیست. صفحه را دوباره باز کنید."),
        ) from None

    if not isinstance(snap, dict) or not all(
        k in snap for k in ("plan_id", "product_id", "link_id", "supplier_id", "supplier_item_id")
    ):
        raise StaleApprovalError(
            "invalid_token",
            gettext("این فرم دیگر معتبر نیست. صفحه را دوباره باز کنید."),
        )

    if promo_action not in {"keep", "update", "clear"}:
        raise ApprovalValidationError("invalid_promo_action", gettext("گزینه‌ی تخفیف معتبر نیست."))

    with transaction.atomic():
        # Strict global lock order: 1 -> 2 -> 4 -> 5 -> 6 -> 7
        settings_row = supplier_feed._get_or_create_locked_settings()
        supplier = (
            SupplierSnapshot.objects.select_for_update(no_key=True)
            .filter(pk=snap["supplier_id"])
            .first()
        )
        product = Product.objects.select_for_update().filter(pk=snap["product_id"]).first()
        plan = (
            Plan.objects.select_for_update(of=("self",))
            .select_related("product")
            .filter(pk=snap["plan_id"])
            .first()
        )
        if supplier is None or product is None or plan is None or plan.product_id != product.pk:
            raise StaleApprovalError(
                "target_changed",
                gettext("مشخصات محصول یا تأمین‌کننده تغییر کرده است. صفحه را دوباره باز کنید."),
            )
        watch_state = _ensure_watch_state_locked(plan)
        links = list(
            PlanSupplierLink.objects.select_for_update(of=("self",))
            .select_related("supplier_item", "supplier_item__supplier")
            .filter(plan_id=plan.pk)
            .order_by("priority", "pk")
        )
        # Read the clock only after every lock is held so quote aging or promo boundaries
        # crossed while waiting for locks are always caught.
        ref = now or timezone.now()
        link = next((lnk for lnk in links if lnk.pk == snap["link_id"]), None)
        if (
            link is None
            or link.supplier_item_id != snap["supplier_item_id"]
            or link.supplier_item.supplier_id != supplier.pk
        ):
            raise StaleApprovalError(
                "link_changed",
                gettext("اتصال انتخاب‌شده تغییر کرده یا حذف شده است. صفحه را دوباره باز کنید."),
            )
        item = link.supplier_item

        # 1. Check FX rate unchanged and configured.
        current_rate = (
            int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
        )
        if current_rate != snap.get("usdt_rate_toman") or current_rate is None:
            raise StaleApprovalError(
                "rate_changed",
                gettext("نرخ مشترک تتر از زمان باز کردن فرم تغییر کرده است. اعداد جدید را ببینید."),
            )

        # 2. Check supplier quote / stock / error unchanged since render.
        if (
            str(item.price_amount) != snap.get("price_amount")
            or item.price_currency != snap.get("price_currency")
            or _dec_or_none(item.usd_equivalent_price) != snap.get("usd_equivalent_price")
            or item.stock_status != snap.get("stock_status")
            or item.available != snap.get("available")
            or item.is_active != snap.get("is_active")
            or _iso_or_none(supplier.fetched_at) != snap.get("fetched_at")
            or supplier.last_error_code != snap.get("last_error_code")
        ):
            raise StaleApprovalError(
                "quote_changed",
                gettext("قیمت یا وضعیت تأمین‌کننده از زمان باز کردن فرم تغییر کرده است."),
            )

        # 3. Check Plan price / promo / concurrent edits & promo boundary crossing.
        if (
            str(plan.cost_price) != snap.get("cost_price")
            or str(plan.sale_price) != snap.get("sale_price")
            or _dec_or_none(plan.promo_price) != snap.get("promo_price")
            or _iso_or_none(plan.promo_starts_at) != snap.get("promo_starts_at")
            or _iso_or_none(plan.promo_ends_at) != snap.get("promo_ends_at")
            or _iso_or_none(plan.price_confirmed_at) != snap.get("price_confirmed_at")
            or plan.promo_window_open_at(ref) != snap.get("promo_active_at_render")
        ):
            raise StaleApprovalError(
                "plan_changed",
                gettext(
                    "قیمت یا تخفیف این پلن پس از باز شدن فرم تغییر کرده است. قیمت فعلی: %(price)s. مبلغ‌ها را بررسی کنید و دوباره ثبت کنید."
                )
                % {"price": formatting.panel_toman(pricing.effective_price(plan, at=ref))},
            )

        # 4. Check link priority (demotion/promotion) and verification snapshot.
        if link.priority != snap.get("link_priority"):
            raise StaleApprovalError(
                "link_demoted",
                gettext("اولویت این تأمین‌کننده از زمان باز کردن فرم تغییر کرده است."),
            )
        if (
            _iso_or_none(link.verified_at) != snap.get("verified_at")
            or link.verified_offer_fingerprint != snap.get("verified_offer_fingerprint")
            or link.verified_promise_fingerprint != snap.get("verified_promise_fingerprint")
        ):
            raise StaleApprovalError(
                "link_verification_invalidated",
                gettext(
                    "وضعیت تأیید این تأمین‌کننده تغییر کرده است. ابتدا آن را دوباره بررسی و تأیید کنید."
                ),
            )

        # 5. Live current eligibility recheck at `ref` (catches freshness cutoff expiry & drift!).
        link_eval = evaluate_link_usability(
            link, plan, watch_interval_minutes=settings_row.watch_interval_minutes, now=ref
        )
        if link_eval.reading.freshness == "stale":
            raise StaleApprovalError(
                "quote_stale",
                gettext(
                    "فهرست تأمین‌کننده بیش از %(minutes)s دقیقه پیش گرفته شده است. ابتدا آن را به‌روزرسانی کنید."
                )
                % {
                    "minutes": formatting.to_panel_digits(
                        int(
                            watch_stale_after(settings_row.watch_interval_minutes).total_seconds()
                            // 60
                        )
                    )
                },
            )
        if link_eval.verification_status != "verified":
            raise StaleApprovalError(
                "link_verification_invalidated",
                gettext(
                    "تأیید این تأمین‌کننده دیگر معتبر نیست. پیش از ثبت قیمت، آن را دوباره تأیید کنید."
                ),
            )
        if not link_eval.usable:
            first_reason = link_eval.reasons[0]
            raise StaleApprovalError(
                first_reason,
                str(
                    USABILITY_REASON_LABELS.get(
                        first_reason, gettext("این تأمین‌کننده فعلاً در دسترس نیست.")
                    )
                ),
            )

        # Selected link must be usable Primary, or usable Backup when Primary is unusable.
        supply = evaluate_plan_supply(
            plan, links, watch_interval_minutes=settings_row.watch_interval_minutes, now=ref
        )
        if link.priority > 1 and supply.primary_eval is not None and supply.primary_eval.usable:
            raise StaleApprovalError(
                "link_not_eligible",
                gettext(
                    "تأمین‌کننده‌ی اصلی الان آماده است. قیمت را بر اساس تأمین‌کننده‌ی اصلی "
                    "بررسی کنید."
                ),
            )
        if item.usd_equivalent_price is None:
            raise ApprovalValidationError(
                "no_usd_quote",
                gettext(
                    "این پیشنهاد قیمت دلاری ندارد، بنابراین قیمت تأمین آن به تومان حساب نمی‌شود."
                ),
            )
        estimated_cost = supplier_feed.estimate_toman(str(item.usd_equivalent_price), current_rate)
        if estimated_cost is None:
            raise ApprovalValidationError(
                "no_estimate", gettext("قیمت تأمین به تومان حساب نشد. نرخ تتر را بررسی کنید.")
            )
        # Without the interval, as the pages count: their list may be six hours old.
        costliest, counted_cost = highest_counted_cost(
            link_eval,
            supply,
            evaluate_plan_supply(plan, links, now=ref),
            usdt_rate_toman=current_rate,
        ) or (link_eval, estimated_cost)

        # 6. Validate submitted prices and promo resolution.
        if new_cost_price < 0:
            raise ApprovalValidationError(
                "invalid_cost", gettext("قیمت تأمین نمی‌تواند منفی باشد.")
            )
        if new_sale_price <= 0:
            raise ApprovalValidationError(
                "invalid_sale", gettext("قیمت فروش باید بیشتر از صفر باشد.")
            )

        old_cost = plan.cost_price
        old_sale = plan.sale_price
        old_promo = plan.promo_price
        target_promo = plan.promo_price
        target_promo_starts = plan.promo_starts_at
        target_promo_ends = plan.promo_ends_at

        if promo_action == "clear":
            target_promo = None
            target_promo_starts = None
            target_promo_ends = None
        elif promo_action == "update":
            if new_promo_price is None or new_promo_price <= 0:
                raise ApprovalValidationError(
                    "invalid_promo", gettext("قیمت تخفیفی جدید را بیشتر از صفر وارد کنید.")
                )
            if new_promo_price >= new_sale_price:
                raise ApprovalValidationError(
                    "promo_above_sale",
                    gettext("قیمت تخفیفی باید کمتر از قیمت فروش باشد."),
                )
            target_promo = new_promo_price
        else:
            if target_promo is not None and target_promo >= new_sale_price:
                raise ApprovalValidationError(
                    "promo_above_sale",
                    gettext(
                        "قیمت تخفیفی فعلی کمتر از قیمت فروش جدید نیست؛ تخفیف را ویرایش یا حذف کنید."
                    ),
                )

        if before_save_hook is not None:
            before_save_hook()

        plan.cost_price = new_cost_price
        plan.sale_price = new_sale_price
        plan.promo_price = target_promo
        plan.promo_starts_at = target_promo_starts
        plan.promo_ends_at = target_promo_ends

        # Check effective pre-code price against approved cost price.
        new_effective = pricing.effective_price(plan, at=ref)
        if new_effective < new_cost_price and not confirm_loss:
            raise ApprovalValidationError(
                "loss_confirmation_required",
                # Without a discount running, the price in the box is the one to correct.
                (
                    gettext(
                        "قیمت فروش کمتر از قیمت تأمین است. قیمت فروش را بیشتر کنید، یا اگر عمداً با ضرر"
                        " می‌فروشید، گزینه‌ی زیر قیمت‌ها را بزنید."
                    )
                    if new_effective == new_sale_price
                    else gettext(
                        "قیمت فعلی مشتری (پیش از کد تخفیف) کمتر از قیمت تأمین است. "
                        "تخفیف را اصلاح یا حذف کنید، یا گزینه‌ی تأیید فروش زیر قیمت تأمین را بزنید."
                    )
                ),
            )
        # The pages and the alerts count with a supplier's estimate, and this save marks the open
        # alerts as seen: neither a lower cost written here nor a cheaper backup may hide a loss.
        counted_display = supplier_feed.format_estimate_toman(counted_cost)
        is_of_another = costliest.link.pk != link.pk
        if is_of_another:
            counted_display = formatting.panel_join(
                (f"\u2068{costliest.supplier.label}\u2069", counted_display)
            )
        if new_effective < counted_cost and not confirm_loss:
            raise ApprovalValidationError(
                "loss_confirmation_required",
                (
                    gettext(
                        "مشتری کمتر از قیمت تأمین امروز (%(cost)s) می‌پردازد. قیمت را بیشتر کنید، یا"
                        " اگر با همین قیمت می‌فروشید، گزینه‌ی زیر قیمت‌ها را بزنید."
                    )
                    if is_of_another
                    else gettext(
                        "مشتری کمتر از قیمت تأمین امروز (%(cost)s) می‌پردازد. قیمت تأمینی را که نوشته‌اید"
                        " دوباره ببینید و اگر درست است، گزینه‌ی زیر قیمت‌ها را بزنید."
                    )
                )
                % {"cost": counted_display},
            )
        # A discount that starts later is not in the price of this moment.
        if new_cost_price > counted_cost:
            counted_display = supplier_feed.format_estimate_toman(int(new_cost_price))
        if (
            promo_action == "update"
            and target_promo is not None
            and target_promo < max(new_cost_price, counted_cost)
            and target_promo_starts is not None
            and target_promo_starts > ref
            and not confirm_loss
        ):
            raise ApprovalValidationError(
                "loss_confirmation_required",
                gettext(
                    "قیمت تخفیف زمان‌بندی‌شده کمتر از قیمت تأمین (%(cost)s) است. آن را بیشتر کنید، یا"
                    " اگر درست است، گزینه‌ی زیر قیمت‌ها را بزنید."
                )
                % {"cost": counted_display},
            )

        plan.price_confirmed_at = ref
        plan.validate_constraints()
        Plan.objects.filter(pk=plan.pk).update(
            cost_price=plan.cost_price,
            sale_price=plan.sale_price,
            promo_price=plan.promo_price,
            promo_starts_at=plan.promo_starts_at,
            promo_ends_at=plan.promo_ends_at,
            price_confirmed_at=ref,
        )

        # Advance link alert baseline and acknowledge resolved price/margin alerts.
        link.price_baseline_amount = item.price_amount
        link.price_baseline_currency = item.price_currency
        link.price_baseline_at = ref
        link.save(
            update_fields=[
                "price_baseline_amount",
                "price_baseline_currency",
                "price_baseline_at",
                "updated_at",
            ]
        )
        SupplierAlert.objects.filter(
            plan_id=plan.pk,
            kind__in=[
                SupplierAlert.Kind.BELOW_COST,
                SupplierAlert.Kind.PRICE_HIKE,
                SupplierAlert.Kind.PRICE_DROP,
            ],
            acknowledged_at__isnull=True,
        ).update(acknowledged_at=ref)

        _evaluate_plan_state_locked(
            plan=plan,
            links=links,
            watch_state=watch_state,
            settings_row=settings_row,
            now=ref,
            emit_alerts=False,
        )
        _log_price_approval_audit(
            user=user,
            plan=plan,
            product=product,
            link=link,
            usdt_rate_toman=current_rate,
            estimated_cost=estimated_cost,
            old_cost=old_cost,
            old_sale=old_sale,
            old_promo=old_promo,
            promo_action=promo_action,
            confirm_loss=confirm_loss,
        )
        return ApprovalResult(
            plan=plan,
            old_cost_price=old_cost,
            old_sale_price=old_sale,
            old_promo_price=old_promo,
            estimated_cost=estimated_cost,
        )


def enqueue_due_linked_refreshes(*, now: datetime | None = None) -> list[SupplierRefreshJob]:
    """Queue scheduled refreshes ONLY for due configured suppliers backing monitored Plans."""
    ref = now or timezone.now()
    settings_row = SupplierSettings.objects.filter(id=1).first()
    if settings_row is None or not settings_row.watch_enabled:
        return []

    connections = supplier_feed.configured_connections()
    if not connections:
        return []

    linked_supplier_keys = list(
        PlanSupplierLink.objects.filter(
            plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE],
            supplier_item__supplier__key__in=connections.keys(),
        )
        .values_list("supplier_item__supplier__key", flat=True)
        .distinct()
    )
    if not linked_supplier_keys:
        return []

    interval = timedelta(minutes=settings_row.watch_interval_minutes)
    snapshots = list(
        SupplierSnapshot.objects.filter(key__in=linked_supplier_keys).order_by(
            F("last_attempted_at").asc(nulls_first=True), "sort_order", "id"
        )
    )
    max_per_tick = max(1, int(getattr(settings, "SUPPLIER_WORKER_THREADS", 2)))
    batch_id = uuid.uuid4().hex
    queued: list[SupplierRefreshJob] = []

    for snap in snapshots:
        if len(queued) >= max_per_tick:
            break
        if snap.retry_after_until is not None and snap.retry_after_until > ref:
            continue
        if supplier_feed._has_active_claim(snap, ref):
            continue
        if snap.last_attempted_at is not None and (ref - snap.last_attempted_at) < interval:
            continue
        try:
            job = supplier_feed.enqueue_supplier_refresh(
                snap.key,
                batch_id=batch_id,
                trigger=SupplierRefreshJob.Trigger.SCHEDULED,
            )
        except supplier_feed.SupplierFeedError:
            continue
        queued.append(job)

    return queued


def evaluate_periodic_watch_conditions(*, now: datetime | None = None) -> int:
    """Detect promo boundary crossings and stale feeds even without a supplier refresh."""
    ref = now or timezone.now()
    created = 0

    monitored_plan_ids = list(
        PlanSupplierLink.objects.filter(
            plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE]
        )
        .values_list("plan_id", flat=True)
        .distinct()
    )
    if not monitored_plan_ids:
        return 0

    with transaction.atomic():
        settings_row = supplier_feed._get_or_create_locked_settings()
        supplier_ids = sorted(
            set(
                PlanSupplierLink.objects.filter(plan_id__in=monitored_plan_ids).values_list(
                    "supplier_item__supplier_id", flat=True
                )
            )
        )
        locked_suppliers = list(
            SupplierSnapshot.objects.select_for_update(no_key=True)
            .filter(pk__in=supplier_ids)
            .order_by("pk")
        )
        stale_window = watch_stale_after(settings_row.watch_interval_minutes)

        # Stale-feed alerts fire only when watch is active (aging is expected while paused).
        if settings_row.watch_enabled:
            for sup in locked_suppliers:
                if (
                    sup.fetched_at is not None
                    and not sup.last_error_code
                    and (ref - sup.fetched_at) > stale_window
                    and sup.stale_alerted_for_fetched_at != sup.fetched_at
                ):
                    sup.stale_alerted_for_fetched_at = sup.fetched_at
                    sup.save(update_fields=["stale_alerted_for_fetched_at"])
                    age_min = int((ref - sup.fetched_at).total_seconds() // 60)
                    title = f"قدیمی‌شدن فهرست تأمین‌کننده: {sup.label}"
                    body = _format_alert_body(
                        headline=title,
                        lines=[
                            f"آخرین دریافت موفق {formatting.to_persian_digits(age_min)} دقیقه پیش بوده است.",
                            "تا دریافت فهرست جدید، وضعیت پیشنهادهای این تأمین‌کننده نامشخص است.",
                        ],
                        panel_url=_watch_overview_url(),
                    )
                    created += (
                        _record_alert(
                            dedupe_key=f"supplier:{sup.pk}:stale:{int(sup.fetched_at.timestamp())}",
                            kind=SupplierAlert.Kind.SUPPLIER_STALE,
                            severity=SupplierAlert.Severity.URGENT,
                            silent=False,
                            supplier=sup,
                            title=title,
                            body_html=body,
                            now=ref,
                        )
                        is not None
                    )

        # Evaluate promo boundaries and Plan state under the shared Pause rule.
        created += _lock_and_evaluate_plans(
            monitored_plan_ids,
            settings_row=settings_row,
            now=ref,
            emit_alerts=True,
        )

    return created


def reconcile_stalled_alerts(*, now: datetime | None = None) -> int:
    """Recover expired SENDING leases after a worker crash, marking delivery uncertain."""
    ref = now or timezone.now()
    recovered = 0
    stalled_ids = list(
        SupplierAlert.objects.filter(
            status=SupplierAlert.Status.SENDING,
            lease_until__lte=ref,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for alert_id in stalled_ids:
        with transaction.atomic():
            row = (
                SupplierAlert.objects.select_for_update(skip_locked=True)
                .filter(pk=alert_id, status=SupplierAlert.Status.SENDING, lease_until__lte=ref)
                .first()
            )
            if row is None:
                continue
            row.delivery_uncertain = True
            row.attempt_token = _EMPTY_ATTEMPT
            row.lease_until = None
            row.last_error = "lease_expired"
            if row.retry_attempts >= ALERT_MAX_AUTO_ATTEMPTS:
                row.status = SupplierAlert.Status.FAILED
                row.next_attempt_at = None
            else:
                backoff_idx = min(max(0, row.retry_attempts - 1), len(ALERT_BACKOFF_SECONDS) - 1)
                row.status = SupplierAlert.Status.PENDING
                row.next_attempt_at = ref + timedelta(seconds=ALERT_BACKOFF_SECONDS[backoff_idx])
            row.save(
                update_fields=[
                    "status",
                    "delivery_uncertain",
                    "attempt_token",
                    "lease_until",
                    "next_attempt_at",
                    "last_error",
                ]
            )
            recovered += 1
    return recovered


def _extract_message_id(result: Any) -> int | None:
    if isinstance(result, dict) and isinstance(result.get("message_id"), int):
        return int(result["message_id"])
    return None


def deliver_due_supplier_alerts(
    *,
    now: datetime | None = None,
    after_claim_hook: Callable[[int, str], None] | None = None,
) -> int:
    """Deliver due operator Telegram alerts using Phase 1 claim -> Phase 2 HTTP -> Phase 3 token check."""
    delivered = 0
    while True:
        ref = now or timezone.now()
        # Phase 1: short claim transaction with skip_locked.
        with transaction.atomic():
            row = (
                SupplierAlert.objects.select_for_update(skip_locked=True)
                .filter(status=SupplierAlert.Status.PENDING, next_attempt_at__lte=ref)
                .order_by("next_attempt_at", "pk")
                .first()
            )
            if row is None:
                return delivered
            raw_chat_id = settings.OPERATOR_TELEGRAM_CHAT_ID
            if not _telegram_configured() or raw_chat_id is None:
                row.status = SupplierAlert.Status.SKIPPED
                row.next_attempt_at = None
                row.last_error = "telegram_not_configured"
                row.save(update_fields=["status", "next_attempt_at", "last_error"])
                continue
            if row.retry_attempts >= ALERT_MAX_AUTO_ATTEMPTS:
                row.status = SupplierAlert.Status.FAILED
                row.next_attempt_at = None
                row.save(update_fields=["status", "next_attempt_at"])
                continue
            token = uuid.uuid4().hex
            row.status = SupplierAlert.Status.SENDING
            row.retry_attempts += 1
            row.total_attempts += 1
            row.attempt_token = token
            row.last_attempt_at = ref
            row.lease_until = ref + timedelta(seconds=ALERT_LEASE_SECONDS)
            row.save(
                update_fields=[
                    "status",
                    "retry_attempts",
                    "total_attempts",
                    "attempt_token",
                    "last_attempt_at",
                    "lease_until",
                ]
            )
            alert_id = row.pk
            attempt_body = (
                f"{RESEND_PREFIX_HTML}\n{row.body_html}"
                if row.delivery_uncertain
                else row.body_html
            )
            is_silent = row.silent
            chat_id = int(raw_chat_id)

        if after_claim_hook is not None:
            after_claim_hook(alert_id, token)

        # Phase 2: network call outside any DB lock.
        send_error: telegram.TelegramError | None = None
        message_id: int | None = None
        try:
            result = telegram.send_message(
                chat_id,
                attempt_body,
                rich=False,
                disable_notification=is_silent,
            )
            message_id = _extract_message_id(result)
            if message_id is None:
                send_error = telegram.TelegramError(None, uncertain=True)
        except telegram.TelegramError as exc:
            send_error = exc

        # Phase 3: completion under lock with strict attempt_token fencing.
        done_at = now or timezone.now()
        with transaction.atomic():
            locked = SupplierAlert.objects.select_for_update().filter(pk=alert_id).first()
            if (
                locked is None
                or locked.status != SupplierAlert.Status.SENDING
                or locked.attempt_token != token
            ):
                # Reclaimed by another worker after lease expiry; discard late outcome.
                continue

            locked.attempt_token = _EMPTY_ATTEMPT
            locked.lease_until = None
            if send_error is None:
                locked.status = SupplierAlert.Status.SENT
                locked.sent_at = done_at
                locked.next_attempt_at = None
                locked.telegram_message_id = message_id
                locked.last_error = ""
                delivered += 1
            else:
                if send_error.uncertain:
                    locked.delivery_uncertain = True
                    locked.last_error = f"uncertain_{send_error.status or 'network'}"
                else:
                    locked.last_error = f"telegram_{send_error.status or 'network'}"
                permanent = not send_error.uncertain and send_error.status in (400, 403, 404)
                exhausted = locked.retry_attempts >= ALERT_MAX_AUTO_ATTEMPTS
                if permanent or exhausted:
                    locked.status = SupplierAlert.Status.FAILED
                    locked.next_attempt_at = None
                else:
                    backoff_idx = min(
                        max(0, locked.retry_attempts - 1), len(ALERT_BACKOFF_SECONDS) - 1
                    )
                    wait_seconds = max(
                        ALERT_BACKOFF_SECONDS[backoff_idx], send_error.retry_after or 0
                    )
                    locked.status = SupplierAlert.Status.PENDING
                    locked.next_attempt_at = done_at + timedelta(seconds=wait_seconds)
            locked.save(
                update_fields=[
                    "status",
                    "attempt_token",
                    "lease_until",
                    "sent_at",
                    "next_attempt_at",
                    "telegram_message_id",
                    "delivery_uncertain",
                    "last_error",
                ]
            )


def acknowledge_alert(alert_id: int) -> SupplierAlert | None:
    now = timezone.now()
    with transaction.atomic():
        row = SupplierAlert.objects.select_for_update().filter(pk=alert_id).first()
        if row is None:
            return None
        if row.acknowledged_at is None:
            row.acknowledged_at = now
            row.save(update_fields=["acknowledged_at"])
        return row


def manual_retry_alert(alert_id: int) -> SupplierAlert:
    if not _telegram_configured():
        raise WatchServiceError(
            "telegram_not_configured",
            gettext("تنظیمات ربات یا کانال تلگرام اپراتور در سرور کامل نیست."),
        )
    now = timezone.now()
    with transaction.atomic():
        row = SupplierAlert.objects.select_for_update().filter(pk=alert_id).first()
        if row is None:
            raise WatchServiceError("alert_not_found", gettext("هشدار موردنظر را پیدا نکردیم."))
        if row.status not in (SupplierAlert.Status.FAILED, SupplierAlert.Status.SKIPPED):
            raise WatchServiceError(
                "alert_not_retryable",
                gettext("فقط هشدارهای ناموفق یا ارسال‌نشده را می‌توانید دوباره بفرستید."),
            )
        row.status = SupplierAlert.Status.PENDING
        row.retry_attempts = 0
        row.attempt_token = _EMPTY_ATTEMPT
        row.lease_until = None
        row.next_attempt_at = now
        row.last_error = ""
        row.save(
            update_fields=[
                "status",
                "retry_attempts",
                "attempt_token",
                "lease_until",
                "next_attempt_at",
                "last_error",
            ]
        )
        transaction.on_commit(_schedule_alert_delivery)
        return row
