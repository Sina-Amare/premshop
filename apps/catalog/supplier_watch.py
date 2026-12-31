"""The suppliers of a plan: which one it is sold from now, and the news about them.

An operator links a plan to suppliers' offers, in the order they are to be used. The plan is sold
from the first one that can deliver it without a loss: that offer's price is the plan's cost and
its stock the plan's limit. When it runs out the plan goes over to the next one, back again when
it returns, and with nobody left it is not for sale (ADR-0035). `_settle_locked` is the one place
that writes this, after every new list, changed rate, edited link or edited price, and once a
minute for whatever moved by the clock.

Global lock order across all catalog and supplier services:
  1. SupplierSettings (id=1)
  2. SupplierSnapshot (pk asc, FOR NO KEY UPDATE so alert FK key-share locks never deadlock)
  3. SupplierRefreshJob (pk asc)
  4. Product (pk asc)
  5. Plan (pk asc)
  6. PlanWatchState (plan_id asc)
  7. PlanSupplierLink (pk asc)

Every service acquires only the subset it needs in strictly ascending order, so refreshes, rate
changes, link edits, prices and checkout cannot deadlock. Whoever holds a plan's lock last has read
the newest lists, so what it writes is right whichever of them came first.
"""

from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import re
import secrets
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from itertools import takewhile
from typing import Any, NamedTuple, cast
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Count, F, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import plan_matching, pricing, supplier_feed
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
from apps.core import telegram_emoji as emoji
from apps.core.operator_alert import FSI, LRI, PDI, isolate_ltr, isolate_name
from apps.core.panel_links import panel_url

logger = logging.getLogger(__name__)

PRICE_TOKEN_SALT = "catalog.plan_price"  # noqa: S105  # nosec B105
PRICE_TOKEN_MAX_AGE_SECONDS = 1800
ALERT_LEASE_SECONDS = 30
ALERT_MAX_AUTO_ATTEMPTS = 6
ALERT_BACKOFF_SECONDS = (60, 300, 900, 3600, 21600)
CONSECUTIVE_FAILURE_ALERT_THRESHOLD = 2
# A supplier that did not answer, or answered in part, is asked again this often for this long:
# every three minutes, since the program looks once a minute. Only then is it told to the
# operator and left to the usual interval.
PASSING_FAILURE_CODES = frozenset({"timeout", "upstream_error", "incomplete_feed"})
PASSING_FAILURE_RETRY = timedelta(minutes=2, seconds=30)
PASSING_FAILURE_LASTS = timedelta(minutes=10)
MIN_WATCH_INTERVAL_MINUTES = 5
MAX_WATCH_INTERVAL_MINUTES = 120
MIN_ALERT_THRESHOLD_PERCENT = 1
MAX_ALERT_THRESHOLD_PERCENT = 50
RESEND_PREFIX_HTML = "<b>ارسال دوباره (شاید پیام قبلی نرسیده باشد)</b>"
_EMPTY_ATTEMPT = ""
MAX_TOMAN = 999_999_999_999

FROM_THE_FIRST = PlanWatchState.SupplyState.PRIMARY_USABLE
FROM_A_BACKUP = PlanWatchState.SupplyState.PRIMARY_UNUSABLE_BACKUP_READY
OUT_OF_STOCK = PlanWatchState.SupplyState.ALL_SUPPLY_OOS
STOPPED_FOR_LOSS = PlanWatchState.SupplyState.STOPPED_FOR_LOSS
UNDECIDED = PlanWatchState.SupplyState.PRIMARY_UNUSABLE_NO_CONFIRMED_BACKUP
MAX_STOCK = 32_000  # what the column of `Plan.supplier_stock` holds, in a round number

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
        "claim_expired",
        "invalid_config",
    }
)

USABILITY_REASON_LABELS: dict[str, Any] = {
    "catalog_never_fetched": _("فهرست این تأمین‌کننده هنوز دریافت نشده است."),
    "offer_inactive": _("این پیشنهاد از فهرست تأمین‌کننده حذف شده است."),
    "confirmed_oos": _("این پیشنهاد الان ناموجود است."),
    "inferred_oos": _("این پیشنهاد در آخرین فهرست تأمین‌کننده نبود. احتمالاً تمام شده است."),
    "all_reserved": _("همه‌ی موجودی این تأمین‌کننده برای سفارش‌های همین پلن کنار گذاشته شده است."),
    "stock_unknown": _("موجودی این پیشنهاد معلوم نیست."),
    "incompatible_min_quantity": _(
        "تأمین‌کننده این پیشنهاد را تکی نمی‌فروشد، ولی مشتری ممکن است فقط یک عدد بخواهد."
    ),
    "incompatible_delivery": _("نوع تحویل این پیشنهاد با پلن یکی نیست."),
    "duration_mismatch": _("مدت این پیشنهاد با مدت پلن یکی نیست."),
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
    """What the last received list says of one offer, and how old that list is."""

    state: str
    freshness: str
    error_code: str
    fetched_at: datetime | None
    age_minutes: int | None
    # Six hours without a list from a supplier that fails to answer or has no connection any more.
    # One that is old because nobody asked, after a night with the program off, does not count.
    is_silent: bool
    available: int | None
    has_wallet_warning: bool
    wallet_error_code: str


@dataclass(frozen=True)
class OfferComparison:
    rows: tuple[dict[str, str], ...]
    # What no confirmation settles, what one does, and what is only worth knowing.
    hard_issues: tuple[tuple[str, str], ...]
    differences: tuple[tuple[str, str], ...]
    warnings: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class LinkUsability:
    link: PlanSupplierLink
    item: SupplierItem
    supplier: SupplierSnapshot
    reading: OfferReading
    comparison: OfferComparison
    # Whether the plan can be sold from this offer now, and why not.
    usable: bool
    reasons: tuple[str, ...]
    # How many new orders it can still serve. None where the supplier gives no count.
    units: int | None
    verification_status: str
    current_offer_fingerprint: str
    current_promise_fingerprint: str

    @property
    def fits(self) -> bool:
        """Whether the offer is what the plan promises, apart from having any left."""
        return not UNFIT_CODES.intersection(self.reasons)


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
class PlanSupplySummary:
    """Which supplier a plan is sold from now, and the cost and the stock that gives it."""

    plan: Plan
    supply_state: str
    link_evals: tuple[LinkUsability, ...]
    # The supplier in use. Where nobody can deliver, the one whose price or stock is waited for.
    current_eval: LinkUsability | None
    # The others that could deliver now, without a loss, in the order they are taken.
    ready_backups: tuple[LinkUsability, ...]
    # What one unit costs in toman, by link: None where the price or a rate is missing.
    costs: Mapping[int, int | None]
    # What goes into `Plan.supplier_stock`, unless nothing is decided.
    stock: int | None
    # The orders that wait and that none of these suppliers has a unit for.
    uncovered: int
    # Why the first supplier is not the one in use.
    blocking_summary: str
    # `link_evals` as the plan prefers them: in the operator's order, or the cheapest first.
    preferred: tuple[LinkUsability, ...]

    @property
    def primary_eval(self) -> LinkUsability | None:
        """The supplier the plan is bought from as long as nothing speaks against it."""
        return self.preferred[0] if self.preferred else None

    @property
    def cost(self) -> int | None:
        return None if self.current_eval is None else self.costs[self.current_eval.link.pk]

    @property
    def is_decided(self) -> bool:
        """Whether the lists say who has it. Without that the stock stays as it was: a list
        that cannot be read empties no shop."""
        return self.supply_state != UNDECIDED

    @property
    def is_stopped(self) -> bool:
        return self.supply_state in {OUT_OF_STOCK, STOPPED_FOR_LOSS}

    @property
    def has_none(self) -> bool:
        """Whether the plan is closed for want of a unit, also by lists that no longer say."""
        return (self.stock if self.is_decided else self.plan.supplier_stock) == 0

    @property
    def waiting_eval(self) -> LinkUsability | None:
        """The first supplier that has it and is kept from a stopped plan only by the operator's
        word: nobody ran out, somebody has to be confirmed."""
        if self.supply_state != OUT_OF_STOCK:
            return None
        others = OUT_CODES | _UNKNOWN_CODES | MISMATCH_CODES
        return next(
            (
                ev
                for ev in self.link_evals
                if DIFFERENCE_CODES.intersection(ev.reasons)
                and not others.intersection(ev.reasons)
                and not ev.reading.is_silent
            ),
            None,
        )

    @property
    def cost_in_use(self) -> int | None:
        """The cost the plan takes. With a least profit, none from a supplier that has none:
        nothing is bought at its price, and it may name any."""
        is_empty = self.plan.min_profit is not None and self.has_none
        return None if is_empty else self.cost

    @property
    def is_stopgap(self) -> bool:
        """Whether one before the supplier in use has not said that it ran out: its last units are
        ordered but not paid or sent, it has not answered, its price cannot be counted, or what
        it offers no longer fits the plan. One that never fitted stands before nobody."""
        if self.current_eval is None:
            return False
        before = takewhile(lambda ev: ev is not self.current_eval, self.preferred)
        return any(
            (ev.fits or ev.link.was_taken) and not _RAN_OUT.intersection(ev.reasons)
            for ev in before
        )

    def state_of(self, ev: LinkUsability) -> LinkState:
        """`link_state`, and beside it what only the plan knows: that an offer which is fine in
        itself is passed over for its price."""
        is_used = ev is self.current_eval and not self.is_stopped
        if is_used or not ev.usable or ev.reading.is_silent:
            return link_state(ev)
        if self.costs[ev.link.pk] is None:
            return NO_PRICE
        return link_state(ev) if ev in self.ready_backups else TOO_DEAR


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
    scheduled_promo_below_cost: bool
    single_unit_codes: tuple[SingleUnitCodeResult, ...]
    cart_dependent_warnings: tuple[CartDependentCodeWarning, ...]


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
    """Hash fulfillment-critical supplier offer fields (excludes price, stock and what follows it)."""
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
        # Some suppliers send their stock here, which moves with every sale. Left empty, so that
        # what was confirmed before stays confirmed.
        "max_quantity": None,
        "price_currency": item.price_currency,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def may_be_another_product(link: PlanSupplierLink, plan: Plan) -> bool:
    """Whether an offer has changed since the operator took it and does not name the product."""
    item = link.supplier_item
    return (
        link.verified_at is not None
        and link.verified_offer_fingerprint != compute_offer_fingerprint(item)
        and plan_matching.names_differ(plan, item)
    )


def compute_promise_fingerprint(link: PlanSupplierLink, plan: Plan) -> str:
    """Hash what a plan promises that an offer is compared with (`compare_plan_and_offer`), while
    it is sold from this one: which supplier is in use now changes none of it.

    The product's texts stay out: rewriting an answer says nothing about the supplier.
    """
    terms = plan.terms_from(link.terms)
    payload = {
        "delivery_type": terms.delivery_type,
        "warranty": terms.warranty,
        "duration_days": plan.duration_days,
        "input_type": plan.input_type,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _offer_requires_customer_account(item: SupplierItem) -> bool:
    reqs = item.purchase_requirements if isinstance(item.purchase_requirements, dict) else {}
    return bool(reqs.get("customer_email") or reqs.get("customer_accounts")) or (
        item.product_type in {"upgrade_account", "slot"}
    )


def _length_words(plan: Plan, item: SupplierItem) -> str:
    """What differs between two lengths, in days: a shorter offer is sold as the whole plan once
    it is confirmed, so the sentence says who comes up short."""
    offered, sold = plan_matching.offer_duration_days(item) or 0, plan.duration_days or 0
    text = (
        gettext(
            "این پیشنهاد %(offer)s روزه است و پلن %(plan)s روزه. اگر تأییدش کنید، مشتری پول "
            "%(plan)s روز را می‌دهد و %(offer)s روز تحویل می‌گیرد."
        )
        if offered < sold
        else gettext("این پیشنهاد %(offer)s روزه است و پلن %(plan)s روزه.")
    )
    return text % {
        "offer": formatting.to_panel_digits(offered),
        "plan": formatting.to_panel_digits(sold),
    }


def compare_plan_and_offer(link: PlanSupplierLink, plan: Plan) -> OfferComparison:
    """Compare what the plan promises while it is sold from a supplier with that one's offer."""
    item, terms = link.supplier_item, plan.terms_from(link.terms)
    if item.is_by_hand:
        # It was typed for this very plan, and there is no supplier's text to compare.
        return OfferComparison(rows=(), hard_issues=(), differences=(), warnings=())
    hard_issues: list[tuple[str, str]] = []
    differences: list[tuple[str, str]] = []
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

    requires_customer_account = _offer_requires_customer_account(item)
    if (
        terms.delivery_type == Product.DeliveryType.READY_ACCOUNT
        and plan.input_type == Plan.InputType.NONE
        and requires_customer_account
    ):
        differences.append(
            (
                "incompatible_delivery",
                gettext(
                    "این پیشنهاد روی اکانت خود مشتری فعال می‌شود، ولی این پلن از "
                    "مشتری اطلاعاتی نمی‌گیرد."
                ),
            )
        )
    elif (
        # Only where the supplier says so. The type alone says nothing: most of them call
        # every product an account, the ones activated on the customer's own included.
        terms.delivery_type == Product.DeliveryType.ON_CUSTOMER_ACCOUNT
        and not requires_customer_account
        and item.access_type == "ready_account"
    ):
        differences.append(
            (
                "incompatible_delivery",
                gettext(
                    "این محصول روی اکانت خود مشتری فعال می‌شود، ولی این پیشنهاد اکانت آماده است."
                ),
            )
        )

    # Duration comparison
    if plan_matching.lengths_differ(plan, item):
        differences.append(
            (
                "duration_mismatch",
                _length_words(plan, item),
            )
        )

    # Warranty comparison
    promised_days = Product.Warranty.fixed_days(terms.warranty)
    if terms.warranty == Product.Warranty.FULL_PERIOD and plan.duration_days:
        promised_days = plan.duration_days
    if promised_days > 0:
        # A supplier's 3 days are enough for a plan that promises 3.
        known = item.warranty_min_days if item.warranty_bucket == "short" else None
        if item.warranty_bucket in {"none", "short"} and (known or 0) < promised_days:
            warnings.append(
                (
                    "warranty_shorter",
                    gettext("گارانتی این پیشنهاد از گارانتی محصول شما کمتر است."),
                )
            )
        elif item.warranty_min_days is not None and item.warranty_min_days < promised_days:
            warnings.append(
                (
                    "warranty_shorter",
                    gettext("گارانتی این پیشنهاد ممکن است از گارانتی محصول شما کمتر باشد."),
                )
            )
        elif item.warranty_bucket in {"conditional", "unknown"}:
            warnings.append(
                (
                    "warranty_conditional",
                    gettext(
                        "گارانتی این پیشنهاد شرط دارد یا مشخص نیست. توضیحات "
                        "تأمین‌کننده را کامل بخوانید."
                    ),
                )
            )

    offer_type_label = supplier_feed.product_type_label(item.product_type) or gettext("نامشخص")
    if item.access_type and item.access_type in supplier_feed.ACCESS_TYPE_LABELS:
        access_label = str(supplier_feed.ACCESS_TYPE_LABELS[item.access_type])
        if access_label != offer_type_label:
            offer_type_label = f"{offer_type_label} · {access_label}"
    plan_duration = (
        supplier_feed.length_label(plan.duration_days, "d")
        if plan.duration_days
        else gettext("بدون تاریخ پایان")
    )
    offer_duration = supplier_feed._format_duration_human(
        plan_matching.offer_duration_days(item), item.duration_label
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
            "label": gettext("نوع تحویل و اطلاعات لازم"),
            "plan": (
                f"{terms.get_delivery_type_display()} · {plan.get_input_type_display()}"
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
                f"{terms.get_warranty_display()}"
                + (f" · {terms.refund_note}" if terms.refund_note else "")
            ),
            "offer": offer_warranty,
        },
        {
            "label": gettext("تعداد در هر سفارش"),
            "plan": f"{gettext('حداکثر')} {formatting.to_panel_digits(plan.max_quantity)}",
            "offer": offer_qty_text,
        },
    )
    return OfferComparison(
        rows=rows,
        hard_issues=tuple(hard_issues),
        differences=tuple(differences),
        warnings=tuple(warnings),
    )


def _is_silent(supplier: SupplierSnapshot, *, now: datetime) -> bool:
    """`OfferReading.is_silent`, which is the same for all of a supplier's offers."""
    return (
        supplier.fetched_at is not None
        and now - supplier.fetched_at > supplier_feed.STALE_AFTER
        and (
            bool(supplier.last_error_code) or not supplier_feed.is_api_configured_for(supplier.key)
        )
    )


def classify_offer_reading(
    item: SupplierItem, supplier: SupplierSnapshot, *, now: datetime | None = None
) -> OfferReading:
    """Read one offer from the last list the supplier sent.

    A refresh that failed since then takes nothing back: the list it could not replace still
    says what there was. Wallet-only failures (`wallet_error_code`) say nothing about the list.
    """
    ref = now or timezone.now()
    freshness = supplier_feed.supplier_freshness_state(supplier, now=ref)
    age = None if supplier.fetched_at is None else max(timedelta(), ref - supplier.fetched_at)
    if item.is_by_hand:
        # No list says otherwise and none grows old: it stands until the operator changes it.
        freshness, age = "fresh", None
        state = "in_stock" if item.stock_status == "in_stock" else "confirmed_oos"
    elif age is None:
        state = "unknown"
    elif not item.is_active:
        state = (
            "inferred_oos"
            if supplier.catalog_mode == SupplierSnapshot.CatalogMode.IN_STOCK_ONLY
            else "confirmed_oos"
        )
    elif item.stock_status == "out_of_stock":
        state = "inferred_oos" if item.stock_inferred_oos else "confirmed_oos"
    elif item.stock_status in {"in_stock", "manual"} and item.available != 0:
        state = item.stock_status
    else:
        state = "unknown"
    return OfferReading(
        state=state,
        freshness=freshness,
        error_code=supplier.last_error_code,
        fetched_at=supplier.fetched_at,
        age_minutes=None if age is None else int(age.total_seconds() // 60),
        is_silent=not item.is_by_hand and _is_silent(supplier, now=ref),
        available=item.available,
        has_wallet_warning=bool(supplier.wallet_error_code),
        wallet_error_code=supplier.wallet_error_code,
    )


def evaluate_link_usability(
    link: PlanSupplierLink, plan: Plan, *, now: datetime | None = None
) -> LinkUsability:
    """Whether a linked offer fits a plan and has it, by one rule for every supplier.

    What is left of it for a new sale depends on the suppliers before it, so
    `evaluate_plan_supply` says that."""
    item = link.supplier_item
    supplier = item.supplier
    reading = classify_offer_reading(item, supplier, now=now)
    comparison = compare_plan_and_offer(link, plan)
    current_offer_fp = compute_offer_fingerprint(item)
    current_promise_fp = compute_promise_fingerprint(link, plan)

    if link.verified_at is None:
        verification_status = "unverified"
    elif link.verified_offer_fingerprint != current_offer_fp:
        verification_status = "offer_drifted"
    elif link.verified_promise_fingerprint != current_promise_fp:
        verification_status = "promise_drifted"
    else:
        verification_status = "verified"

    reasons = [code for code, _message in comparison.hard_issues]
    if verification_status != "verified":
        # The operator's word covers a difference as long as neither side has changed since.
        reasons.extend(code for code, _message in comparison.differences)
    if reading.freshness == "never":
        reasons.append("catalog_never_fetched")
    elif reading.state == "unknown":
        reasons.append("stock_unknown")
    elif reading.state in {"confirmed_oos", "inferred_oos"}:
        if not item.left_its_list:
            reasons.append(reading.state)

    return LinkUsability(
        link=link,
        item=item,
        supplier=supplier,
        reading=reading,
        comparison=comparison,
        usable=not reasons,
        reasons=tuple(reasons),
        units=item.available if reading.state in {"in_stock", "manual"} else None,
        verification_status=verification_status,
        current_offer_fingerprint=current_offer_fp,
        current_promise_fingerprint=current_promise_fp,
    )


NO_SUPPLIER = LinkState("none", _("بدون تأمین‌کننده"), "attention")
FROM_BACKUP = LinkState("backup", _("خرید از جایگزین"), "attention")
FOR_LOSS = LinkState("loss", _("فروش متوقف به‌خاطر ضرر"), "problem")
TOO_DEAR = LinkState("dear", _("گران‌تر از قیمت فروش"), "attention")
NO_PRICE = LinkState("unpriced", _("قیمت نامشخص"), "attention")
NOBODY_HAS_IT = LinkState("out", _("هیچ تأمین‌کننده‌ای موجود ندارد"), "problem")
WAITS_FOR_WORD = LinkState("waits", _("تأمین‌کننده منتظر تأیید شماست"), "problem")
MISMATCH_CODES = frozenset({"incompatible_min_quantity"})
DIFFERENCE_CODES = frozenset({"incompatible_delivery", "duration_mismatch"})
UNFIT_CODES = MISMATCH_CODES | DIFFERENCE_CODES
_UNKNOWN_CODES = frozenset({"catalog_never_fetched", "stock_unknown"})
OUT_CODES = frozenset({"offer_inactive", "confirmed_oos", "inferred_oos", "all_reserved"})
# What a supplier says of itself. That orders have used up the last ones is ours to say.
_RAN_OUT = OUT_CODES - {"all_reserved"}
# Why an offer that fits cannot be bought now, short enough for a pill.
_BLOCKED_LABELS: dict[str, tuple[Any, str]] = {
    "confirmed_oos": (_("ناموجود"), "problem"),
    "inferred_oos": (_("احتمالاً ناموجود"), "problem"),
    "all_reserved": (_("همه سفارش داده شده"), "problem"),
    "catalog_never_fetched": (_("فهرست دریافت نشده"), "attention"),
    "stock_unknown": (_("موجودی نامشخص"), "attention"),
}


def link_state(ev: LinkUsability) -> LinkState:
    """The one state of a link between an offer and a plan, for every page that names it.

    What cannot be confirmed comes first: asking for a confirmation that the page then refuses
    sends the operator in a circle. What does not keep the offer from being used comes last.
    """
    if MISMATCH_CODES.intersection(ev.reasons):
        return LinkState("mismatch", _("به پلن نمی‌خورد"), "problem")
    if "offer_inactive" in ev.reasons:
        return LinkState("removed", _("حذف‌شده از فهرست"), "problem")
    if DIFFERENCE_CODES.intersection(ev.reasons):
        return LinkState("unverified", _("در انتظار تأیید"), "attention")
    for code, (label, tone) in _BLOCKED_LABELS.items():
        if code in ev.reasons:
            return LinkState("blocked", label, tone)
    if ev.verification_status == "offer_drifted":
        return LinkState("drifted", _("متن پیشنهاد عوض شده"), "attention")
    if ev.reading.is_silent:
        return LinkState("silent", _("فهرست قدیمی"), "attention")
    return LinkState("ready", _("آماده"), "done")


def profit_basis(ev: LinkUsability) -> str:
    """What a profit over this offer's price is worth, for every page that shows one: "counted",
    an "estimate" until the operator takes the offer for the plan, or "none" where the two cannot
    go together. Running out changes nothing in what one sale earns."""
    if ev.fits:
        return "counted"
    return "none" if link_state(ev).needs_another_offer else "estimate"


def plan_state(supply: PlanSupplySummary) -> LinkState:
    """The state of a plan's supply, for every page that names it."""
    if supply.primary_eval is None:
        return NO_SUPPLIER
    if supply.supply_state == STOPPED_FOR_LOSS:
        return FOR_LOSS
    if supply.supply_state == OUT_OF_STOCK:
        return NOBODY_HAS_IT if supply.waiting_eval is None else WAITS_FOR_WORD
    if supply.supply_state == FROM_A_BACKUP:
        return FROM_BACKUP
    return link_state(supply.primary_eval)


def offer_cost(item: SupplierItem, usdt_rate_toman: int | None) -> int | None:
    """What one unit of an offer costs in toman. None without a price in dollars or a rate, and
    for a price of zero, which is a mistake in a list and not a gift."""
    if item.price_currency == supplier_feed.TOMAN:
        return min(int(item.price_amount), MAX_TOMAN) or None
    if item.usd_equivalent_price is None:
        return None
    cost = supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate_toman)
    return min(cost, MAX_TOMAN) if cost else None


def evaluate_plan_supply(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    usdt_rate_toman: int | None,
    state: PlanWatchState | None = None,
    reserved: int | None = None,
    now: datetime | None = None,
) -> PlanSupplySummary:
    """Choose the supplier a plan is sold from now, in the operator's order, or with
    `Plan.buys_cheapest` from the cheapest to the dearest (`_cheapest_first`).

    The first that fits, has it and costs no more than the customer pays; a cost the operator
    agreed to (`PlanWatchState.accepted_cost`) is no loss, and for a plan with a least profit none
    is: its sale price goes up instead (`_follow`). One that has not answered for six hours
    comes after the others, then one that does not say how many it has, for which the sale goes on
    as it was. One whose price cannot be counted is the last resort, but with a least profit it
    still goes before one that may have none.

    ``state`` is the plan's: that agreement, the supplier used so far, and a sale stopped before.

    What was ordered already is bought in the same order, so each supplier has to cover only what
    those before it cannot. ``reserved`` stands for the open orders on a page about one of them.
    """
    ref = now or timezone.now()
    in_order = sorted(links, key=lambda one: (one.priority, one.pk or 0))
    evals = [evaluate_link_usability(link, plan, now=ref) for link in in_order]
    current: LinkUsability | None
    price = pricing.effective_price(plan, at=ref)
    accepted = state.accepted_cost if state is not None else None
    ceiling = price if accepted is None else max(price, accepted)
    if plan.min_profit is not None:
        ceiling = Decimal(MAX_TOMAN)
    used = state.current_link_id if state is not None else None
    costs = {ev.link.pk: offer_cost(ev.item, usdt_rate_toman) for ev in evals}
    own_cost = plan.cost_before_stopgap

    def cost_of(ev: LinkUsability) -> int:
        # What cannot be counted (a mistake in a list, a rate taken away) is taken for the last
        # cost: it stops no sale, and starts none that a price has stopped. The cost of one that
        # only stands in is that one's alone, and a closed plan opens on neither of the two.
        cost = costs[ev.link.pk]
        if cost is not None:
            return cost
        if own_cost is None or ev.link.pk == used:
            return int(plan.cost_price)
        return int(max(plan.cost_price, own_cost) if plan.supplier_stock == 0 else own_cost)

    if plan.buys_cheapest:
        evals = _cheapest_first(plan, evals, costs)

    def rank(ev: LinkUsability) -> tuple[bool, bool, bool]:
        unproven = ev.reading.is_silent if ev.usable else ev.link.pk != used
        unpriced = costs[ev.link.pk] is None
        if plan.min_profit is not None:
            return not ev.usable, unpriced, unproven
        return unpriced, not ev.usable, unproven

    waiting = reserved or 0
    if reserved is None and in_order:
        waiting = cast(Any, in_order[0]).units_waiting
    # What each supplier before had on its list, and how many were delivered since it was read.
    before: list[tuple[int, int]] = []
    # shortcut: nobody writes down which supplier a unit was bought from, so a delivery is charged
    # to every supplier whose list is older. One can look empty until its next list, never full.
    # Exact once a delivery records where it was bought.
    for place in sorted(range(len(evals)), key=lambda one: rank(evals[one])):
        ev = evals[place]
        # Not `cost_of`: the last cost is written by this very choice, which would change with it.
        if not ev.usable or (costs[ev.link.pk] or 0) > ceiling:
            continue
        if ev.units is None:
            break
        since = cast(Any, ev.link).units_delivered
        # What was delivered before this list was read had already used the older lists up.
        covered = sum(max(0, had - max(0, gone - since)) for had, gone in before)
        need = max(0, waiting + since - covered)
        if ev.units > need:
            evals[place] = replace(ev, units=ev.units - need)
            break
        evals[place] = replace(ev, units=0, usable=False, reasons=("all_reserved",))
        before.append((ev.units, since))
    uncovered = max(0, waiting - sum(max(0, had - gone) for had, gone in before))
    fitting = [ev for ev in evals if ev.fits]
    may_have_it = [ev for ev in fitting if ev.usable or _UNKNOWN_CODES.intersection(ev.reasons)]
    without_loss = [ev for ev in may_have_it if cost_of(ev) <= ceiling]

    if without_loss:
        current = min(without_loss, key=rank)
        supply_state = FROM_THE_FIRST if current is evals[0] else FROM_A_BACKUP
        if not current.usable:
            supply_state = UNDECIDED
    elif may_have_it:
        # The one whose price stands closest to being covered.
        current = min(may_have_it, key=lambda ev: (costs[ev.link.pk] is None, cost_of(ev)))
        supply_state = STOPPED_FOR_LOSS
    elif fitting:
        current, supply_state = fitting[0], OUT_OF_STOCK
    else:
        current, supply_state = None, UNDECIDED
        # An offer the operator took and that has run out is out, also when its title has become
        # that of another length: «restock in 2 days». One with stock left waits for a word.
        taken = [ev for ev in evals if ev.link.verified_at is not None]
        if taken and all(OUT_CODES.intersection(ev.reasons) for ev in taken):
            supply_state = OUT_OF_STOCK

    summary = ""
    if not evals:
        summary = gettext("هنوز هیچ تأمین‌کننده‌ای به این پلن متصل نشده است.")
    elif supply_state == STOPPED_FOR_LOSS:
        summary = gettext("قیمت تأمین از قیمتی که مشتری می‌پردازد بیشتر است.")
    elif supply_state != FROM_THE_FIRST:
        first = evals[0]
        if first.reasons:
            out = [code for code in first.reasons if code in OUT_CODES]
            reasons = out if out and supply_state == OUT_OF_STOCK else first.reasons
            summary = str(USABILITY_REASON_LABELS[reasons[0]])
        elif first.reading.is_silent:
            summary = (
                gettext("ارزان‌ترین تأمین‌کننده بیش از شش ساعت است جواب نمی‌دهد.")
                if plan.buys_cheapest
                else gettext("تأمین‌کننده‌ی اصلی بیش از شش ساعت است جواب نمی‌دهد.")
            )
        elif costs[first.link.pk] is None:
            summary = (
                gettext("قیمت ارزان‌ترین تأمین‌کننده به تومان حساب نمی‌شود.")
                if plan.buys_cheapest
                else gettext("قیمت تأمین‌کننده‌ی اصلی به تومان حساب نمی‌شود.")
            )
        else:
            summary = gettext("قیمت تأمین‌کننده‌ی اصلی از قیمت فروش بیشتر است.")
    return PlanSupplySummary(
        plan=plan,
        supply_state=supply_state,
        link_evals=tuple(sorted(evals, key=lambda ev: (ev.link.priority, ev.link.pk or 0))),
        current_eval=current,
        ready_backups=tuple(ev for ev in without_loss if ev.usable and ev is not current),
        costs=costs,
        stock=0 if supply_state in {OUT_OF_STOCK, STOPPED_FOR_LOSS} else _stock_of(current),
        uncovered=uncovered,
        blocking_summary=summary,
        preferred=tuple(evals),
    )


def _cheapest_first(
    plan: Plan,
    evals: Sequence[LinkUsability],
    costs: Mapping[int, int | None],
) -> list[LinkUsability]:
    """These suppliers by what they ask, and in the operator's order where that is the same.

    One taken before whose price cannot be read now stands at the plan's own last cost: it may be
    the one that asked it, and then whoever takes over only stands in for it. Where no rate is typed
    every one stands there, and their dollar prices decide. One the operator keeps by hand comes after the lists: nobody checks its price, and an old one would win for
    good."""
    own = plan.cost_price if plan.cost_before_stopgap is None else plan.cost_before_stopgap

    def place(ev: LinkUsability) -> tuple[bool, bool, bool, int, bool, Decimal]:
        cost = costs[ev.link.pk]
        is_read = cost is not None
        if cost is None and ev.link.was_taken and not _RAN_OUT.intersection(ev.reasons):
            cost = int(own)
        never_fitted = not ev.fits and not ev.link.was_taken
        dollars = ev.item.usd_equivalent_price or Decimal("Infinity")
        return never_fitted, ev.item.is_by_hand, cost is None, cost or 0, not is_read, dollars

    return sorted(evals, key=place)


def _stock_of(ev: LinkUsability | None) -> int | None:
    return None if ev is None or ev.units is None else min(ev.units, MAX_STOCK)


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
    *,
    cost: int | None,
    at: datetime | None = None,
    active_codes: Sequence[Any] | None = None,
) -> PlanMarginSummary:
    """What a plan earns at ``cost``: at today's price, at a discount that is still to come and
    with each code a customer can enter."""
    ref = at or timezone.now()
    # At this cost: after an order took the last unit the plan's own is up to a minute behind.
    pre_code = pricing.effective_price(plan, at=ref, cost=cost)
    promo_active = plan.promo_price is not None and plan.promo_window_open_at(ref)
    promo_scheduled = (
        plan.promo_price is not None
        and plan.promo_starts_at is not None
        and plan.promo_starts_at > ref
    )
    scheduled_promo_below_cost = (
        promo_scheduled
        and cost is not None
        and plan.promo_price is not None
        and plan.min_profit is None
        and int(plan.promo_price) < cost
    )
    single_unit_codes, cart_dependent = evaluate_discount_risks(
        plan,
        pre_code_price=pre_code,
        estimated_cost=cost,
        at=ref,
        active_codes=active_codes,
    )
    return PlanMarginSummary(
        pre_code_price=pre_code,
        sale_price=plan.sale_price,
        promo_price=plan.promo_price,
        promo_active=promo_active,
        promo_scheduled=promo_scheduled,
        estimated_cost=cost,
        margin_toman=None if cost is None else int(pre_code) - cost,
        margin_state=_margin_state(pre_code, cost),
        scheduled_promo_below_cost=scheduled_promo_below_cost,
        single_unit_codes=single_unit_codes,
        cart_dependent_warnings=cart_dependent,
    )


def _margin_state(price: Decimal, cost: int | None) -> str:
    if cost is None:
        return PlanWatchState.MarginState.UNKNOWN
    if cost > price:
        return PlanWatchState.MarginState.BELOW_COST_PRE_CODE
    return PlanWatchState.MarginState.HEALTHY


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
    acknowledged_at: datetime | None = None,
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
        "acknowledged_at": acknowledged_at,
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


_ALERT_KIND_ICON: dict[str, str] = {
    SupplierAlert.Kind.ALL_SUPPLY_OOS: emoji.SUPPLY_STOP,
    SupplierAlert.Kind.BELOW_COST: emoji.ALERT,
    SupplierAlert.Kind.PRICE_HIKE: emoji.PRICE_UP,
    SupplierAlert.Kind.PRICE_DROP: emoji.PRICE_DOWN,
    SupplierAlert.Kind.PRIMARY_RECOVERED: emoji.SUPPLY_OK,
    SupplierAlert.Kind.SUPPLIER_RECOVERED: emoji.SUPPLY_OK,
    SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY: emoji.RENEW,
    SupplierAlert.Kind.NO_CONFIRMED_BACKUP: emoji.LIMITED,
    SupplierAlert.Kind.SUPPLIER_UNVERIFIED: emoji.LIMITED,
    SupplierAlert.Kind.SUPPLIER_STALE: emoji.CLOCK,
    SupplierAlert.Kind.VERIFICATION_INVALIDATED: emoji.LIMITED,
}


def _isolate_latin_value(line: str) -> str:
    """Isolate mixed Latin/Persian names after a Persian colon using first-strong isolation."""
    if any(ch in line for ch in (LRI, FSI, PDI)) or ": " not in line:
        return line
    label, value = line.split(": ", 1)
    if any("A" <= ch <= "Z" or "a" <= ch <= "z" for ch in value):
        if " · " in value:
            head, tail = value.split(" · ", 1)
            return f"{label}: {isolate_name(head)} · {isolate_name(tail)}"
        return f"{label}: {isolate_name(value)}"
    return line


def _format_alert_body(
    *,
    headline: str,
    lines: Sequence[str],
    panel_url: str,
    kind: str = "",
) -> str:
    icon = _ALERT_KIND_ICON.get(kind, "")
    isolated_headline = _isolate_latin_value(headline)
    prefix = f"{html.escape(icon)} " if icon else ""
    body_lines = [html.escape(_isolate_latin_value(line)) for line in lines if line]
    parts = [f"<b>{prefix}{html.escape(isolated_headline)}</b>"]
    if body_lines:
        parts.append("<blockquote>" + "\n".join(body_lines) + "</blockquote>")
    parts.append(f'<a href="{html.escape(panel_url, quote=True)}">بررسی در پنل</a>')
    return "\n".join(parts)


def _plan_is_monitored(plan: Plan) -> bool:
    return plan.product.status in (Product.Status.ACTIVE, Product.Status.UNAVAILABLE)


def _price_is_watched(plan: Plan) -> bool:
    """What a supplier asks for a plan its operator has switched off is no news."""
    return plan.is_available and _plan_is_monitored(plan)


def offer_links(*, now: datetime | None = None) -> QuerySet[PlanSupplierLink]:
    """Links as every evaluation reads them: with their offers and suppliers, but without the raw
    lists and the logos, which are the heaviest columns of the panel.

    Each says what the supplier's list cannot know of: the plan's `units_waiting`, ordered and
    not yet delivered, and its `units_delivered` since that list was asked for, replacements too.
    An order nobody has paid for waits here for `SUPPLIER_HOLD` only.

    shortcut: counted for the plan alone, so two plans sold from one offer do not see each
    other's orders; count by offer once a supplier with little stock serves two plans.
    """
    from apps.orders.models import SUPPLIER_HOLD, OrderItem, OrderItemEvent

    status = OrderItem.Status
    paid = Q(status__in=[status.AWAITING_INPUT, status.QUEUED])
    held_since = (now or timezone.now()) - SUPPLIER_HOLD
    unpaid = Q(status=status.PENDING_PAYMENT, order__created_at__gt=held_since)

    def units(rows: QuerySet[Any], plan: str) -> Coalesce:
        found = rows.filter(**{plan: OuterRef("plan_id")}).order_by()
        return Coalesce(Subquery(found.values(plan).annotate(units=Count("pk")).values("units")), 0)

    return (
        PlanSupplierLink.objects.select_related("supplier_item__supplier")
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
        .annotate(
            units_waiting=units(OrderItem.objects.filter(paid | unpaid), "plan_id"),
            units_delivered=units(
                OrderItemEvent.objects.filter(
                    _was_sent(), created_at__gt=OuterRef("supplier_item__supplier__fetched_at")
                ),
                "order_item__plan_id",
            ),
        )
    )


def plan_links(
    plan_ids: Iterable[int], *, now: datetime | None = None
) -> QuerySet[PlanSupplierLink]:
    return offer_links(now=now).filter(plan_id__in=plan_ids).order_by("pk")


def usdt_rate_of(settings_row: SupplierSettings) -> int | None:
    rate = settings_row.usdt_rate_toman
    return None if rate is None else int(rate)


def _was_sent() -> Q:
    """A unit went out, a replacement too, in the history of an order: that stays when the
    details of a delivery are deleted. A refused replacement has a note."""
    from apps.orders.models import OrderItem

    status = OrderItem.Status
    return Q(
        from_status__in=[status.QUEUED, status.REPLACEMENT_REQUESTED],
        to_status=status.DELIVERED,
        note="",
    )


def _units_gone(plan_ids: Iterable[int]) -> dict[int, int]:
    """How many units of each plan no supplier has any more: the ones ever sent, and the ones
    refunded because nobody had them."""
    from apps.orders.models import OrderItem, OrderItemEvent

    status = OrderItem.Status
    never_found = Q(
        from_status__in=[status.AWAITING_INPUT, status.QUEUED],
        to_status=status.CANCELLED,
        order_item__cancel_reason=OrderItem.CancelReason.SUPPLY_FAILURE,
    )
    gone = OrderItemEvent.objects.filter(_was_sent() | never_found, order_item__plan__in=plan_ids)
    counted = gone.order_by().values_list("order_item__plan").annotate(Count("pk"))
    return dict(counted)


# What a plan takes from the supplier it is sold from.
FOLLOWED = ("cost_price", "cost_before_stopgap", "sale_price", "supplier_stock", "supplier_terms")


def _follow(
    plan: Plan, state: PlanWatchState, supply: PlanSupplySummary, *, gone: int, now: datetime
) -> tuple[bool, bool]:
    """Write the outcome on the two rows in memory. Says which of the two it changed."""
    plan_was = [getattr(plan, name) for name in FOLLOWED]
    state_was = (
        state.supply_state,
        state.current_link_id,
        state.margin_state,
        state.supplier_total,
    )
    ordered = gone + cast(Any, supply.link_evals[0].link).units_waiting
    if supply.is_decided:
        plan.supplier_stock = supply.stock
        if supply.supply_state != STOPPED_FOR_LOSS:
            left = supply.stock or -supply.uncovered
            state.supplier_total = None if supply.stock is None else left + ordered
        else:
            # The end of the loss sells no more than the last count. Only a smaller one replaces
            # it, and only as the loss begins is there a first: by the next minute the supplier
            # in use may be a dearer one.
            used = state.current_link_id or cast(Any, supply.current_eval).link.pk
            seen = next((ev for ev in supply.link_evals if ev.link.pk == used), None)
            if seen is not None and OUT_CODES.intersection(seen.reasons):
                state.supplier_total = ordered - supply.uncovered
            elif seen is not None and seen.units is not None:
                count = seen.units + gone - cast(Any, seen.link).units_delivered
                if state.supplier_total is not None:
                    state.supplier_total = min(state.supplier_total, count)
                elif state.supply_state != STOPPED_FOR_LOSS:
                    state.supplier_total = count
    elif state.supply_state == STOPPED_FOR_LOSS and supply.current_eval is None:
        state.supplier_total = None
    elif state.supply_state == STOPPED_FOR_LOSS and state.supplier_total is None:
        # The price had emptied it, not the supplier, who gives no count and is no longer too dear.
        plan.supplier_stock = None
    elif state.supplier_total is not None:
        # The last number stands still and only orders move it. Where the suppliers had run out it
        # is below what was ordered, so an order that ends starts no sale.
        plan.supplier_stock = min(MAX_STOCK, max(0, state.supplier_total - ordered))
    elif plan.supplier_stock:
        # From before this total was kept.
        state.supplier_total = plan.supplier_stock + ordered
    before = plan.cost_price if plan.cost_before_stopgap is None else plan.cost_before_stopgap
    is_lost = supply.supply_state == STOPPED_FOR_LOSS
    ran_out = supply.has_none and not is_lost
    ev, cost = supply.current_eval, supply.cost_in_use
    if cost is not None:
        plan.cost_price, plan.cost_before_stopgap = Decimal(cost), before
        # Nothing is bought at the price of one that ran out either.
        if not supply.is_stopgap and not ran_out:
            plan.cost_before_stopgap = None
            plan.sale_price = pricing.with_least_profit(plan, plan.sale_price, plan.cost_price)
    elif is_lost:
        pass  # The cost that stopped a sale stands until another can be counted.
    elif ev is None or ev.link.pk != state.current_link_id:
        plan.end_stopgap_cost()  # Nobody stands in any more.
    elif ran_out and plan.min_profit is not None:
        plan.end_stopgap_cost()
    elif not ran_out and not supply.is_stopgap:
        plan.cost_before_stopgap = None  # Its own last price is the plan's cost.
    state.supply_state = supply.supply_state
    # While that cost stands, so does whose it is.
    if cost is not None or not is_lost:
        state.current_link = ev.link if ev is not None else None
        if ev is not None:  # With none that fits, what was sold last is sold on.
            plan.supplier_terms = ev.link.terms
    state.margin_state = _margin_state(pricing.effective_price(plan, at=now), supply.cost)
    return (
        plan_was != [getattr(plan, name) for name in FOLLOWED],
        state_was
        != (state.supply_state, state.current_link_id, state.margin_state, state.supplier_total),
    )


def cost_without_least_profit(plan: Plan, *, sale: Decimal, promo: Decimal | None) -> Decimal:
    """What a unit will cost once the least profit is taken away and these prices are saved. With
    one the plan was sold at any cost, and without one its supplier is chosen anew."""
    links = list(plan_links([plan.pk]))
    if not links or plan.supplier_stock == 0:
        return plan.cost_price  # Nothing is bought while nobody has it, so there is no loss.
    state = PlanWatchState.objects.filter(plan=plan).first() or PlanWatchState(plan=plan)
    then = copy(plan)
    then.sale_price, then.promo_price, then.min_profit = sale, promo, None
    state.accepted_cost, now = None, timezone.now()
    rate = usdt_rate_of(get_watch_settings())
    supply = evaluate_plan_supply(then, links, usdt_rate_toman=rate, state=state, now=now)
    _follow(then, state, supply, gone=0, now=now)
    ran_out = supply.has_none and supply.supply_state != STOPPED_FOR_LOSS
    return plan.cost_price if ran_out else then.cost_price


def supply_now(plan: Plan) -> PlanSupplySummary | None:
    """How one plan is supplied, with its prices as they are in memory. None without a supplier."""
    links = list(plan_links([plan.pk])) if plan.pk else []
    if not links:
        return None
    return evaluate_plan_supply(
        plan,
        links,
        usdt_rate_toman=usdt_rate_of(get_watch_settings()),
        state=PlanWatchState.objects.filter(plan=plan).first(),
    )


def lasting_cost(plan: Plan) -> Decimal | None:
    """The cost that a price being saved is raised by for good: the operator's own, or that of the
    supplier the plan is sold from. None where that one only stands in, has none, or has a price
    that cannot be counted: the site still asks what `cost_price` makes of the price."""
    supply = supply_now(plan)
    if supply is None:
        return plan.cost_price
    cost = None if supply.is_stopgap else supply.cost_in_use
    return None if cost is None else Decimal(cost)


def _price_base(ev: LinkUsability) -> Decimal | None:
    """The price that the moves of an offer are measured from, if they can be: nothing is so and
    so much more than zero, or than a price in another currency."""
    is_same = ev.link.price_baseline_currency == ev.item.price_currency
    return (ev.link.price_baseline_amount or None) if is_same else None


def _price_move(supply: PlanSupplySummary, settings_row: SupplierSettings) -> Decimal | None:
    """How far the supplier in use has moved its price since the operator was last told, in
    percent, once that is far enough to tell."""
    ev = supply.current_eval
    if ev is None or not ev.usable or supply.cost is None:
        return None
    base = _price_base(ev)
    if base is None:
        return None
    percent = (ev.item.price_amount - base) / base * Decimal(100)
    up = Decimal(settings_row.price_alert_threshold_percent)
    down = Decimal(settings_row.price_drop_alert_threshold_percent)
    return percent if percent >= up or percent <= -down else None


class _News(NamedTuple):
    """What has become of a plan, beside what it was."""

    supply: PlanSupplySummary
    supply_was: str
    link_was: PlanSupplierLink | None
    cost_was: Decimal
    price_was: Decimal
    was_stopped: bool


def _settle_locked(
    plans: Sequence[Plan],
    *,
    links: Mapping[int, Sequence[PlanSupplierLink]],
    states: Mapping[int, PlanWatchState],
    settings_row: SupplierSettings,
    now: datetime,
    refresh_job: SupplierRefreshJob | None = None,
    emit_alerts: bool = True,
    tell_raises: bool = False,
) -> int:
    """Give each plan the cost and the stock of the supplier it is sold from now, under the locks
    on its product, itself and its state. Returns how many alerts that made.

    Nobody has to be told of what they did themselves, so the panel's own actions pass no alerts
    and say on the page what came of them. ``tell_raises`` still tells of a price that went up.
    """
    rate = usdt_rate_of(settings_row)
    changed_plans: list[Plan] = []
    changed_states: list[PlanWatchState] = []
    changed_links: list[PlanSupplierLink] = []
    news: list[_News] = []
    answered: list[Plan] = []
    settled: list[PlanSupplySummary] = []
    raised: dict[int, Decimal] = {}
    gone = _units_gone([plan.pk for plan in plans])
    for plan in plans:
        state = states[plan.pk]
        supply_was, used = state.supply_state, state.current_link_id
        cost_was, sale_was, stock_was = plan.cost_price, plan.sale_price, plan.supplier_stock
        price_was = pricing.effective_price(plan, at=now)
        was_counted = state.margin_state != PlanWatchState.MarginState.UNKNOWN
        supply = evaluate_plan_supply(
            plan,
            links[plan.pk],
            usdt_rate_toman=rate,
            state=state,
            now=now,
        )
        settled.append(supply)
        plan_changed, state_changed = _follow(
            plan, state, supply, gone=gone.get(plan.pk, 0), now=now
        )
        if plan_changed:
            changed_plans.append(plan)
        # Also when a price that was up for the time being has come to stay.
        if emit_alerts or tell_raises:
            if pricing.effective_price(plan, at=now) > price_was:
                raised[plan.pk] = price_was
            elif plan.sale_price > sale_was:
                raised[plan.pk] = sale_was
        ev = supply.current_eval
        if ev is not None and (
            ev.link.pk != used or (supply.cost is not None and _price_base(ev) is None)
        ):
            # Its moves while another supplier was in use changed nothing here.
            _reset_price_baseline(ev.link, now=now)
            changed_links.append(ev.link)
        if used is None and supply.supply_state == FROM_THE_FIRST and stock_was != 0:
            is_news = False
        elif supply.is_stopped:
            is_news = supply_was != supply.supply_state or stock_was != 0
        else:
            is_news = supply_was != supply.supply_state or (
                supply.is_decided
                and (used != state.current_link_id or (was_counted and supply.cost is None))
            )
        if is_news:
            state.supply_episode_seq += 1
            before = next((link for link in links[plan.pk] if link.pk == used), None)
            news.append(
                _News(supply, supply_was, before, cost_was, price_was, was_stopped=stock_was == 0)
            )
        if (
            is_news
            or supply_was != supply.supply_state
            or (supply.cost is not None and not was_counted)
        ):
            answered.append(plan)
        if is_news or state_changed:
            state.updated_at = now
            changed_states.append(state)
    Plan.objects.bulk_update(changed_plans, FOLLOWED)
    PlanWatchState.objects.bulk_update(
        changed_states,
        [
            "supply_state",
            "supply_episode_seq",
            "margin_state",
            "current_link",
            "supplier_total",
            "updated_at",
        ],
    )
    _put_supply_alerts_away(answered, now=now)

    created = 0
    for one in news if emit_alerts else ():
        if _plan_is_monitored(one.supply.plan) and _tell_of_supply(
            one, states[one.supply.plan.pk], refresh_job=refresh_job, now=now
        ):
            created += 1
            raised.pop(one.supply.plan.pk, None)
    for supply in settled:
        ev, percent = supply.current_eval, None
        if emit_alerts and _price_is_watched(supply.plan):
            percent = _price_move(supply, settings_row)
        # What the shop asks its customers by itself is told however small the move, and of a
        # draft too, which is published at that price.
        raised_from = raised.get(supply.plan.pk)
        if ev is None or (percent is None and raised_from is None):
            continue
        # A sale that stopped over the price has just said so.
        if supply.supply_state == STOPPED_FOR_LOSS or _tell_of_price(
            supply, percent, price_was=raised_from, refresh_job=refresh_job, now=now
        ):
            _reset_price_baseline(ev.link, now=now)
            changed_links.append(ev.link)
            created += supply.supply_state != STOPPED_FOR_LOSS
    PlanSupplierLink.objects.bulk_update(
        changed_links, ["price_baseline_amount", "price_baseline_currency", "price_baseline_at"]
    )
    return created


def _reset_price_baseline(link: PlanSupplierLink, *, now: datetime) -> None:
    link.price_baseline_amount = link.supplier_item.price_amount
    link.price_baseline_currency = link.supplier_item.price_currency
    link.price_baseline_at = now


def _put_supply_alerts_away(plans: Iterable[Plan], *, now: datetime) -> None:
    """The alerts on how these plans are supplied are answered by what has happened since."""
    SupplierAlert.objects.filter(
        plan__in=[plan.pk for plan in plans],
        acknowledged_at__isnull=True,
        kind__in=[
            SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY,
            SupplierAlert.Kind.ALL_SUPPLY_OOS,
            SupplierAlert.Kind.NO_CONFIRMED_BACKUP,
            SupplierAlert.Kind.BELOW_COST,
        ],
    ).update(acknowledged_at=now)


def _code_loss_line(plan: Plan, cost: int | None, *, now: datetime) -> str:
    """The code that loses the most on a sale the operator is being told earns something."""
    codes = evaluate_plan_margin(plan, cost=cost, at=now).single_unit_codes
    worst = max(codes, key=lambda one: one.loss_amount, default=None)
    if worst is None or not worst.below_cost:
        return ""
    return f"با کد تخفیف {worst.code} هر فروش {_toman(worst.loss_amount)} ضرر دارد."


def _tell_of_supply(
    news: _News,
    state: PlanWatchState,
    *,
    refresh_job: SupplierRefreshJob | None,
    now: datetime,
) -> bool:
    """Say what became of a plan: over to another supplier, stopped, on sale again, or unclear."""
    supply, cost_was = news.supply, news.cost_was
    plan = supply.plan
    ev = supply.current_eval or supply.primary_eval
    if ev is None:
        return False
    plan_label = f"{plan.product.name} · {plan.title}"
    price = pricing.effective_price(plan, at=now)
    is_on_sale = plan.is_available and plan.product.status == Product.Status.ACTIVE
    if supply.is_stopped and not is_on_sale:
        return False
    stopped = "فروش متوقف شد"
    stood_still = news.was_stopped and news.supply_was not in {FROM_THE_FIRST, FROM_A_BACKUP}
    if stood_still:
        stopped = "فروش همچنان متوقف است"
    cost_line = "سود هر فروش معلوم نیست، چون قیمت تأمین به تومان حساب نشده است."
    if supply.cost is not None:
        cost_line = f"قیمت تأمین: {_toman(plan.cost_price)}"
        if plan.cost_price != cost_was:
            cost_line = f"قیمت تأمین از {_toman(cost_was)} به {_toman(plan.cost_price)} رسید."
    profit_line = f"سود هر فروش: {_toman(price - plan.cost_price)}" if supply.cost else ""
    price_line = _site_price_line(supply, news.price_was, now=now)
    code_line = "" if supply.is_stopped else _code_loss_line(plan, supply.cost, now=now)
    severity, silent, handled = SupplierAlert.Severity.URGENT, False, False
    was = news.link_was
    was_line = f"تأمین‌کننده‌ی قبلی: {was.supplier_item.supplier.label}" if was is not None else ""
    # Its price and stock are only as good as the day they were typed.
    hand_line = (
        "قیمت و موجودی این تأمین‌کننده را خودتان وارد کرده‌اید. پیش از هر خرید، صفحه‌اش را ببینید."
        if ev.item.is_by_hand
        else ""
    )
    if supply.supply_state == FROM_THE_FIRST:
        kind, title = SupplierAlert.Kind.PRIMARY_RECOVERED, "بازگشت به تأمین‌کننده‌ی اصلی"
        lines = [f"تأمین‌کننده: {ev.supplier.label}", cost_line, price_line, profit_line, code_line]
        if plan.buys_cheapest:
            title = "رفتن به ارزان‌ترین تأمین‌کننده"
            lines = [lines[0], was_line if was != ev.link else "", *lines[1:]]
        lines.append(hand_line)
        severity = SupplierAlert.Severity.INFO
        silent = handled = not ev.item.is_by_hand
    elif supply.supply_state == FROM_A_BACKUP:
        kind, title = (
            SupplierAlert.Kind.PRIMARY_UNUSABLE_BACKUP_READY,
            "رفتن به تأمین‌کننده‌ی جایگزین",
        )
        lines = [
            f"تأمین‌کننده‌ی فعلی: {ev.supplier.label}",
            was_line,
            f"علت: {supply.blocking_summary}",
            cost_line,
            price_line,
            profit_line,
            code_line,
            hand_line,
        ]
        severity, silent = SupplierAlert.Severity.INFO, not ev.item.is_by_hand
    elif supply.supply_state == OUT_OF_STOCK:
        kind, title = (
            SupplierAlert.Kind.ALL_SUPPLY_OOS,
            f"{stopped}، چون هیچ تأمین‌کننده‌ای موجودی ندارد",
        )
        waiting = supply.waiting_eval
        if waiting is not None:
            title = f"{stopped}، چون تأمین‌کننده‌ی موجود هنوز تأیید نشده است"
        lines = [
            f"تأمین‌کننده: {(waiting or ev).supplier.label}",
            (
                f"علت: {supply.blocking_summary}"
                if waiting is None
                else f"علت: {waiting.comparison.differences[0][1]}"
            ),
            price_line,
            (
                "با موجود شدن یکی از تأمین‌کننده‌ها، فروش دوباره شروع می‌شود."
                if waiting is None
                else "تأییدش کنید یا تأمین‌کننده‌ی دیگری وصل کنید تا فروش دوباره شروع شود."
            ),
        ]
        if stood_still:
            # No sale is lost by it, and there is no price left to decide on.
            severity, silent = SupplierAlert.Severity.INFO, True
    elif supply.supply_state == STOPPED_FOR_LOSS:
        kind, title = SupplierAlert.Kind.BELOW_COST, f"{stopped}، چون ضرر می‌دهد"
        if supply.cost is None:
            cost_line = (
                "قیمت این تأمین‌کننده به تومان حساب نمی‌شود. آخرین قیمت تأمین پلن: "
                f"{_toman(plan.cost_price)}"
            )
        lines = [
            f"تأمین‌کننده: {ev.supplier.label}",
            cost_line,
            f"پرداختی مشتری (بدون کد تخفیف): {_toman(price)}",
            f"ضرر در هر فروش: {_toman(plan.cost_price - price)}" if supply.cost else "",
            ("تخفیف را اصلاح یا حذف کنید" if price < plan.sale_price else "قیمت فروش را بیشتر کنید")
            + "، یا اگر عمداً با ضرر می‌فروشید، در صفحه‌ی پلن تأییدش کنید.",
        ]
    else:
        kind, title = SupplierAlert.Kind.NO_CONFIRMED_BACKUP, "وضعیت تأمین مشخص نیست"
        left = plan.supplier_stock
        until_then = "موجودی این پلن در سایت عوض نمی‌شود"
        if left == 0:
            until_then = "فروش این پلن متوقف است"
        elif left is not None:
            count = formatting.to_persian_digits(left)
            until_then = f"فقط {count} عدد دیگر از این پلن فروخته می‌شود"
        lines = [
            f"تأمین‌کننده: {ev.supplier.label}",
            f"علت: {supply.blocking_summary}",
            f"فعلاً {until_then}.",
            price_line,
        ]
        if supply.current_eval is not None and left != 0:
            # The sale goes on, and the next list usually settles it.
            severity, silent = SupplierAlert.Severity.INFO, True
    if news.was_stopped and supply.is_decided and not supply.is_stopped and is_on_sale:
        title = "فروش دوباره شروع شد"
    if supply.is_decided and supply.cost is None and not supply.is_stopped:
        severity, silent, handled = SupplierAlert.Severity.URGENT, False, False
        if news.link_was == ev.link and not news.was_stopped:
            kind, title = SupplierAlert.Kind.NO_CONFIRMED_BACKUP, "قیمت تأمین معلوم نیست"
    alert = _record_alert(
        dedupe_key=f"plan:{plan.pk}:supply:ep{state.supply_episode_seq}:{supply.supply_state}",
        kind=kind,
        severity=severity,
        silent=silent,
        supplier=ev.supplier,
        plan=plan,
        link=ev.link,
        refresh_job=refresh_job,
        title=f"{title}: {plan_label}",
        body_html=_format_alert_body(
            headline=f"{title}: {isolate_name(plan.product.name)}، {isolate_name(plan.title)}",
            lines=lines,
            panel_url=panel_url("admin:catalog_product_supplier_watch_plan", plan.pk),
            kind=kind,
        ),
        # Everything is as the operator arranged it again: kept in the history, asks for nothing.
        acknowledged_at=now if handled else None,
        now=now,
    )
    return alert is not None


def _site_price_line(supply: PlanSupplySummary, price_was: Decimal, *, now: datetime) -> str:
    """What the shop asks for a plan whose price moves by itself. Said in every message on its
    supply: one that a later message overtakes is never sent."""
    plan = supply.plan
    if plan.min_profit is None:
        return ""
    price = pricing.effective_price(plan, at=now)
    line = f"قیمت سایت: {_toman(price)}"
    if price != price_was:
        line = f"قیمت سایت از {_toman(price_was)} به {_toman(price)} رسید."
    if pricing.is_dearer_for_now(plan, price):
        line += " این قیمت موقتی است و با برگشتن پلن به تأمین‌کننده‌ی قبلی پایین می‌آید."
    return line


def _tell_of_price(
    supply: PlanSupplySummary,
    percent: Decimal | None,
    *,
    price_was: Decimal | None = None,
    refresh_job: SupplierRefreshJob | None,
    now: datetime,
) -> bool:
    """Say that the supplier in use has moved its price past the operator's limit since the last
    time it was said, or that the least profit has raised the site's price from ``price_was``."""
    ev = supply.current_eval
    if ev is None:
        return False
    plan, link, item = supply.plan, ev.link, ev.item
    went_up = price_was is not None or (percent or 0) > 0
    old_disp = supplier_feed.format_currency_amount(
        str(link.price_baseline_amount), link.price_baseline_currency
    )
    new_disp = supplier_feed.format_currency_amount(str(item.price_amount), item.price_currency)
    pct_text = formatting.to_persian_digits(
        f"{abs(percent or Decimal(0)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}"
    )
    plan_label = f"{plan.product.name} · {plan.title}"
    headline = f"{'افزایش' if went_up else 'کاهش'} قیمت تأمین‌کننده ({pct_text}٪)"
    title = f"{headline}: {plan_label}"
    if price_was is not None:
        headline = "قیمت سایت بالا رفت"
        # The panel shows only this line, and the price does not come down by itself.
        moved = f"از {_toman(price_was)} به {_toman(pricing.effective_price(plan, at=now))}"
        title = f"{headline} ({moved}): {plan_label}"
    lines = [
        f"تأمین‌کننده: {ev.supplier.label}",
        f"قیمت تأمین‌کننده: {isolate_ltr(old_disp)} ← {isolate_ltr(new_disp)}",
    ]
    if supply.cost is not None:
        price = pricing.effective_price(plan, at=now)
        lines.append(f"قیمت تأمین پلن: {_toman(plan.cost_price)}")
        if price_was is not None:
            lines.append(_site_price_line(supply, price_was, now=now))
        if price >= plan.cost_price:
            lines.append(f"سود هر فروش: {_toman(price - plan.cost_price)}")
            lines.append(_code_loss_line(plan, supply.cost, now=now))
    epoch = int((link.price_baseline_at or now).timestamp())
    is_far = went_up and percent is not None
    alert = _record_alert(
        dedupe_key=(
            f"link:{link.pk}:price:{epoch}:{'hike' if went_up else 'drop'}:{item.price_amount}"
        ),
        kind=SupplierAlert.Kind.PRICE_HIKE if went_up else SupplierAlert.Kind.PRICE_DROP,
        severity=SupplierAlert.Severity.URGENT if is_far else SupplierAlert.Severity.INFO,
        silent=not is_far,
        supplier=ev.supplier,
        plan=plan,
        link=link,
        refresh_job=refresh_job,
        title=title,
        body_html=_format_alert_body(
            headline=f"{headline}: {isolate_name(plan.product.name)}، {isolate_name(plan.title)}",
            lines=lines,
            panel_url=panel_url("admin:catalog_product_supplier_watch_plan", plan.pk),
            kind=SupplierAlert.Kind.PRICE_HIKE if went_up else SupplierAlert.Kind.PRICE_DROP,
        ),
        now=now,
    )
    return alert is not None


def _toman(amount: Decimal | int) -> str:
    # A profit of zero is «۰ تومان» here, where the shop's own formatter would call it free.
    return f"{formatting.format_toman(amount, with_unit=False)} تومان"


def _watch_states_locked(plans: Sequence[Plan]) -> dict[int, PlanWatchState]:
    """The states of some plans, made where they are missing, in the order of the plans."""
    ids = [plan.pk for plan in plans]
    rows = PlanWatchState.objects.select_for_update().filter(plan_id__in=ids).order_by("plan_id")
    states = {row.plan_id: row for row in rows}
    if missing := [pk for pk in ids if pk not in states]:
        PlanWatchState.objects.bulk_create(
            [PlanWatchState(plan_id=pk) for pk in missing], ignore_conflicts=True
        )
        states = {row.plan_id: row for row in rows.all()}
    return states


def _grouped(links: Iterable[PlanSupplierLink]) -> dict[int, list[PlanSupplierLink]]:
    by_plan: dict[int, list[PlanSupplierLink]] = {}
    for link in links:
        by_plan.setdefault(link.plan_id, []).append(link)
    return by_plan


def _plans_to_settle(
    plan_ids: Iterable[int], *, settings_row: SupplierSettings, now: datetime
) -> list[int]:
    """The plans whose cost, stock or state is not what their suppliers say now.

    The same evaluation on rows read without a lock, and thrown away: most minutes nothing has
    moved, and then no customer's checkout waits for this.
    """
    links = _grouped(plan_links(plan_ids, now=now))
    states = {row.plan_id: row for row in PlanWatchState.objects.filter(plan_id__in=links)}
    rate = usdt_rate_of(settings_row)
    gone = _units_gone(links)
    due = []
    for plan in Plan.objects.select_related("product").filter(pk__in=links):
        state = states.get(plan.pk) or PlanWatchState(plan=plan)
        supply = evaluate_plan_supply(
            plan,
            links[plan.pk],
            usdt_rate_toman=rate,
            state=state,
            now=now,
        )
        if any(_follow(plan, state, supply, gone=gone.get(plan.pk, 0), now=now)) or (
            _price_is_watched(plan) and _price_move(supply, settings_row) is not None
        ):
            due.append(plan.pk)
    return due


def _lock_and_settle_plans(
    plan_ids: Iterable[int],
    *,
    now: datetime,
    refresh_job: SupplierRefreshJob | None = None,
    emit_alerts: bool = True,
    tell_raises: bool = False,
) -> int:
    """Settle the plans that need it, under locks 4 -> 5 -> 6 -> 7 in ascending pk order."""
    due = _plans_to_settle(plan_ids, settings_row=_settings_row(), now=now)
    if not due:
        return 0
    product_ids = set(Plan.objects.filter(pk__in=due).values_list("product_id", flat=True))
    list(Product.objects.select_for_update().filter(pk__in=product_ids).order_by("pk"))
    plans = list(
        Plan.objects.select_for_update(of=("self",))
        .select_related("product")
        .filter(pk__in=due)
        .order_by("pk")
    )
    states = _watch_states_locked(plans)
    links = _grouped(plan_links(due, now=now).select_for_update(of=("self",)))
    return _settle_locked(
        # A plan can lose its last link while this waits for it.
        [plan for plan in plans if plan.pk in links],
        links=links,
        states=states,
        # Read again: whoever held the locks may have saved another rate.
        settings_row=_settings_row(),
        now=now,
        refresh_job=refresh_job,
        emit_alerts=emit_alerts,
        tell_raises=tell_raises,
    )


def _may_pass(supplier: SupplierSnapshot, error_code: str, at: datetime | None) -> bool:
    """Whether a failure at this moment is one after which the supplier is asked again soon, and
    the operator not told yet. The alert and the next read both go by it."""
    return (
        error_code in PASSING_FAILURE_CODES
        and at is not None
        and supplier.first_failed_at is not None
        and timedelta() <= at - supplier.first_failed_at < PASSING_FAILURE_LASTS
    )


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
    links = PlanSupplierLink.objects.filter(supplier_item__supplier_id=supplier.pk)
    plan_ids = set(links.values_list("plan_id", flat=True))
    serves_the_shop = links.filter(
        plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE],
    ).exists()

    created = 0
    if catalog_succeeded:
        failed_at, was_alerted = supplier.first_failed_at, supplier.unverified_alerted_at
        if supplier.consecutive_failures or failed_at is not None or was_alerted is not None:
            supplier.consecutive_failures = 0
            supplier.first_failed_at = None
            supplier.unverified_alerted_at = None
            supplier.save(
                update_fields=["consecutive_failures", "first_failed_at", "unverified_alerted_at"]
            )
        # Its list has come, which is what these waited for.
        SupplierAlert.objects.filter(
            supplier=supplier,
            acknowledged_at__isnull=True,
            kind__in=[SupplierAlert.Kind.SUPPLIER_UNVERIFIED, SupplierAlert.Kind.SUPPLIER_STALE],
        ).update(acknowledged_at=finished)
        if was_alerted is not None and serves_the_shop:
            ep = int((failed_at or finished).timestamp())
            title = f"این تأمین‌کننده دوباره به‌روز شد: {supplier.label}"
            body = _format_alert_body(
                headline=title,
                lines=[
                    f"فهرست با {formatting.to_persian_digits(supplier.item_count)} پیشنهاد به‌روزرسانی شد."
                ],
                panel_url=panel_url("admin:catalog_product_supplier_watch"),
                kind=SupplierAlert.Kind.SUPPLIER_RECOVERED,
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
                    acknowledged_at=finished,
                    now=finished,
                )
                is not None
            )
    elif error_code in CATALOG_FAILURE_CODES:
        supplier.consecutive_failures = min(1000, supplier.consecutive_failures + 1)
        if supplier.first_failed_at is None:
            supplier.first_failed_at = finished
        should_alert = (
            serves_the_shop
            and supplier.consecutive_failures >= CONSECUTIVE_FAILURE_ALERT_THRESHOLD
            and not _may_pass(supplier, error_code, finished)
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
            sold = Plan.objects.filter(
                pk__in=plan_ids,
                product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE],
            )
            with_another = sold.filter(
                pk__in=PlanSupplierLink.objects.exclude(
                    supplier_item__supplier_id=supplier.pk
                ).values("plan_id")
            ).count()
            after_six_hours = []
            if with_another:
                after_six_hours.append(
                    "اگر بیشتر از شش ساعت طول بکشد، پلن به تأمین‌کننده‌ی جایگزینش می‌رود."
                )
            if with_another < sold.count():
                after_six_hours.append(
                    "پلنی که جایگزین ندارد، بعد از شش ساعت هم با همین قیمت و موجودی فروخته می‌شود."
                )
            title = f"این تأمین‌کننده چند بار پشت سر هم به‌روز نشد: {supplier.label}"
            body = _format_alert_body(
                headline=title,
                lines=[
                    f"خطا: {supplier_feed.explain_error(error_code, supplier.last_error_detail)}",
                    ("فعلاً پلن‌های این تأمین‌کننده با همان قیمت و موجودی قبلی فروخته می‌شود."),
                    *after_six_hours,
                ],
                panel_url=panel_url("admin:catalog_product_supplier_watch"),
                kind=SupplierAlert.Kind.SUPPLIER_UNVERIFIED,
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

    if plan_ids:
        created += _lock_and_settle_plans(plan_ids, now=finished, refresh_job=refresh_job)
    if catalog_succeeded and serves_the_shop:
        # After the settling: an alert holds the row of its plan, which comes after the products.
        created += _tell_of_other_products(supplier, refresh_job=refresh_job, now=finished)
    return created


def _tell_of_other_products(
    supplier: SupplierSnapshot, *, refresh_job: SupplierRefreshJob | None, now: datetime
) -> int:
    """Suppliers use an offer's number again for something else. The sale goes on, as after any
    change of its text (ADR-0035), and the operator is asked to look at it once."""
    links = PlanSupplierLink.objects.filter(
        supplier_item__supplier=supplier.pk,
        supplier_item__is_active=True,
        plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE],
    ).select_related("plan__product", "supplier_item")
    created = 0
    for link in links.order_by("plan_id", "pk"):
        plan, verified_at = link.plan, link.verified_at
        if verified_at is None or not may_be_another_product(link, plan):
            continue
        title = f"پیشنهاد متصل به این پلن عوض شده است: {plan.product.name} · {plan.title}"
        alert = _record_alert(
            dedupe_key=f"link:{link.pk}:renamed:{int(verified_at.timestamp())}",
            kind=SupplierAlert.Kind.VERIFICATION_INVALIDATED,
            severity=SupplierAlert.Severity.INFO,
            silent=True,
            supplier=supplier,
            plan=plan,
            link=link,
            refresh_job=refresh_job,
            title=title,
            body_html=_format_alert_body(
                headline=(
                    f"پیشنهاد متصل به این پلن عوض شده است: "
                    f"{isolate_name(plan.product.name)}، {isolate_name(plan.title)}"
                ),
                lines=[
                    f"تأمین‌کننده: {supplier.label}",
                    f"نام پیشنهاد: {link.supplier_item.name}",
                    "نام محصول شما در عنوانش نیست. شاید حالا محصول دیگری باشد.",
                    "این تغییر فروش پلن را متوقف نمی‌کند. اگر پیشنهاد درست است، تأییدش کنید، "
                    "وگرنه پیشنهاد دیگری انتخاب کنید.",
                ],
                panel_url=panel_url("admin:catalog_product_supplier_watch_plan", plan.pk),
                kind=SupplierAlert.Kind.VERIFICATION_INVALIDATED,
            ),
            now=now,
        )
        created += alert is not None
    return created


def _put_link_alerts_away(link: PlanSupplierLink, *, now: datetime) -> None:
    SupplierAlert.objects.filter(
        link_id=link.pk,
        kind=SupplierAlert.Kind.VERIFICATION_INVALIDATED,
        acknowledged_at__isnull=True,
    ).update(acknowledged_at=now)


def settle_after_rate_change() -> None:
    """Called once a rate is saved, while locks 1 -> 2 are held."""
    _lock_and_settle_plans(
        set(PlanSupplierLink.objects.values_list("plan_id", flat=True)),
        now=timezone.now(),
        emit_alerts=False,
    )


def settle_after_edit(product_id: int, *, repriced: Iterable[int] = ()) -> None:
    """Settle the linked plans of a product again, once an edit of it or of a plan is saved.

    A loss was agreed to at one price: ``repriced`` are the plans whose price is another now.
    Who edits a delivery or a duration need not be who runs the shop, so a raise is told.
    """
    PlanWatchState.objects.filter(plan_id__in=list(repriced)).update(accepted_cost=None)
    links = PlanSupplierLink.objects.filter(plan__product_id=product_id)
    with transaction.atomic():
        _lock_and_settle_plans(
            set(links.values_list("plan_id", flat=True)),
            now=timezone.now(),
            emit_alerts=False,
            tell_raises=True,
        )


def save_watch_settings(
    *,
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
    with transaction.atomic():
        row = supplier_feed._get_or_create_locked_settings()
        row.watch_interval_minutes = watch_interval_minutes
        row.price_alert_threshold_percent = hike_threshold_percent
        row.price_drop_alert_threshold_percent = drop_threshold_percent
        row.save(
            update_fields=[
                "watch_interval_minutes",
                "price_alert_threshold_percent",
                "price_drop_alert_threshold_percent",
                "updated_at",
            ]
        )
        return row


def _settings_row() -> SupplierSettings:
    """The settings without their lock, for whoever already holds one further down the order."""
    return SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)


def _lock_plan(
    plan_id: int, product_id: int
) -> tuple[Plan, PlanWatchState, list[PlanSupplierLink]]:
    """One plan with its state and its links in the operator's order, under 4 -> 5 -> 6 -> 7."""
    list(Product.objects.select_for_update().filter(pk=product_id))
    plan = (
        Plan.objects.select_for_update(of=("self",))
        .select_related("product")
        .filter(pk=plan_id, product_id=product_id)
        .first()
    )
    if plan is None:
        raise WatchServiceError("plan_not_found", gettext("پلن انتخاب‌شده را پیدا نکردیم."))
    state = _watch_states_locked([plan])[plan.pk]
    links = plan_links([plan.pk]).select_for_update(of=("self",))
    return plan, state, sorted(links, key=lambda link: (link.priority, link.pk))


def _lock_link(
    link_id: int,
) -> tuple[PlanSupplierLink, Plan, PlanWatchState, list[PlanSupplierLink]]:
    """One link with everything `_lock_plan` gives for its plan."""
    found = (
        PlanSupplierLink.objects.filter(pk=link_id)
        .values_list("plan_id", "plan__product_id")
        .first()
    )
    if found is not None:
        plan, state, links = _lock_plan(*found)
        if link := next((one for one in links if one.pk == link_id), None):
            return link, plan, state, links
    raise WatchServiceError(
        "link_not_found", gettext("این اتصال را پیدا نکردیم. شاید حذف شده باشد.")
    )


def _settle_plan(
    plan: Plan, state: PlanWatchState, links: Sequence[PlanSupplierLink], *, now: datetime
) -> None:
    """What an action in the panel does to its plan, at once. The page says what came of it."""
    _settle_locked(
        [plan],
        links={plan.pk: links},
        states={plan.pk: state},
        settings_row=_settings_row(),
        now=now,
        emit_alerts=False,
    )


def _confirm(link: PlanSupplierLink, *, user: Any, note: str = "", now: datetime) -> None:
    """Note on the link that the operator took this offer for this plan, as both are now."""
    link.verified_at = now
    link.verified_by = user
    link.verified_offer_fingerprint = compute_offer_fingerprint(link.supplier_item)
    link.verified_promise_fingerprint = compute_promise_fingerprint(link, link.plan)
    link.verification_note = note.strip()[:240]


@transaction.atomic
def add_plan_link(
    plan_id: int, supplier_item_id: int, *, user: Any = None, chosen_name: str | None = None
) -> PlanSupplierLink:
    """Link an offer to a plan, after the suppliers it has already.

    Choosing the offer is the confirmation. Only one that differs from the plan in its length or
    its kind waits for a second word, and one the plan cannot be ordered from is never used.
    ``chosen_name`` is the offer's name on the page it was chosen on: a supplier can put another
    product under the same number while that page is open.
    """
    items = SupplierItem.objects.filter(pk=supplier_item_id)
    supplier_id = items.values_list("supplier_id", flat=True).first()
    if supplier_id is None:
        raise WatchServiceError("item_not_found", gettext("پیشنهاد انتخاب‌شده را پیدا نکردیم."))
    product_id = Plan.objects.filter(pk=plan_id).values_list("product_id", flat=True).first()
    if product_id is None:
        raise WatchServiceError("plan_not_found", gettext("پلن انتخاب‌شده را پیدا نکردیم."))

    now = timezone.now()
    # A refresh of this supplier that ends right now settles the links it can see. It cannot see
    # this one yet, so this waits for its prices.
    list(SupplierSnapshot.objects.select_for_update(no_key=True).only("pk").filter(pk=supplier_id))
    plan, state, links = _lock_plan(plan_id, product_id)
    item = (
        items.select_related("supplier").defer("supplier__items", "supplier__avatar_data").first()
    )
    if item is None or not item.is_active:
        raise WatchServiceError("offer_inactive", str(USABILITY_REASON_LABELS["offer_inactive"]))
    if chosen_name is not None and chosen_name.split() != item.name.split():
        text = gettext(
            "نام این پیشنهاد به «%(name)s» تغییر کرده است. اگر همین را می‌خواهید، "
            "دوباره متصل کنید."
        )
        raise WatchServiceError(
            "offer_changed_since_review", text % {"name": f"\u2068{item.name}\u2069"}
        )
    if any(link.supplier_item_id == item.pk for link in links):
        raise WatchServiceError(
            "already_linked", gettext("این پیشنهاد قبلاً به این پلن متصل شده است.")
        )
    link = PlanSupplierLink(
        plan=plan, supplier_item=item, priority=links[-1].priority + 1 if links else 1
    )
    _reset_price_baseline(link, now=now)
    comparison = compare_plan_and_offer(link, plan)
    if not comparison.hard_issues and not comparison.differences:
        _confirm(link, user=user, now=now)
    link.save()
    links = list(plan_links([plan.pk]))
    _settle_plan(plan, state, links, now=now)
    return next(one for one in links if one.pk == link.pk)


@dataclass(frozen=True)
class HandOffer:
    """What the operator types of a page they buy from themselves."""

    url: str
    price: Decimal
    currency: str
    has_it: bool = True


# What stands first in a Telegram link and is an account: not an invitation or a private channel.
_ACCOUNT = re.compile(r"(?!joinchat$)[A-Za-z]\w{3,31}", re.ASCII)


def _seller_of(url: str) -> tuple[str, str]:
    """Who sells on a page: the site, or the account on Telegram. A supplier's address, as the
    operator writes it, is read the same way."""
    if url.startswith("@"):
        url = f"t.me/{url[1:]}"
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
    except ValueError:  # What is written there is free text.
        return "", SupplierSnapshot.Kind.WEBSITE
    handle = (parts.hostname or "").removeprefix("www.")
    if handle not in {"t.me", "telegram.me"}:
        return handle[:120], SupplierSnapshot.Kind.WEBSITE
    path = parts.path.strip("/").split("/")
    if _ACCOUNT.fullmatch(path[0]):
        return f"@{path[0]}", SupplierSnapshot.Kind.TELEGRAM_BOT
    return "/".join([handle, *path[:2]])[:120], SupplierSnapshot.Kind.WEBSITE


def _hand_supplier(url: str) -> SupplierSnapshot:
    """The supplier behind a page the operator buys from. The name and the address on its own page
    are the operator's to change, so it is known by the pages it already sells on."""
    handle, kind = _seller_of(url)

    def is_theirs(address: str) -> bool:
        return _seller_of(address)[0].lower() == handle.lower()

    # Two of these at once would make the site twice.
    supplier_feed._get_or_create_locked_settings()
    pages = SupplierItem.objects.exclude(purchase_url="").order_by("pk")
    for supplier_id, page in pages.values_list("supplier_id", "purchase_url"):
        if is_theirs(page):
            return SupplierSnapshot.objects.defer("items", "avatar_data").get(pk=supplier_id)
    found = SupplierSnapshot.objects.defer("items", "avatar_data").filter(
        catalog_mode=SupplierSnapshot.CatalogMode.MANUAL
    )
    for supplier in found.order_by("pk"):
        if is_theirs(supplier.handle) and not supplier_feed.is_api_configured_for(supplier.key):
            return supplier
    return supplier_feed.create_supplier(display_name=handle, kind=kind, handle=handle)


def _write_hand_offer(item: SupplierItem, offer: HandOffer, *, now: datetime) -> None:
    item.purchase_url = offer.url
    item.name = offer.url.split("://", 1)[-1]
    item.price_amount = offer.price
    item.price_currency = offer.currency
    item.usd_equivalent_price = None if offer.currency == supplier_feed.TOMAN else offer.price
    item.stock_status = "in_stock" if offer.has_it else "out_of_stock"
    item.last_seen_at = now
    item.save()


def _refuse_same_page(
    links: Iterable[PlanSupplierLink], url: str, *, but: int | None = None
) -> None:
    if any(link.supplier_item.purchase_url == url and link.pk != but for link in links):
        raise WatchServiceError(
            "already_linked", gettext("این صفحه قبلاً به این پلن اضافه شده است.")
        )


@transaction.atomic
def add_hand_link(plan_id: int, offer: HandOffer, *, user: Any) -> PlanSupplierLink:
    """Give a plan a supplier without a list, after those it has: the operator says what it asks
    and whether it has any, and buys there as from any other."""
    product_id = Plan.objects.filter(pk=plan_id).values_list("product_id", flat=True).first()
    if product_id is None:
        raise WatchServiceError("plan_not_found", gettext("پلن انتخاب‌شده را پیدا نکردیم."))
    now = timezone.now()
    supplier = _hand_supplier(offer.url)
    plan, state, links = _lock_plan(plan_id, product_id)
    _refuse_same_page(links, offer.url)
    item = SupplierItem(
        supplier=supplier, product_id=f"hand-{secrets.token_hex(8)}", is_active=False
    )
    _write_hand_offer(item, offer, now=now)
    link = PlanSupplierLink(
        plan=plan, supplier_item=item, priority=links[-1].priority + 1 if links else 1
    )
    _reset_price_baseline(link, now=now)
    _confirm(link, user=user, now=now)
    link.save()
    links = list(plan_links([plan.pk]))
    _settle_plan(plan, state, links, now=now)
    return next(one for one in links if one.pk == link.pk)


@transaction.atomic
def set_hand_offer(link_id: int, offer: HandOffer, *, user: Any) -> PlanSupplierLink:
    """Write a new page, price or stock of a supplier the operator keeps by hand."""
    now = timezone.now()
    supplier = _hand_supplier(offer.url)
    link, plan, state, links = _lock_link(link_id)
    item = link.supplier_item
    if not item.is_by_hand:
        raise WatchServiceError(
            "not_by_hand", gettext("قیمت و موجودی این پیشنهاد از فهرست تأمین‌کننده می‌آید.")
        )
    _refuse_same_page(links, offer.url, but=link.pk)
    item.supplier = supplier
    _write_hand_offer(item, offer, now=now)
    _reset_price_baseline(link, now=now)
    _confirm(link, user=user, now=now)
    link.save()
    _settle_plan(plan, state, links, now=now)
    return link


@transaction.atomic
def set_buys_cheapest(plan_id: int, value: bool) -> None:
    """Buy a plan from the cheapest supplier that has it, or again in the operator's order."""
    product_id = Plan.objects.filter(pk=plan_id).values_list("product_id", flat=True).first()
    if product_id is None:
        raise WatchServiceError("plan_not_found", gettext("پلن انتخاب‌شده را پیدا نکردیم."))
    plan, state, links = _lock_plan(plan_id, product_id)
    plan.buys_cheapest = value
    plan.save(update_fields=["buys_cheapest"])
    if links:
        _settle_plan(plan, state, links, now=timezone.now())


@transaction.atomic
def verify_plan_link(
    link_id: int,
    *,
    user: Any,
    note: str = "",
    expected_offer_fingerprint: str | None = None,
    expected_promise_fingerprint: str | None = None,
) -> PlanSupplierLink:
    """Take an offer for a plan although the two differ, or after the offer has changed."""
    now = timezone.now()
    link, plan, state, links = _lock_link(link_id)
    if expected_offer_fingerprint not in (None, compute_offer_fingerprint(link.supplier_item)):
        raise WatchServiceError(
            "offer_changed_since_review",
            gettext("این پیشنهاد عوض شده است. صفحه را دوباره باز کنید."),
        )
    if expected_promise_fingerprint not in (None, compute_promise_fingerprint(link, plan)):
        raise WatchServiceError(
            "promise_changed_since_review",
            gettext("محصول یا پلن عوض شده است. صفحه را دوباره باز کنید."),
        )
    comparison = compare_plan_and_offer(link, plan)
    if comparison.hard_issues:
        raise WatchServiceError(*comparison.hard_issues[0])
    _confirm(link, user=user, note=note or "", now=now)
    _reset_price_baseline(link, now=now)
    link.save()
    _put_link_alerts_away(link, now=now)
    _settle_plan(plan, state, links, now=now)
    return link


@transaction.atomic
def set_link_terms(
    link_id: int, terms: dict[str, Any], *, seen: str, user: Any = None
) -> PlanSupplierLink:
    """What the shop promises while it buys from this supplier. ``seen`` is `terms_mark` of the
    page it was written on."""
    link, plan, state, links = _lock_link(link_id)
    changed = [n for n in Plan.SUPPLIER_TERMS if terms.get(n) != link.terms.get(n)]
    if not changed:
        return link  # The same save, sent twice.
    if seen != terms_mark(link):
        raise WatchServiceError(
            "terms_changed",
            gettext(
                "شرایط این تأمین‌کننده در همین فاصله عوض شده بود و نوشته‌ی شما ذخیره نشد. "
                "شرایط فعلی را ببینید و اگر لازم است دوباره تغییرش دهید."
            ),
        )
    was_confirmed = link.verified_promise_fingerprint == compute_promise_fingerprint(link, plan)
    is_last_used = bool(link.terms) and plan.supplier_terms == link.terms
    if state.current_link_id == link.pk or (state.current_link_id is None and is_last_used):
        # `_follow` leaves them alone where none fits or a loss can't be counted.
        plan.supplier_terms = terms
        Plan.objects.filter(pk=plan.pk).update(supplier_terms=terms)
    link.terms = terms
    if was_confirmed:
        # The operator's word about an offer stands: these terms are theirs too.
        link.verified_promise_fingerprint = compute_promise_fingerprint(link, plan)
    link.save(update_fields=["terms", "verified_promise_fingerprint", "updated_at"])
    _settle_plan(plan, state, links, now=timezone.now())
    _log_terms(plan, link, changed, user=user)
    return link


def terms_mark(link: PlanSupplierLink) -> str:
    return hashlib.sha256(_canonical_json(link.terms).encode("utf-8")).hexdigest()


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


@transaction.atomic
def set_primary_link(link_id: int) -> PlanSupplierLink:
    link, plan, state, links = _lock_link(link_id)
    links = [link, *(one for one in links if one is not link)]
    _normalize_priorities_locked(links)
    _settle_plan(plan, state, links, now=timezone.now())
    return link


@transaction.atomic
def move_plan_link(link_id: int, direction: str) -> PlanSupplierLink:
    if direction not in {"up", "down"}:
        raise WatchServiceError("invalid_direction", gettext("انتخاب جابه‌جایی درست نیست."))
    link, plan, state, links = _lock_link(link_id)
    place = links.index(link)
    other = place - 1 if direction == "up" else place + 1
    if 0 <= other < len(links):
        links[place], links[other] = links[other], links[place]
        _normalize_priorities_locked(links)
        _settle_plan(plan, state, links, now=timezone.now())
    return link


@transaction.atomic
def remove_plan_link(link_id: int) -> None:
    link, plan, state, links = _lock_link(link_id)
    _drop_links(plan, state, links, [link])


def _drop_links(
    plan: Plan,
    state: PlanWatchState,
    links: list[PlanSupplierLink],
    dropped: Sequence[PlanSupplierLink],
) -> None:
    """Take these off the plan and settle it once, by what is left: an offer that goes as well
    must not lend it a cost for a moment, which a least profit would keep in the price."""
    now = timezone.now()
    for link in dropped:
        links.remove(link)
        _put_link_alerts_away(link, now=now)
        if link.pk == state.current_link_id:
            state.current_link = None
        link.delete()
        if link.supplier_item.is_by_hand:
            link.supplier_item.delete()
    if plan.supplier_terms and plan.supplier_terms not in [link.terms for link in links]:
        # They go with the supplier they came from, also where no other can take its place yet.
        plan.supplier_terms = {}
        Plan.objects.filter(pk=plan.pk).update(supplier_terms={})
    if links:
        # The last count stays until one of the others is known to have it: without one the plan
        # would be sold without end, and a stopped sale would start.
        _normalize_priorities_locked(links)
        _settle_plan(plan, state, links, now=now)
        return
    # With none left the stock and the cost are the operator's own again.
    plan.end_stopgap_cost()
    plan.sale_price = pricing.with_least_profit(plan, plan.sale_price, plan.cost_price)
    Plan.objects.filter(pk=plan.pk).update(
        supplier_stock=None,
        supplier_terms={},
        cost_price=plan.cost_price,
        cost_before_stopgap=None,
        sale_price=plan.sale_price,
    )
    # The row stays, so that its count of episodes never repeats and an alert of a later outage
    # is never taken for one that was already sent.
    state.supply_state, state.margin_state = UNDECIDED, PlanWatchState.MarginState.UNKNOWN
    state.accepted_cost = state.supplier_total = None
    state.save(
        update_fields=[
            "supply_state",
            "margin_state",
            "current_link",
            "accepted_cost",
            "supplier_total",
            "updated_at",
        ]
    )
    _put_supply_alerts_away([plan], now=now)


def remove_supplier_links(supplier_id: int) -> None:
    """Take every offer of a supplier off its plans. Called while locks 1 -> 2 are held."""
    links = PlanSupplierLink.objects.filter(supplier_item__supplier_id=supplier_id)
    pairs = dict(links.order_by("plan_id").values_list("plan_id", "plan__product_id"))
    # All of them first and in order, as whoever settles several plans at once takes them.
    list(Product.objects.select_for_update().filter(pk__in=set(pairs.values())).order_by("pk"))
    plans = Plan.objects.select_for_update(of=("self",)).filter(pk__in=pairs).order_by("pk")
    # As they are now: a plan may have gone or moved while this waited for it.
    for held in list(plans):
        plan, state, rows = _lock_plan(held.pk, held.product_id)
        own = [row for row in rows if row.supplier_item.supplier_id == supplier_id]
        is_empty = plan.supplier_stock == 0  # A row that ran out may name any price.
        if len(own) > 1 and plan.cost_before_stopgap is not None and not is_empty:
            # The cost to go back to may be that of an offer which goes too, and one dearer than
            # the offer in use would raise a price that has a least profit, for good.
            plan.cost_before_stopgap = min(plan.cost_before_stopgap, plan.cost_price)
        if own:
            _drop_links(plan, state, rows, own)


def _iso_or_none(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _dec_or_none(value: Decimal | None) -> str | None:
    return str(value) if value is not None else None


def _price_fields(plan: Plan, *, at: datetime) -> dict[str, Any]:
    """The prices of a plan as the price form shows them, its cost included."""
    return {
        "plan_id": plan.pk,
        "product_id": plan.product_id,
        "cost_price": str(plan.cost_price),
        "sale_price": str(plan.sale_price),
        "min_profit": _dec_or_none(plan.min_profit),
        "promo_price": _dec_or_none(plan.promo_price),
        "promo_starts_at": _iso_or_none(plan.promo_starts_at),
        "promo_ends_at": _iso_or_none(plan.promo_ends_at),
        "price_confirmed_at": _iso_or_none(plan.price_confirmed_at),
        "promo_is_open": plan.promo_window_open_at(at),
    }


def build_price_token(plan: Plan, *, at: datetime | None = None) -> str:
    """Sign the prices the operator is looking at, so that a form left open changes no newer ones."""
    return signing.dumps(_price_fields(plan, at=at or timezone.now()), salt=PRICE_TOKEN_SALT)


def with_newer_prices(submitted: dict[str, str], token: str, plan: Plan) -> dict[str, str]:
    """The boxes of a page left open that nobody touched, with the plan's present prices in them:
    sent once more, the old ones would undo what has happened since."""
    seen = signing.loads(token, salt=PRICE_TOKEN_SALT)
    fresh = dict(submitted)
    for box, name in (
        ("new_sale_price", "sale_price"),
        ("new_min_profit", "min_profit"),
        ("new_promo_price", "promo_price"),
    ):
        # A page from before a box was added names none.
        shown = "" if seen.get(name) is None else str(int(Decimal(seen[name])))
        if submitted[box].strip() == shown:
            now_is = getattr(plan, name)
            fresh[box] = "" if now_is is None else str(int(now_is))
    return fresh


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
LINK_TERMS = "شرایط تأمین‌کننده‌ی"
MIN_PROFIT = "حداقل سود"
APPROVED_LOSS = "تأیید فروش با ضرر"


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
        hidden += (APPROVED_COST, MIN_PROFIT, APPROVED_LOSS)
    for entry in message:
        changed = entry.get("changed") if isinstance(entry, dict) else None
        if isinstance(changed, dict) and isinstance(changed.get("fields"), list):
            # The key stays even when empty: LogEntry.get_change_message reads it.
            changed["fields"] = [f for f in changed["fields"] if not str(f).startswith(hidden)]
    return json.dumps(message, ensure_ascii=False)


def _log_terms(plan: Plan, link: PlanSupplierLink, changed: Sequence[str], *, user: Any) -> None:
    """Says which supplier by its place: whoever sees a plan reads its history, and the name is
    the owner's alone (ADR-0014)."""
    if getattr(user, "pk", None) is None:
        return
    with translation.override("fa"):  # The names on the form.
        names = "، ".join(
            str(cast(Any, Plan._meta.get_field(name)).verbose_name) for name in changed
        )
        said = f"{LINK_TERMS} {formatting.to_panel_digits(link.priority)}: {names}"
    LogEntry.objects.log_actions(
        user_id=user.pk,
        queryset=Plan.objects.filter(pk=plan.pk),
        action_flag=CHANGE,
        change_message=json.dumps([{"changed": {"fields": [said]}}], ensure_ascii=False),
        single_object=True,
    )


# A plan as it was before its price went up, and as it is.
type Raises = dict[int, tuple[Decimal, Plan]]


@contextmanager
def noted_raises(user: Any, *plan_ids: int | None) -> Iterator[Raises]:
    """The plans, of these or of all, whose price goes up inside, by their keys, each with its old
    price. A price that was up for the time being and has come to stay counts from the plan's own.

    Only a least profit raises a price, and it stays up when what raised it is taken back. So the
    page that asked for it says the old price, and the plan's history keeps it."""
    least = Plan.objects.exclude(min_profit=None).select_related("product").order_by("pk")
    if plan_ids:
        least = least.filter(pk__in=[pk for pk in plan_ids if pk])
    before = {plan.pk: plan for plan in least}
    raised: Raises = {}
    yield raised
    for plan in least.all():
        was = before.get(plan.pk)
        if was is None:
            continue
        if plan.effective_price > was.effective_price:
            raised[plan.pk] = (was.effective_price, plan)
        elif plan.sale_price > was.sale_price:
            raised[plan.pk] = (was.sale_price, plan)
        else:
            continue
        # One that is up for the time being comes down by itself.
        if plan.sale_price != was.sale_price:
            log_price_change(
                user=user,
                plan=plan,
                old_sale=was.sale_price,
                old_least=was.min_profit,
                old_promo=was.promo_price,
                accepted_loss=False,
            )


def log_price_change(
    *,
    user: Any,
    plan: Plan,
    old_sale: Decimal,
    old_least: Decimal | None,
    old_promo: Decimal | None,
    accepted_loss: bool,
) -> None:
    if getattr(user, "pk", None) is None:
        return
    with translation.override(None):
        fields = [
            f"قیمت فروش از {formatting.panel_toman(old_sale)} به {formatting.panel_toman(plan.sale_price)}",
            f"{APPROVED_COST} در همان لحظه: {formatting.panel_toman(plan.cost_price)}",
        ]
        for label, was, now_is in (
            (MIN_PROFIT, old_least, plan.min_profit),
            ("قیمت تخفیفی", old_promo, plan.promo_price),
        ):
            if was != now_is:
                said = ["خالی" if p is None else formatting.panel_toman(p) for p in (was, now_is)]
                fields.append(f"{label} از {said[0]} به {said[1]}")
        if accepted_loss:
            fields.append(APPROVED_LOSS)
        LogEntry.objects.log_actions(
            user_id=user.pk,
            queryset=Plan.objects.filter(pk=plan.pk),
            action_flag=CHANGE,
            change_message=json.dumps([{"changed": {"fields": fields}}], ensure_ascii=False),
            single_object=True,
        )
        LogEntry.objects.create(
            user_id=user.pk,
            content_type=ContentType.objects.get_for_model(Product),
            object_id=str(plan.product_id),
            object_repr=str(plan.product)[:200],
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


@transaction.atomic
def save_sale_price(
    *,
    plan_id: int,
    token: str,
    user: Any,
    new_sale_price: Decimal,
    min_profit: Decimal | None,
    promo_action: str = "keep",
    new_promo_price: Decimal | None = None,
    confirm_loss: Decimal | None = None,
) -> Plan:
    """Set what a plan sells for. What it costs is its supplier's word and is not asked here.

    A price under the cost needs ``confirm_loss``, the price whose loss the operator was shown
    and agreed to; a lower one is asked about again. The word then holds for costs up to this
    one: past it, or after the next price, the sale stops again (`evaluate_plan_supply`).
    """
    try:
        seen = signing.loads(token, salt=PRICE_TOKEN_SALT, max_age=PRICE_TOKEN_MAX_AGE_SECONDS)
    except signing.SignatureExpired:
        raise StaleApprovalError(
            "token_expired",
            gettext(
                "این صفحه مدت زیادی باز مانده است. دوباره بازش کنید و قیمت را از نو وارد کنید."
            ),
        ) from None
    except signing.BadSignature:
        seen = None
    if not isinstance(seen, dict) or seen.get("plan_id") != plan_id:
        raise StaleApprovalError(
            "invalid_token",
            gettext("این صفحه قدیمی شده است. دوباره بازش کنید."),
        )
    if promo_action not in {"keep", "update", "clear"}:
        raise ApprovalValidationError(
            "invalid_promo_action", gettext("یکی از گزینه‌های تخفیف را انتخاب کنید.")
        )

    plan, state, links = _lock_plan(plan_id, seen["product_id"])
    # Read after the locks: a discount can start or end while this waits for them.
    now = timezone.now()
    if _price_fields(plan, at=now) != seen:
        raise StaleApprovalError(
            "plan_changed",
            gettext(
                "قیمت تأمین، قیمت فروش، حداقل سود یا تخفیف این پلن در همین فاصله عوض شده است. "
                "مبلغ‌ها را دوباره ببینید و ثبت کنید."
            ),
        )
    if new_sale_price <= 0:
        raise ApprovalValidationError("invalid_sale", gettext("قیمت فروش باید بیشتر از صفر باشد."))
    old_sale, old_least, old_promo = plan.sale_price, plan.min_profit, plan.promo_price
    plan.sale_price, plan.min_profit = new_sale_price, min_profit
    if promo_action == "clear":
        plan.promo_price = plan.promo_starts_at = plan.promo_ends_at = None
    elif promo_action == "update":
        if new_promo_price is None or new_promo_price <= 0:
            raise ApprovalValidationError(
                "invalid_promo", gettext("قیمت تخفیفی جدید را بیشتر از صفر وارد کنید.")
            )
        plan.promo_price = new_promo_price
    if plan.promo_price is not None and plan.promo_price >= new_sale_price:
        raise ApprovalValidationError(
            "promo_above_sale",
            (
                gettext("قیمت تخفیفی باید کمتر از قیمت فروش باشد.")
                if promo_action == "update"
                else gettext(
                    "قیمت تخفیفی باید از قیمت فروش جدید کمتر باشد. آن را کمتر کنید "
                    "یا تخفیف را حذف کنید."
                )
            ),
        )

    price = pricing.effective_price(plan, at=now)
    # A discount that starts later is not in the price of this moment, and stops the sale then.
    coming = (
        plan.promo_price
        if plan.promo_starts_at is not None and plan.promo_starts_at > now
        else None
    )
    lowest = min(price, price if coming is None else coming)
    cost_price = plan.cost_price
    if min_profit is None and old_least is not None:
        cost_price = cost_without_least_profit(plan, sale=plan.sale_price, promo=plan.promo_price)
    at_a_loss = lowest < cost_price and min_profit is None
    if at_a_loss and (confirm_loss is None or lowest < confirm_loss):
        cost = {"cost": formatting.panel_toman(cost_price)}
        if price >= cost_price:
            message = gettext(
                "تخفیف این پلن هنوز شروع نشده، ولی قیمت تخفیفی از قیمت تأمین "
                "(%(cost)s) کمتر است. آن را بیشتر کنید، یا اگر عمداً با ضرر "
                "می‌فروشید، تیک بالای «ذخیره‌ی قیمت» را بزنید."
            )
        elif price == new_sale_price:
            message = gettext(
                "قیمت فروش کمتر از قیمت تأمین (%(cost)s) است. قیمت فروش را بیشتر "
                "کنید، یا اگر عمداً با ضرر می‌فروشید، تیک بالای «ذخیره‌ی قیمت» را "
                "بزنید."
            )
        else:
            message = gettext(
                "قیمت با تخفیف کمتر از قیمت تأمین (%(cost)s) است. تخفیف را اصلاح یا "
                "حذف کنید، یا اگر عمداً با ضرر می‌فروشید، تیک بالای «ذخیره‌ی قیمت» "
                "را بزنید."
            )
        raise ApprovalValidationError("loss_confirmation_required", message % cost)

    plan.price_confirmed_at = now
    plan.validate_constraints()
    plan.save(
        update_fields=[
            "sale_price",
            "min_profit",
            "promo_price",
            "promo_starts_at",
            "promo_ends_at",
            "price_confirmed_at",
        ]
    )
    state.accepted_cost = cost_price if at_a_loss else None
    state.save(update_fields=["accepted_cost", "updated_at"])
    SupplierAlert.objects.filter(
        plan=plan,
        kind__in=[SupplierAlert.Kind.PRICE_HIKE, SupplierAlert.Kind.PRICE_DROP],
        acknowledged_at__isnull=True,
    ).update(acknowledged_at=now)
    if links:
        _settle_plan(plan, state, links, now=now)
    log_price_change(
        user=user,
        plan=plan,
        old_sale=old_sale,
        old_least=old_least,
        old_promo=old_promo,
        accepted_loss=at_a_loss,
    )
    return plan


def enqueue_due_linked_refreshes(*, now: datetime | None = None) -> list[SupplierRefreshJob]:
    """Queue a refresh of every supplier with a linked plan whose last one is an interval ago,
    or a few minutes ago when it failed in a way that may pass.

    Drafts count too: a product goes on sale with the cost its supplier has on that day.
    """
    ref = now or timezone.now()
    settings_row = _settings_row()
    interval = settings_row.watch_interval_minutes
    linked = PlanSupplierLink.objects.values_list("supplier_item__supplier_id")
    snapshots = list(
        SupplierSnapshot.objects.defer("items", "avatar_data")
        .filter(pk__in=linked, key__in=supplier_feed.configured_connections())
        .order_by(F("last_attempted_at").asc(nulls_first=True), "sort_order", "id")
    )
    # Enough a minute for all of them to have their turn within one interval.
    most = max(
        int(getattr(settings, "SUPPLIER_WORKER_THREADS", 2)),
        math.ceil(len(snapshots) / interval) + 1,
    )
    # The minute's own work, the alerts among it, waits in the same queue as these.
    most -= SupplierRefreshJob.objects.filter(status=SupplierRefreshJob.Status.QUEUED).count()
    batch_id = uuid.uuid4().hex
    queued: list[SupplierRefreshJob] = []
    for snap in snapshots:
        if len(queued) >= most:
            break
        if snap.retry_after_until is not None and snap.retry_after_until > ref:
            continue
        if supplier_feed._has_active_claim(snap, ref):
            continue
        wait = timedelta(minutes=interval)
        if _may_pass(snap, snap.last_error_code, snap.last_error_at):
            wait = min(wait, PASSING_FAILURE_RETRY)
        if snap.last_attempted_at is not None and (
            timedelta() <= ref - snap.last_attempted_at < wait
        ):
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


def _tell_of_old_lists(*, now: datetime) -> int:
    """Say once of every list that it has grown old, however often its supplier has failed since.
    A plan without another supplier is still sold by it."""
    linked = PlanSupplierLink.objects.filter(
        plan__product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE]
    )
    created = 0
    for supplier in (
        SupplierSnapshot.objects.defer("items", "avatar_data")
        .filter(pk__in=linked.values("supplier_item__supplier_id"))
        .filter(fetched_at__lt=now - supplier_feed.STALE_AFTER)
        .order_by("pk")
    ):
        if supplier.fetched_at is None or not _is_silent(supplier, now=now):
            continue
        reason = supplier_feed.explain_error(
            supplier.last_error_code or "not_configured", supplier.last_error_detail
        )
        title = f"فهرست این تأمین‌کننده بیشتر از شش ساعت است که به‌روز نشده: {supplier.label}"
        alert = _record_alert(
            dedupe_key=f"supplier:{supplier.pk}:stale:{int(supplier.fetched_at.timestamp())}",
            kind=SupplierAlert.Kind.SUPPLIER_STALE,
            severity=SupplierAlert.Severity.URGENT,
            silent=False,
            supplier=supplier,
            title=title,
            body_html=_format_alert_body(
                headline=title,
                lines=[
                    f"خطا: {reason}",
                    "پلنی که جایگزین ندارد، هنوز با همان قیمت و موجودی قبلی فروخته می‌شود.",
                    "قیمت و موجودی امروز را از خود تأمین‌کننده بپرسید.",
                ],
                panel_url=panel_url("admin:catalog_product_supplier_watch"),
                kind=SupplierAlert.Kind.SUPPLIER_STALE,
            ),
            now=now,
        )
        if alert is not None:
            created += 1
            # So that its return is told as well.
            SupplierSnapshot.objects.filter(
                pk=supplier.pk, fetched_at=supplier.fetched_at, unverified_alerted_at=None
            ).update(unverified_alerted_at=now)
    return created


def evaluate_periodic_watch_conditions(*, now: datetime | None = None) -> int:
    """Settle every linked plan for what moves without a refresh: a discount that starts or ends,
    an order that is placed, paid for or cancelled, a supplier silent for too long."""
    ref = now or timezone.now()
    created = _tell_of_old_lists(now=ref)
    with transaction.atomic():
        return created + _lock_and_settle_plans(
            set(PlanSupplierLink.objects.values_list("plan_id", flat=True)), now=ref
        )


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


def _is_overtaken(alert: SupplierAlert) -> bool:
    """Whether the operator has a newer word on how the same plan is supplied."""
    family = f"plan:{alert.plan_id}:supply:"
    newer = SupplierAlert.objects.filter(
        plan=alert.plan_id, pk__gt=alert.pk, dedupe_key__startswith=family
    )
    return alert.dedupe_key.startswith(family) and newer.exists()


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
            is_answered = row.acknowledged_at is not None and row.acknowledged_at > row.created_at
            if row.retry_attempts >= ALERT_MAX_AUTO_ATTEMPTS or (
                # "The sale has stopped" must not arrive after "the sale is on again", nor the
                # other way round: good news is born answered, so only a newer word tells.
                row.retry_attempts
                and (is_answered or _is_overtaken(row))
            ):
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


def acknowledge_alerts(up_to: int) -> int:
    """Put every alert away that was there when the page was opened, and none raised since."""
    unread = SupplierAlert.objects.filter(acknowledged_at__isnull=True, pk__lte=up_to)
    return unread.update(acknowledged_at=timezone.now())


def manual_retry_alert(alert_id: int) -> SupplierAlert:
    if not _telegram_configured():
        raise WatchServiceError(
            "telegram_not_configured",
            gettext(
                "هشدارها به تلگرام فرستاده نمی‌شود، چون تنظیمات ربات یا کانال در سرور کامل نیست."
            ),
        )
    now = timezone.now()
    with transaction.atomic():
        row = SupplierAlert.objects.select_for_update().filter(pk=alert_id).first()
        if row is None:
            raise WatchServiceError("alert_not_found", gettext("این هشدار را پیدا نکردیم."))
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
