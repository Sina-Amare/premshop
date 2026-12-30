"""Owner-only Unfold panel views for multi-supplier catalogs, offers, and changes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from itertools import groupby
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q, Subquery
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.utils.html import format_html, format_html_join
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierItem,
    SupplierItemChange,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.core import formatting, workers
from apps.core.admin_return import place_name
from apps.core.form_snapshot import CHANGED
from apps.core.panel_files import PanelFileInput
from apps.core.panel_links import read_return_to, safe_panel_path, with_return_to

PAGE_SIZE = 60
# A rate that moves further than this in one save is more often a missing zero than a market.
LARGE_RATE_CHANGE_PERCENT = 30
# How many raised prices a notice names; every one of them is in its plan's history.
RAISED_SHOWN = 10

SORT_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("supplier", _("ترتیب فهرست تأمین‌کننده")),
    ("cheapest_available", _("ارزان‌ترین‌های موجود و به‌روز")),
    ("sold", _("بیشترین فروش")),
    ("price_asc", _("ارزان‌ترین")),
    ("price_desc", _("گران‌ترین")),
    ("stock", _("بیشترین موجودی")),
    ("name", _("نام پیشنهاد")),
)
OFFER_SORT_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("cheapest_available", _("ارزان‌ترین‌های موجود و به‌روز")),
    ("price_asc", _("ارزان‌ترین")),
    ("price_desc", _("گران‌ترین")),
    ("sold", _("بیشترین فروش")),
    ("stock", _("بیشترین موجودی")),
    ("name", _("نام پیشنهاد")),
    ("supplier", _("ترتیب فهرست تأمین‌کننده")),
)
SORT_KEYS = {key for key, _ in SORT_OPTIONS}
# Only while a plan is being given a supplier: there the plan says what a good offer is.
MATCH_SORT_OPTION: tuple[str, Any] = ("match", _("نزدیک‌ترین به این پلن"))

STOCK_FILTER_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی وضعیت‌های موجودی")),
    ("available", _("موجود یا تحویل دستی")),
    ("in_stock", _("موجود با تعداد مشخص")),
    ("manual", _("تحویل دستی")),
    ("out_of_stock", _("ناموجود")),
    ("unknown", _("موجودی نامشخص")),
)
STOCK_FILTER_KEYS = {key for key, _ in STOCK_FILTER_OPTIONS}

CHANGE_KIND_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی تغییرات")),
    ("price_drop", _("کاهش قیمت")),
    ("price_hike", _("افزایش قیمت")),
    ("currency_changed", _("تغییر واحد پول")),
    ("restocked", _("بازگشت به موجودی")),
    ("out_of_stock", _("ناموجود شد")),
    ("added", _("پیشنهاد جدید")),
    ("removed", _("حذف‌شده از فهرست")),
)
CHANGE_KIND_KEYS = {key for key, _ in CHANGE_KIND_OPTIONS}

CHANGE_DAYS_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی زمان‌ها")),
    ("1", _("۲۴ ساعت گذشته")),
    ("7", _("۷ روز گذشته")),
    ("30", _("۳۰ روز گذشته")),
    ("90", _("۹۰ روز گذشته")),
)
CHANGE_DAYS_KEYS = {key for key, _ in CHANGE_DAYS_OPTIONS}

FILTER_QUERY_KEYS = (
    "section",
    "q",
    "stock",
    "length",
    "warranty",
    "type",
    "linked",
    "sort",
    "page",
)
_FILTER_DEFAULTS = {
    "section": "all",
    "q": "",
    "stock": "all",
    "warranty": "all",
    "type": "all",
    "sort": "supplier",
}

FRESHNESS_LABELS: dict[str, Any] = {
    "fresh": _("به‌روز"),
    "stale": _("قدیمی (بیش از ۶ ساعت)"),
    "unverified": _("به‌روز نشد، فهرست قبلی"),
    "never": _("دریافت‌نشده"),
}
FRESHNESS_TONES: dict[str, str] = {
    "fresh": "done",
    "stale": "attention",
    "unverified": "attention",
    "never": "neutral",
}

CATALOG_MODE_LABELS: dict[str, Any] = dict(SupplierSnapshot.CatalogMode.choices)

CHANGE_TONES: dict[str, str] = {
    "price_drop": "done",
    "restocked": "done",
    "price_hike": "problem",
    "out_of_stock": "problem",
    "currency_changed": "attention",
    "added": "",
    "removed": "neutral",
}

JOB_STATUS_LABELS: dict[str, Any] = {
    "queued": _("در صف"),
    "running": _("در حال دریافت"),
    "succeeded": _("به‌روزرسانی انجام شد"),
    "failed": _("به‌روزرسانی ناموفق"),
}


def _private(response: HttpResponse) -> HttpResponse:
    patch_cache_control(
        response,
        private=True,
        no_store=True,
        no_cache=True,
        max_age=0,
        must_revalidate=True,
    )
    return response


def _require_owner(request: HttpRequest) -> None:
    if not (request.user.is_active and request.user.is_superuser):
        raise PermissionDenied


_BATCH_ID_RE = re.compile(r"^[0-9a-f]{32}$")


def _clean_batch_id(raw: str) -> str:
    candidate = (raw or "").strip().lower()
    return candidate if _BATCH_ID_RE.fullmatch(candidate) else ""


def _with_batch_param(url: str, batch_id: str) -> str:
    cleaned = _clean_batch_id(batch_id)
    if not cleaned:
        return url
    parts = urlsplit(url)
    # An empty search stays in the address: while a plan is in hand it means «every offer».
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "batch"]
    params.append(("batch", cleaned))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def _safe_return_url(raw: str, *, fallback: str) -> str:
    """A supply page's own address, or the fallback."""
    candidate = safe_panel_path(raw)
    supply_pages = (
        reverse("admin:catalog_product_supplier"),
        reverse("admin:catalog_product_supplier_offers").removesuffix("offers/"),
    )
    return candidate if candidate.startswith(supply_pages) else fallback


def _read_filters(request: HttpRequest, *, default_sort: str = "supplier") -> dict[str, str]:
    section = request.GET.get("section", "all").strip()
    if (
        section != "all"
        and section not in supplier_feed.SECTION_LABELS
        and section not in supplier_feed.LEGACY_SECTION_ALIASES
    ):
        section = "all"
    stock = request.GET.get("stock", "all").strip()
    if stock not in STOCK_FILTER_KEYS:
        stock = "all"
    warranty = request.GET.get("warranty", "all").strip()
    if warranty != "all" and warranty not in supplier_feed.WARRANTY_LABELS:
        warranty = "all"
    product_type = supplier_feed.sanitize_query_text(request.GET.get("type", "all"), max_len=64)
    if not product_type:
        product_type = "all"
    sort = request.GET.get("sort", default_sort).strip()
    if sort not in SORT_KEYS:
        sort = default_sort
    return {
        "section": section,
        "q": supplier_feed.clamp_search_query(request.GET.get("q", "")),
        "stock": stock,
        "warranty": warranty,
        "type": product_type,
        "sort": sort,
    }


def _redirect_with_filters(request: HttpRequest, *, supplier_key: str) -> HttpResponse:
    base = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": supplier_key})
    params: dict[str, Any] = {}
    for key in FILTER_QUERY_KEYS:
        raw = request.GET.get(key, "")
        cleaned = (
            supplier_feed.clamp_search_query(raw)
            if key == "q"
            else supplier_feed.sanitize_query_text(raw, max_len=64)
        )
        if cleaned:
            params[key] = cleaned
    # The product groups that were open, which the page's script keeps in the address.
    if opened := request.GET.getlist("open"):
        params["open"] = [supplier_feed.sanitize_query_text(key, max_len=64) for key in opened]
    address = f"{base}?{urlencode(params, doseq=True)}" if params else base
    return redirect(with_return_to(address, read_return_to(request)))


def _avatar_url(snapshot: SupplierSnapshot | None) -> str:
    if snapshot is None or not snapshot.avatar_sha256:
        return ""
    base = reverse("admin:catalog_product_supplier_avatar", kwargs={"supplier_key": snapshot.key})
    return f"{base}?v={snapshot.avatar_sha256[:12]}"


def _item_avatar_url(supplier_key: str, sha256: str) -> str:
    if not sha256:
        return ""
    base = reverse("admin:catalog_product_supplier_avatar", kwargs={"supplier_key": supplier_key})
    return f"{base}?v={sha256[:12]}"


def _rate_i18n_payload() -> dict[str, Any]:
    return {
        "currency": gettext("تومان"),
        "invalidRate": gettext("نرخ تتر را به تومان و بدون اعشار وارد کنید، مثل ۹۵,۰۰۰."),
        "dirShowingPattern": gettext("نمایش %(shown)s از %(total)s تأمین‌کننده"),
        "batchProgressPattern": gettext("در حال به‌روزرسانی، %(done)s از %(total)s انجام شد"),
        "batchWaitingPattern": gettext("%(count)s فهرست در صف"),
        "refreshDoneMessage": gettext("به‌روزرسانی تمام شد."),
        "pollErrorText": gettext("صفحه را دوباره باز کنید تا وضعیت جدید را ببینید."),
        "pickerAllLabel": gettext("همه"),
        "pickerSelectedPattern": gettext("%(count)s انتخاب‌شده"),
        "showOffersPattern": gettext("نمایش %(count)s پیشنهاد"),
        "offersPattern": gettext("%(available)s از %(total)s"),
        "noOffers": gettext("بدون پیشنهاد"),
        "linkFailed": gettext(
            "مطمئن نیستیم تغییرتان ثبت شده باشد. صفحه را دوباره باز کنید و بررسی کنید."
        ),
        "listFailed": gettext("نتیجه‌ی جدید نرسید. فهرست زیر همان قبلی است."),
        "profit": gettext("سود"),
        "loss": gettext("ضرر"),
        "copied": gettext("کپی شد"),
        "copyLabel": gettext("کپی شناسه"),
        "copySummaryLabel": gettext("کپی خلاصه"),
        "retryLabel": gettext("تلاش دوباره"),
        "refreshLabel": gettext("به‌روزرسانی"),
        "retryDoneMessage": gettext("به‌روزرسانی انجام شد."),
        "retryFailedMessage": gettext("فهرست به‌روز نشد. فعلاً پیشنهادهای قبلی را می‌بینید."),
        "retryNetworkError": gettext("به‌روزرسانی شروع نشد، چون ارتباط با سرور قطع شد."),
        "retryReadyHint": gettext("فعلاً پیشنهادهای قبلی را می‌بینید."),
        "walletFailedLabel": gettext("به‌روز نشد، موجودی قبلی"),
        "walletUnavailableLabel": gettext("در دسترس نیست"),
        "walletUnsetLabel": gettext("ثبت نشده"),
        "english": formatting.panel_is_english(),
        "maxRate": supplier_feed.SupplierSnapshot.MAX_USDT_RATE_TOMAN,
    }


def _diff_chips(summary: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(summary, dict):
        return []
    if summary.get("baseline"):
        # Nothing has changed since a first list, but what could not be read is still missing.
        summary = {"skipped": summary.get("skipped")}
    chips: list[dict[str, str]] = []
    mapping = (
        ("price_drops", _("کاهش قیمت"), "done"),
        ("price_hikes", _("افزایش قیمت"), "problem"),
        ("currency_changed", _("تغییر واحد پول"), "attention"),
        ("restocked", _("بازگشت به موجودی"), "done"),
        ("out_of_stock", _("ناموجود شد"), "problem"),
        ("added", _("جدید"), "progress"),
        ("removed", _("حذف‌شده"), "neutral"),
        ("skipped", _("محصول ناخوانا"), "attention"),
    )
    for key, label, tone in mapping:
        count = int(summary.get(key, 0) or 0)
        if count > 0:
            chips.append(
                {
                    "label": f"{formatting.to_panel_digits(count)} {label}",
                    "tone": tone,
                }
            )
    return chips


def _format_requirements(reqs: dict[str, Any]) -> list[str]:
    chips: list[str] = []
    if reqs.get("customer_email"):
        chips.append(gettext("نیاز به ایمیل مشتری"))
    if reqs.get("customer_accounts"):
        chips.append(gettext("نیاز به شناسه‌ی اکانت مشتری"))
    if reqs.get("slot_months"):
        chips.append(gettext("انتخاب مدت اسلات"))
    if reqs.get("quantity_fixed") is not None:
        qty = formatting.to_panel_digits(reqs["quantity_fixed"])
        chips.append(f"{gettext('تعداد ثابت')}: {qty}")
    allowed = reqs.get("allowed_months")
    if isinstance(allowed, list) and allowed:
        months = formatting.panel_join(formatting.to_panel_digits(m) for m in allowed)
        chips.append(f"{gettext('ماه‌های مجاز')}: {months}")
    return chips


def _format_promotions(promos: list[dict[str, Any]]) -> list[str]:
    chips: list[str] = []
    for promo in promos:
        parts: list[str] = []
        if promo.get("min_qty") is not None:
            parts.append(
                f"{gettext('حداقل تعداد')}: {formatting.to_panel_digits(promo['min_qty'])}"
            )
        if promo.get("percent") is not None:
            parts.append(f"{gettext('تخفیف')}: {formatting.to_panel_digits(promo['percent'])}%")
        if promo.get("bonus_qty") is not None:
            parts.append(
                f"{gettext('تعداد هدیه')}: {formatting.to_panel_digits(promo['bonus_qty'])}"
            )
        if promo.get("unit_usd_price") is not None:
            # Isolated, so a price keeps its own order beside Persian words.
            parts.append(f"\u2066${promo['unit_usd_price']}\u2069")
        if promo.get("unit_local_price") is not None and promo.get("unit_local_currency"):
            local = supplier_feed.format_currency_amount(
                str(promo["unit_local_price"]), str(promo["unit_local_currency"])
            )
            parts.append(f"\u2066{local}\u2069")
        if parts:
            chips.append(" · ".join(parts))
        else:
            chips.append(str(promo.get("type", "")))
    return chips


def _decorate_item(item: dict[str, Any]) -> dict[str, Any]:
    item["supplier_avatar_url"] = _item_avatar_url(
        item["supplier_key"], item.get("supplier_avatar_sha256", "")
    )
    item["requirement_chips"] = _format_requirements(item.get("purchase_requirements", {}))
    item["promotion_chips"] = _format_promotions(item.get("promotions", []))
    item["history_url"] = (
        f"{reverse('admin:catalog_product_supplier_changes')}?"
        f"{urlencode({'supplier': item['supplier_key'], 'product_id': item['product_id']})}"
    )
    item["supplier_detail_url"] = reverse(
        "admin:catalog_product_supplier_detail", kwargs={"supplier_key": item["supplier_key"]}
    )
    if item.get("change_hint"):
        item["change_hint_label"] = str(
            supplier_feed.CHANGE_KIND_LABELS.get(item["change_hint"], "")
        )
    prefix_parts = [item["name"], item["supplier_label"], item["price_display"]]
    suffix_parts = [item["stock_label"], item["warranty_label"], f"ID: {item['product_id']}"]
    copy_prefix = " | ".join(part for part in prefix_parts if part)
    copy_suffix = " | ".join(part for part in suffix_parts if part)
    item["copy_summary_prefix"] = copy_prefix
    item["copy_summary_suffix"] = copy_suffix
    priced_prefix = (
        f"{copy_prefix} ({item['estimated_toman_display']})"
        if item.get("estimated_toman_display")
        else copy_prefix
    )
    item["copy_summary"] = f"{priced_prefix} | {copy_suffix}" if copy_suffix else priced_prefix
    return item


def _active_jobs_by_supplier() -> dict[int, SupplierRefreshJob]:
    jobs = SupplierRefreshJob.objects.filter(
        status__in=[SupplierRefreshJob.Status.QUEUED, SupplierRefreshJob.Status.RUNNING]
    ).order_by("-queued_at", "-id")
    by_supplier: dict[int, SupplierRefreshJob] = {}
    for job in jobs:
        by_supplier.setdefault(job.supplier_id, job)
    return by_supplier


def supplier_avatar_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str
) -> HttpResponse:
    """Serve one private supplier avatar exclusively to authenticated owners."""
    _require_owner(request)
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET", "HEAD"])
    payload = supplier_feed.get_supplier_avatar(supplier_key)
    if payload is None:
        raise Http404
    raw_bytes, mime = payload
    response = HttpResponse(raw_bytes if request.method == "GET" else b"", content_type=mime)
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response["Content-Disposition"] = "inline"
    return _private(response)


DIRECTORY_TABS: tuple[tuple[str, Any, str], ...] = (
    ("all", _("همه"), "total_suppliers"),
    ("attention", _("نیازمند بررسی"), "attention_count"),
    ("stale", _("قدیمی"), "stale_count"),
    ("fresh", _("به‌روز"), "fresh_count"),
    ("manual", _("ثبت دستی"), "manual_count"),
)
_DIR_STATUS_KEYS = {key for key, _label, _count in DIRECTORY_TABS}
DIRECTORY_SORTS: tuple[tuple[str, Any], ...] = (
    ("default", _("مشکل‌دارها اول")),
    ("name", _("نام")),
    ("items_desc", _("بیشترین پیشنهاد")),
    ("recent", _("جدیدترین به‌روزرسانی")),
)
_DIR_SORT_KEYS = {key for key, _label in DIRECTORY_SORTS}
# The order of «مشکل‌دارها اول»; the script on the page reads the rank from each row.
_DIR_BUCKET_RANKS = {"attention": 0, "stale": 1, "fresh": 2, "manual": 3}


def _directory_state(
    snapshot: SupplierSnapshot, *, api_connected: bool, freshness: str
) -> dict[str, str]:
    """One supplier's group in the directory, and the state its row shows."""
    if not api_connected:
        bucket, label, tone = "manual", _("ثبت دستی"), "neutral"
    elif snapshot.last_error_code:
        bucket, label, tone = "attention", _("به‌روز نشد"), "problem"
    elif freshness == "never":
        bucket, label, tone = "attention", _("دریافت‌نشده"), "attention"
    elif freshness == "stale":
        bucket, label, tone = "stale", _("قدیمی"), "attention"
    else:
        bucket, label, tone = "fresh", _("به‌روز"), "done"
    return {"status_bucket": bucket, "state_label": str(label), "state_tone": tone}


def _directory_rows(cards: list[dict[str, Any]], *, status: str, query: str, sort: str) -> int:
    """Sort the suppliers and mark the ones outside the filter; the number that stays visible.

    Every row is sent, so the script can filter while the operator types, and the page still
    answers its address without the script.
    """
    needle = supplier_feed.fold_for_match(query)
    for card in cards:
        card["rank"] = _DIR_BUCKET_RANKS[card["status_bucket"]]
        card["is_hidden"] = (status != "all" and card["status_bucket"] != status) or (
            bool(needle) and needle not in card["search_blob"]
        )
    if sort == "name":
        cards.sort(key=lambda card: supplier_feed.fold_for_match(card["label"]))
    elif sort == "items_desc":
        cards.sort(key=lambda card: -card["item_count"])
    elif sort == "recent":
        cards.sort(key=lambda card: -card["fetched_ts"])
    else:
        cards.sort(key=lambda card: card["rank"])
    return sum(1 for card in cards if not card["is_hidden"])


def _wants_json(request: HttpRequest) -> bool:
    accept = request.headers.get("Accept", "")
    return (
        "application/json" in accept or request.headers.get("X-Requested-With") == "XMLHttpRequest"
    )


def _supplier_wait_info(
    snapshot: SupplierSnapshot,
    active_job: SupplierRefreshJob | None,
    now: Any,
) -> tuple[int | None, str, Any | None]:
    if active_job is not None:
        return None, "active_job", None
    waits_until = supplier_feed.owner_waits_until(snapshot)
    if waits_until and waits_until > now:
        wait = max(1, int((waits_until - now).total_seconds()))
        return wait, "rate_limited", waits_until
    if snapshot.refresh_token and snapshot.refresh_expires_at and snapshot.refresh_expires_at > now:
        wait = max(1, int((snapshot.refresh_expires_at - now).total_seconds()))
        return wait, "refresh_in_progress", snapshot.refresh_expires_at
    if snapshot.last_attempted_at is not None:
        elapsed = (now - snapshot.last_attempted_at).total_seconds()
        if 0 <= elapsed < supplier_feed.COOLDOWN_SECONDS:
            wait = max(1, int(supplier_feed.COOLDOWN_SECONDS - elapsed + 0.999))
            return (
                wait,
                "cooldown",
                snapshot.last_attempted_at + timedelta(seconds=supplier_feed.COOLDOWN_SECONDS),
            )
    return None, "", None


def _supplier_recovery_meta(
    snapshot: SupplierSnapshot,
    *,
    active_job: SupplierRefreshJob | None,
    api_connected: bool,
    detail_url: str,
    now: Any,
) -> dict[str, Any]:
    wait_seconds, wait_reason, retry_after_at = _supplier_wait_info(snapshot, active_job, now)
    drop_review_url = f"{detail_url}#supplier-drop-review"
    fetched_at_display = (
        formatting.panel_moment(snapshot.fetched_at)
        if snapshot.fetched_at
        else str(_("هنوز دریافت نشده است"))
    )
    last_attempted_display = (
        formatting.panel_moment(snapshot.last_attempted_at) if snapshot.last_attempted_at else ""
    )
    last_error_at_display = (
        formatting.panel_moment(snapshot.last_error_at) if snapshot.last_error_at else ""
    )
    retry_after_display = formatting.panel_moment(retry_after_at) if retry_after_at else ""
    has_drop_confirm = snapshot.last_error_code == "suspicious_drop" and bool(
        supplier_feed.drop_warning_token(snapshot)
    )
    error_text = supplier_feed.snapshot_error(
        snapshot,
        wait_seconds=wait_seconds if snapshot.last_error_code == "rate_limited" else None,
    )

    if not api_connected:
        recovery_kind = "manual"
        next_action_kind = "none"
        next_action_label = ""
        next_action_hint = ""
    elif active_job is not None:
        recovery_kind = "active_job"
        next_action_kind = "pending"
        # The state beside it says that it waits; the button that cannot be pressed keeps its word.
        next_action_label = str(_("به‌روزرسانی"))
        next_action_hint = ""
    elif has_drop_confirm:
        recovery_kind = "suspicious_drop"
        next_action_kind = "drop_review"
        next_action_label = str(_("بررسی و تأیید فهرست جدید"))
        next_action_hint = str(_("فعلاً پیشنهادهای قبلی را می‌بینید."))
    elif wait_reason == "rate_limited" and wait_seconds is not None:
        recovery_kind = "rate_limited"
        next_action_kind = "wait"
        next_action_label = str(_("تلاش دوباره"))
        next_action_hint = gettext("از %(when)s می‌توانید دوباره امتحان کنید.") % {
            "when": retry_after_display
        }
    elif wait_reason == "cooldown" and wait_seconds is not None:
        recovery_kind = "cooldown"
        next_action_kind = "wait"
        next_action_label = (
            str(_("تلاش دوباره"))
            if snapshot.last_error_code or snapshot.fetched_at is None
            else str(_("به‌روزرسانی"))
        )
        next_action_hint = gettext("%(seconds)s ثانیه‌ی دیگر دوباره امتحان کنید.") % {
            "seconds": formatting.to_panel_digits(wait_seconds)
        }
    elif snapshot.last_error_code or snapshot.fetched_at is None:
        recovery_kind = "retryable_error"
        next_action_kind = "retry"
        next_action_label = str(_("تلاش دوباره"))
        next_action_hint = (
            str(_("فعلاً پیشنهادهای قبلی را می‌بینید."))
            if snapshot.fetched_at
            else str(_("هنوز فهرستی از این تأمین‌کننده نگرفته‌ایم. دوباره امتحان کنید."))
        )
    else:
        recovery_kind = "ok"
        next_action_kind = "refresh"
        next_action_label = str(_("به‌روزرسانی"))
        next_action_hint = ""

    return {
        "fetched_at_display": fetched_at_display,
        "last_attempted_at": snapshot.last_attempted_at,
        "last_attempted_display": last_attempted_display,
        "last_error_at": snapshot.last_error_at,
        "last_error_at_display": last_error_at_display,
        "retry_after_until": retry_after_at,
        "retry_after_display": retry_after_display,
        "wait_seconds": wait_seconds,
        "wait_reason": wait_reason,
        "drop_review_url": drop_review_url,
        "last_error_message": error_text,
        "recovery_kind": recovery_kind,
        "next_action_kind": next_action_kind,
        "next_action_label": next_action_label,
        "next_action_hint": next_action_hint,
        "needs_recovery_box": bool(
            snapshot.last_error_code
            or (api_connected and snapshot.fetched_at is None)
            or wait_reason == "rate_limited"
        ),
    }


def _supplier_card_data(
    snapshot: SupplierSnapshot,
    *,
    index: int,
    active_job: SupplierRefreshJob | None,
    now: Any,
) -> dict[str, Any]:
    api_connected = supplier_feed.is_api_configured_for(snapshot.key)
    freshness = supplier_feed.supplier_freshness_state(snapshot, now=now)
    item_count = int(getattr(snapshot, "_active_count", snapshot.item_count) or 0)
    avail_count = int(getattr(snapshot, "_avail_count", 0) or 0)
    detail_url = reverse(
        "admin:catalog_product_supplier_detail", kwargs={"supplier_key": snapshot.key}
    )
    recovery = _supplier_recovery_meta(
        snapshot,
        active_job=active_job,
        api_connected=api_connected,
        detail_url=detail_url,
        now=now,
    )
    return {
        "index": index,
        "key": snapshot.key,
        "label": snapshot.label,
        "display_name": snapshot.display_name,
        "kind": snapshot.kind,
        "kind_label": snapshot.get_kind_display(),
        "catalog_mode": snapshot.catalog_mode,
        "catalog_mode_label": str(
            CATALOG_MODE_LABELS.get(snapshot.catalog_mode, snapshot.catalog_mode)
        ),
        "handle": snapshot.handle,
        "external_id": snapshot.external_id,
        "language": snapshot.language,
        "notes": snapshot.notes,
        "avatar_url": _avatar_url(snapshot),
        "monogram": snapshot.monogram,
        "item_count": item_count,
        "available_count": avail_count,
        "fetched_at": snapshot.fetched_at,
        "fetched_ts": int(snapshot.fetched_at.timestamp()) if snapshot.fetched_at else 0,
        "freshness": freshness,
        "freshness_label": str(FRESHNESS_LABELS.get(freshness, "")),
        "freshness_tone": FRESHNESS_TONES.get(freshness, "neutral"),
        **_directory_state(snapshot, api_connected=api_connected, freshness=freshness),
        "has_error": bool(snapshot.last_error_code),
        "search_blob": supplier_feed.fold_for_match(
            f"{snapshot.label} {snapshot.key} {snapshot.handle} {snapshot.external_id} {snapshot.notes}"
        ),
        "wallet_balance_display": supplier_feed.format_wallet_balance(snapshot),
        "wallet_balance_updated_at": snapshot.wallet_balance_updated_at,
        "wallet_checked_at": snapshot.wallet_checked_at,
        "wallet_error_code": snapshot.wallet_error_code,
        "wallet_error_message": (
            supplier_feed.error_message(snapshot.wallet_error_code)
            if snapshot.wallet_error_code
            else ""
        ),
        "last_error_code": snapshot.last_error_code,
        **recovery,
        "diff_chips": _diff_chips(snapshot.last_diff_summary),
        "api_connected": api_connected,
        "active_job_id": active_job.pk if active_job is not None else "",
        "active_job_status": active_job.status if active_job is not None else "",
        "active_job_label": (
            str(JOB_STATUS_LABELS.get(active_job.status, "")) if active_job is not None else ""
        ),
        "detail_url": detail_url,
        "refresh_one_url": reverse(
            "admin:catalog_product_supplier_refresh_one", kwargs={"supplier_key": snapshot.key}
        ),
        "delete_url": _delete_url(snapshot.key),
    }


def _avatar_box(input_id: str) -> str:
    """The panel's own file box: the browser's speaks the browser's language, not the page's."""
    box = PanelFileInput(attrs={"id": input_id, "accept": "image/png,image/jpeg,image/webp"})
    return box.render("avatar", None)


def refresh_program(request: HttpRequest) -> dict[str, Any]:
    """Whether refreshes are carried out at all, and where their program is started."""
    return {
        "updates_off": supplier_feed.updates_are_off(),
        "start_url": workers.start_url(request.user),
    }


def _status_url_and_batch(request: HttpRequest) -> tuple[str, dict[str, Any] | None]:
    batch = _batch_summary(request.GET.get("batch", ""))
    base_status = reverse("admin:catalog_product_supplier_status")
    if batch is not None and "result" not in batch:
        return f"{base_status}?{urlencode({'batch': batch['id']})}", batch
    if batch is not None:
        # The page that followed the refresh opens itself again with it: this is what came of it.
        level = {"done": messages.SUCCESS, "attention": messages.WARNING}
        messages.add_message(request, level.get(batch["tone"], messages.ERROR), batch["result"])
    return base_status, None


def supplier_directory_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Every supplier in one table: state, offers, wallet and last update, problems first."""
    from apps.catalog import supplier_offers_admin

    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

    supplier_feed.reconcile_legacy_snapshots_if_needed()

    form_error = ""
    form_values = {
        "display_name": "",
        "kind": SupplierSnapshot.Kind.TELEGRAM_BOT,
        "handle": "",
        "external_id": "",
        "language": "",
        "notes": "",
    }
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "restore_supplier":
            return _restore_supplier(request, request.POST.get("key", ""))
        if action != "add_supplier":
            return HttpResponseBadRequest()
        for field in form_values:
            form_values[field] = request.POST.get(field, "").strip()
        try:
            created = supplier_feed.create_supplier(
                display_name=form_values["display_name"],
                kind=form_values["kind"],
                handle=form_values["handle"],
                external_id=form_values["external_id"],
                language=form_values["language"],
                notes=form_values["notes"],
                avatar=request.FILES.get("avatar"),
            )
        except ValidationError as exc:
            form_error = " ".join(exc.messages)
        else:
            messages.success(
                request,
                gettext("تأمین‌کننده‌ی «%(name)s» اضافه شد.") % {"name": created.label},
            )
            return redirect(
                reverse(
                    "admin:catalog_product_supplier_detail",
                    kwargs={"supplier_key": created.key},
                )
            )

    now = timezone.now()
    suppliers = list(
        SupplierSnapshot.objects.defer("avatar_data", "items")
        .annotate(
            _active_count=Count("catalog_items", filter=Q(catalog_items__is_active=True)),
            _avail_count=Count(
                "catalog_items",
                filter=Q(
                    catalog_items__is_active=True,
                    catalog_items__stock_status__in=["in_stock", "manual"],
                ),
            ),
        )
        .order_by("sort_order", "id")
    )
    active_jobs = _active_jobs_by_supplier()
    cards = [
        _supplier_card_data(row, index=idx, active_job=active_jobs.get(row.pk), now=now)
        for idx, row in enumerate(suppliers, start=1)
    ]
    configured_keys = supplier_feed.list_configured_keys()
    existing_keys = {row.key for row in suppliers}
    pending_slots = [
        {
            "key": key,
            "detail_url": reverse(
                "admin:catalog_product_supplier_detail", kwargs={"supplier_key": key}
            ),
        }
        for key in configured_keys
        if key not in existing_keys
    ]
    settings_row = supplier_feed.reconcile_legacy_rate_if_needed()
    status_url, batch_summary = _status_url_and_batch(request)
    dir_url = reverse("admin:catalog_product_supplier")
    dir_status = request.GET.get("status", "all").strip()
    if dir_status not in _DIR_STATUS_KEYS:
        dir_status = "all"
    dir_q = supplier_feed.clamp_search_query(request.GET.get("q", ""))
    dir_sort = request.GET.get("sort", "default").strip()
    if dir_sort not in _DIR_SORT_KEYS:
        dir_sort = "default"
    dir_params: dict[str, str] = {}
    if dir_status != "all":
        dir_params["status"] = dir_status
    if dir_q:
        dir_params["q"] = dir_q
    if dir_sort != "default":
        dir_params["sort"] = dir_sort
    return_url = f"{dir_url}?{urlencode(dir_params)}" if dir_params else dir_url
    fresh_count = sum(1 for c in cards if c["status_bucket"] == "fresh")
    attention_count = sum(1 for c in cards if c["status_bucket"] == "attention")
    stale_count = sum(1 for c in cards if c["status_bucket"] == "stale")
    manual_count = sum(1 for c in cards if c["status_bucket"] == "manual")
    connected_cards = [c for c in cards if c["api_connected"]]
    failed_connected_count = sum(
        1 for c in connected_cards if c["has_error"] or c["fetched_at"] is None
    ) + len(pending_slots)
    overview = {
        "total_suppliers": len(cards),
        "connected_count": len(connected_cards),
        "fresh_count": fresh_count,
        "attention_count": attention_count,
        "stale_count": stale_count,
        "manual_count": manual_count,
        "failed_connected_count": failed_connected_count,
        "total_offers": sum(c["item_count"] for c in cards),
        "total_available": sum(c["available_count"] for c in cards),
        "wallet_totals_display": supplier_feed.aggregate_wallet_balances(suppliers),
    }
    has_active_jobs = bool(active_jobs) or bool(
        batch_summary and (batch_summary["queued"] + batch_summary["running"] > 0)
    )
    shown_count = _directory_rows(cards, status=dir_status, query=dir_q, sort=dir_sort)
    for card in cards:
        # A supplier's page leads back to its row, in the list as it is filtered here.
        row_url = f"{return_url}#supplier-{card['key']}"
        for key in ("detail_url", "drop_review_url", "delete_url"):
            card[key] = with_return_to(card[key], row_url)

    def tab_url(status: str) -> str:
        params = {key: value for key, value in dir_params.items() if key != "status"}
        if status != "all":
            params["status"] = status
        return f"{dir_url}?{urlencode(params)}" if params else dir_url

    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("تأمین‌کننده‌ها"),
        "suppliers": cards,
        "has_wallets": any(card["wallet_balance_display"] for card in cards),
        "supplier_count": len(cards),
        "shown_count": shown_count,
        "tabs": [
            {
                "key": key,
                "label": label,
                "count_key": count_key,
                "count": overview[count_key],
                "href": tab_url(key),
                "active": key == dir_status,
            }
            for key, label, count_key in DIRECTORY_TABS
        ],
        "sort_options": DIRECTORY_SORTS,
        "dir_url": dir_url,
        "overview": overview,
        "pending_slots": pending_slots,
        "removed_suppliers": [
            {"key": key, "name": name} for key, name in supplier_feed.removed_suppliers().items()
        ],
        "configured_count": len(configured_keys),
        "has_active_jobs": has_active_jobs,
        **refresh_program(request),
        "batch_summary": batch_summary,
        "status_url": status_url,
        "refresh_all_url": reverse("admin:catalog_product_supplier_refresh_all"),
        "retry_failed_url": reverse("admin:catalog_product_supplier_retry_failed"),
        **supplier_offers_admin.rate_context(settings_row, next_url=return_url, request=request),
        "changes_url": reverse("admin:catalog_product_supplier_changes"),
        "return_url": return_url,
        "dir_filters": {"status": dir_status, "q": dir_q, "sort": dir_sort},
        "kind_choices": SupplierSnapshot.Kind.choices,
        "avatar_box": _avatar_box("new-sup-avatar"),
        "form_values": form_values,
        "form_error": form_error,
        "form_open": bool(form_error) or not cards,
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_directory.html", context))


@transaction.atomic
def _save_typed_rates(request: HttpRequest) -> bool:
    """Save the rates of the shared box. What is refused opens the box again on the page that
    comes next, whichever of its pages that is, with the reason under its field.

    The box posts every rate, also one that another page has changed since it was opened: left
    alone it keeps the newer rate, and typed over it is asked about (apps/core/form_snapshot.py).
    """
    from apps.catalog import supplier_offers_admin

    supplier_feed._get_or_create_locked_settings()
    row = supplier_feed.reconcile_legacy_rate_if_needed()
    saved = supplier_offers_admin.saved_rates(row)
    fields = {"usdt_rate", *supplier_offers_admin.other_rate_fields()}
    typed = {
        name: saved.get(name, "") if value == request.POST.get(f"{name}_shown") else str(value)[:40]
        for name, value in request.POST.items()
        if name in fields
    }
    if "usdt_rate" not in typed:
        messages.error(request, _("نرخ تتر ذخیره نشد. دوباره امتحان کنید."))
        return False
    errors: dict[str, str] = {}
    to_confirm: dict[str, str] = {}
    rate = rate_before = supplier_watch.usdt_rate_of(row)
    others = supplier_feed.currency_rates(row)
    for name, value in typed.items():
        before: Decimal | int | None
        new: Decimal | int | None
        code = name.removeprefix("rate_")
        try:
            if name == "usdt_rate":
                before, new = rate_before, supplier_feed.parse_toman_rate(value)
                rate, old = new, supplier_feed.format_estimate_toman(before or 0)
            else:
                before, new = others.pop(code, None), supplier_feed.parse_currency_rate(value)
                old = formatting.to_panel_digits(f"{before or 0:f}")
                if new is not None:
                    others[code] = new
        except ValidationError as exc:
            errors[name] = " ".join(exc.messages)
            continue
        is_saved = saved.get(name, "")
        if new != before and request.POST.get(f"{name}_shown", is_saved) != is_saved:
            now = old if before is not None else gettext("خالی")
            errors[name] = str(CHANGED) % {"value": now}
            continue
        is_far = (
            new is not None
            and before is not None
            and abs(Decimal(new) - Decimal(before)) * 100
            > Decimal(before) * LARGE_RATE_CHANGE_PERCENT
        )
        if is_far and request.POST.get(f"confirmed_{name}") != str(new):
            # 29,000 for 290,000 would put every linked plan on sale far below what it costs.
            to_confirm[name] = str(new)
            errors[name] = gettext(
                "این نرخ بیشتر از ۳۰٪ با نرخ قبلی (%(old)s) فرق دارد و هنوز ذخیره "
                "نشده است. اگر درست است، دوباره «ذخیره‌ی نرخ» را بزنید."
            ) % {"old": old}
    if errors:
        request.session[supplier_offers_admin.REFUSED_RATE] = {
            # Not what nobody touched: it may change before the box is opened again.
            "typed": {name: text for name, text in typed.items() if text != saved.get(name, "")},
            "errors": errors,
            "confirm": to_confirm,
        }
        return False
    _save_rates(request, rate, others)
    return True


def _say_the_stopped(request: HttpRequest, stopped: set[int], text: str) -> None:
    if not stopped:
        return
    messages.warning(
        request,
        format_html(
            '{} <a href="{}?filter=stopped">{}</a>',
            text % {"count": formatting.to_panel_digits(len(stopped))},
            reverse("admin:catalog_product_supplier_watch"),
            gettext("مشاهده‌ی پلن‌های متوقف"),
        ),
    )


def _stopped_for_loss() -> set[int]:
    """The plans customers would see on sale if their supplier did not cost more than they pay."""
    return set(
        PlanWatchState.objects.filter(
            supply_state=supplier_watch.STOPPED_FOR_LOSS,
            plan__is_available=True,
            plan__product__status=Product.Status.ACTIVE,
        ).values_list("plan_id", flat=True)
    )


def _say_the_raised(request: HttpRequest, raised: supplier_watch.Raises, text: str) -> None:
    """Which prices have gone up and what each was, after a line with their count."""
    from apps.catalog import supplier_offers_admin

    if not raised:
        return
    named = format_html_join(
        "",
        '<br><a href="{}">{}</a>: {}',
        (
            (
                reverse("admin:catalog_product_supplier_watch_plan", args=[plan.pk]),
                supplier_offers_admin.plan_name(plan),
                gettext("از %(old)s به %(new)s")
                % {
                    "old": formatting.panel_toman(was),
                    "new": formatting.panel_toman(plan.effective_price),
                },
            )
            for was, plan in [*raised.values()][:RAISED_SHOWN]
        ),
    )
    count = {"count": formatting.to_panel_digits(len(raised))}
    messages.info(request, format_html("{}{}", text % count, named))


def _save_rates(request: HttpRequest, rate: int | None, others: dict[str, Decimal]) -> None:
    """Every linked plan's cost follows these, so the page says what they did to the shop."""
    stopped_before = _stopped_for_loss()
    before, others_before = supplier_feed.get_shared_usdt_rate(), supplier_feed.currency_rates()
    with supplier_watch.noted_raises(request.user) as raised:
        supplier_feed.save_shared_usdt_rate(rate, other_rates=others)
    _say_the_new_rate(request, before, rate, others_changed=others != others_before)
    stopped_now = _stopped_for_loss()
    text = gettext("با این نرخ، %(count)s پلن ضرر می‌دهد و فروششان متوقف شد.")
    _say_the_stopped(request, stopped_now - stopped_before, text)
    text = gettext("با این نرخ، قیمت سایت %(count)s پلن بالا رفت تا حداقل سودشان بماند.")
    _say_the_raised(request, raised, text)
    # One whose supplier has none left stays closed after the loss.
    ended = Plan.objects.filter(pk__in=stopped_before - stopped_now)
    if started := ended.exclude(supplier_stock=0).count():
        text = gettext("با این نرخ، فروش %(count)s پلن دوباره شروع شد.")
        messages.success(request, text % {"count": formatting.to_panel_digits(started)})


def _say_the_new_rate(
    request: HttpRequest, before: int | None, rate: int | None, *, others_changed: bool
) -> None:
    """Beside the old number, so that a slip of the hand is seen."""
    if rate is None:
        messages.success(
            request,
            _("نرخ تتر پاک شد. نرخ جدید را ثبت کنید تا قیمت تأمین پلن‌ها دوباره به‌روز شود."),
        )
        return
    after = supplier_feed.format_estimate_toman(rate)
    if before == rate and others_changed:
        messages.success(request, _("نرخ‌ها ذخیره شد."))
        return
    if before is None or before == rate:
        messages.success(request, gettext("نرخ تتر %(rate)s ذخیره شد.") % {"rate": after})
        return
    values = {"old": supplier_feed.format_estimate_toman(before), "new": after}
    messages.success(request, gettext("نرخ تتر از %(old)s به %(new)s تغییر کرد.") % values)


def supplier_shared_rate_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Update the shared rates across all suppliers."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    _save_typed_rates(request)
    return redirect(_safe_return_url(request.POST.get("next", ""), fallback=fallback))


def supplier_refresh_all_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Enqueue background refreshes for every configured `.env` supplier slot."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    target = _safe_return_url(request.POST.get("next", ""), fallback=fallback)
    batch_id, queued, skipped = supplier_feed.enqueue_all_configured_refreshes()
    if not queued and not skipped:
        messages.error(request, supplier_feed.error_message("not_configured"))
        return redirect(target)
    if queued:
        text = (
            gettext("فهرست %(count)s تأمین‌کننده در صف به‌روزرسانی است.")
            if supplier_feed.updates_are_off()
            else gettext("فهرست %(count)s تأمین‌کننده تا چند دقیقه‌ی دیگر به‌روز می‌شود.")
        )
        messages.success(request, text % {"count": formatting.to_panel_digits(len(queued))})
    _say_skipped(request, len(skipped))
    return redirect(_with_batch_param(target, batch_id) if queued else target)


def _say_skipped(request: HttpRequest, count: int) -> None:
    """The suppliers a refresh passed over. While the program is off they are waiting for it,
    and trying again in a few minutes changes nothing."""
    if not count:
        return
    text = (
        gettext("%(count)s فهرست از قبل در صف به‌روزرسانی است.")
        if supplier_feed.updates_are_off()
        else gettext(
            "فهرست %(count)s تأمین‌کننده الان در حال به‌روزرسانی است یا همین چند "
            "لحظه پیش به‌روز شده است. چند دقیقه‌ی دیگر دوباره امتحان کنید."
        )
    )
    messages.warning(request, text % {"count": formatting.to_panel_digits(count)})


def supplier_retry_failed_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Enqueue background refreshes only for configured suppliers that errored or never fetched."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    target = _safe_return_url(request.POST.get("next", ""), fallback=fallback)
    batch_id, queued, skipped = supplier_feed.enqueue_failed_refreshes()
    if not queued and not skipped:
        messages.info(request, gettext("همه‌ی فهرست‌ها به‌روز است."))
        return redirect(target)
    if queued:
        text = (
            gettext("فهرست %(count)s تأمین‌کننده دوباره در صف به‌روزرسانی است.")
            if supplier_feed.updates_are_off()
            else gettext(
                "تا چند دقیقه‌ی دیگر، به‌روزرسانی %(count)s تأمین‌کننده را دوباره "
                "امتحان می‌کنیم."
            )
        )
        messages.success(request, text % {"count": formatting.to_panel_digits(len(queued))})
    _say_skipped(request, len(skipped))
    return redirect(_with_batch_param(target, batch_id) if queued else target)


def _serialize_status_supplier(
    snap: SupplierSnapshot,
    *,
    job: SupplierRefreshJob | None,
    now: Any,
) -> dict[str, Any]:
    api_connected = supplier_feed.is_api_configured_for(snap.key)
    freshness = supplier_feed.supplier_freshness_state(snap, now=now)
    item_count = int(getattr(snap, "_active_count", snap.item_count) or 0)
    avail_count = int(getattr(snap, "_avail_count", 0) or 0)
    active_job = (
        job
        if job is not None
        and job.status in (SupplierRefreshJob.Status.QUEUED, SupplierRefreshJob.Status.RUNNING)
        else None
    )
    detail_url = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": snap.key})
    recovery = _supplier_recovery_meta(
        snap,
        active_job=active_job,
        api_connected=api_connected,
        detail_url=detail_url,
        now=now,
    )
    return {
        "key": snap.key,
        "label": snap.label,
        "item_count": item_count,
        "item_count_display": formatting.to_panel_digits(item_count),
        "available_count": avail_count,
        "available_count_display": formatting.to_panel_digits(avail_count),
        "fetched_at": snap.fetched_at.isoformat() if snap.fetched_at else None,
        "fetched_ts": int(snap.fetched_at.timestamp()) if snap.fetched_at else 0,
        "fetched_at_display": recovery["fetched_at_display"],
        "last_attempted_at": (
            snap.last_attempted_at.isoformat() if snap.last_attempted_at else None
        ),
        "last_attempted_display": recovery["last_attempted_display"],
        "last_error_at": snap.last_error_at.isoformat() if snap.last_error_at else None,
        "last_error_at_display": recovery["last_error_at_display"],
        "retry_after_until": (
            recovery["retry_after_until"].isoformat() if recovery["retry_after_until"] else None
        ),
        "retry_after_display": recovery["retry_after_display"],
        "wait_seconds": recovery["wait_seconds"],
        "wait_reason": recovery["wait_reason"],
        "freshness": freshness,
        "freshness_label": str(FRESHNESS_LABELS.get(freshness, "")),
        "freshness_tone": FRESHNESS_TONES.get(freshness, "neutral"),
        **_directory_state(snap, api_connected=api_connected, freshness=freshness),
        "has_error": bool(snap.last_error_code),
        "api_connected": api_connected,
        "last_error_code": snap.last_error_code,
        "last_error_message": recovery["last_error_message"],
        "recovery_kind": recovery["recovery_kind"],
        "next_action_kind": recovery["next_action_kind"],
        "next_action_label": recovery["next_action_label"],
        "next_action_hint": recovery["next_action_hint"],
        "needs_recovery_box": recovery["needs_recovery_box"],
        "detail_url": detail_url,
        "drop_review_url": recovery["drop_review_url"],
        "wallet_balance_display": supplier_feed.format_wallet_balance(snap),
        "wallet_balance_updated_at": (
            snap.wallet_balance_updated_at.isoformat() if snap.wallet_balance_updated_at else None
        ),
        "wallet_balance_updated_at_display": (
            formatting.panel_moment(snap.wallet_balance_updated_at)
            if snap.wallet_balance_updated_at
            else ""
        ),
        "wallet_checked_at": (
            snap.wallet_checked_at.isoformat() if snap.wallet_checked_at else None
        ),
        "wallet_error_code": snap.wallet_error_code,
        "wallet_error_message": (
            supplier_feed.error_message(snap.wallet_error_code) if snap.wallet_error_code else ""
        ),
        "diff_chips": _diff_chips(snap.last_diff_summary),
        "job": (
            {
                "id": job.pk,
                "status": job.status,
                "label": str(JOB_STATUS_LABELS.get(job.status, job.status)),
                "error_code": job.error_code,
                # The page shows this one first, and only the supplier's row keeps the exact reason.
                "error_message": (
                    recovery["last_error_message"]
                    if job.error_code == snap.last_error_code
                    else supplier_feed.error_message(job.error_code)
                ),
                "queued_at": job.queued_at.isoformat(),
                "finished_at": job.finished_at.isoformat() if job.finished_at else None,
            }
            if job is not None
            else None
        ),
    }


def _status_overview_counts(
    payload_suppliers: list[dict[str, Any]],
    snapshots: Sequence[SupplierSnapshot],
) -> dict[str, Any]:
    pending = supplier_feed.configured_connections().keys() - {
        row["key"] for row in payload_suppliers
    }
    if pending:
        pending -= supplier_feed.removed_suppliers().keys()
    connected = [row for row in payload_suppliers if row["api_connected"]]
    return {
        "total_suppliers": len(payload_suppliers),
        "connected_count": len(connected),
        "fresh_count": sum(1 for row in payload_suppliers if row["status_bucket"] == "fresh"),
        "attention_count": sum(
            1 for row in payload_suppliers if row["status_bucket"] == "attention"
        ),
        "stale_count": sum(1 for row in payload_suppliers if row["status_bucket"] == "stale"),
        "manual_count": sum(1 for row in payload_suppliers if row["status_bucket"] == "manual"),
        "failed_connected_count": (
            sum(1 for row in connected if row["has_error"] or row["fetched_at"] is None)
            + len(pending)
        ),
        "total_offers": sum(int(row["item_count"]) for row in payload_suppliers),
        "total_available": sum(int(row["available_count"]) for row in payload_suppliers),
        "wallet_totals_display": supplier_feed.aggregate_wallet_balances(snapshots),
    }


def _job_from_annotated_snapshot(snap: SupplierSnapshot) -> SupplierRefreshJob | None:
    job_id = getattr(snap, "_latest_job_id", None)
    queued_at = getattr(snap, "_latest_job_queued_at", None)
    if job_id is None or queued_at is None:
        return None
    return SupplierRefreshJob(
        id=job_id,
        supplier_id=snap.pk,
        status=getattr(snap, "_latest_job_status", ""),
        error_code=getattr(snap, "_latest_job_error_code", "") or "",
        queued_at=queued_at,
        finished_at=getattr(snap, "_latest_job_finished_at", None),
    )


def supplier_refresh_one_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str
) -> HttpResponse:
    """Enqueue a background refresh for one supplier directly from the directory."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    target = _safe_return_url(request.POST.get("next", ""), fallback=fallback)
    wants_json = _wants_json(request)
    try:
        job = supplier_feed.enqueue_supplier_refresh(supplier_key)
    except supplier_feed.SupplierFeedError as exc:
        msg = supplier_feed.error_message(exc.code, wait_seconds=exc.wait_seconds)
        if wants_json:
            status_code = (
                429
                if exc.code == "rate_limited"
                else (409 if exc.code in ("refresh_in_progress", "cooldown") else 400)
            )
            return _private(
                JsonResponse(
                    {
                        "ok": False,
                        "supplier_key": supplier_key,
                        "code": exc.code,
                        "message": msg,
                        "wait_seconds": exc.wait_seconds,
                    },
                    status=status_code,
                )
            )
        messages.error(request, msg)
        return redirect(target)

    if wants_json:
        now = timezone.now()
        snap = (
            SupplierSnapshot.objects.defer("avatar_data", "items", "notes")
            .annotate(
                _active_count=Count("catalog_items", filter=Q(catalog_items__is_active=True)),
                _avail_count=Count(
                    "catalog_items",
                    filter=Q(
                        catalog_items__is_active=True,
                        catalog_items__stock_status__in=["in_stock", "manual"],
                    ),
                ),
            )
            .filter(key=supplier_key)
            .first()
        )
        supplier_payload = (
            _serialize_status_supplier(snap, job=job, now=now) if snap is not None else None
        )
        return _private(
            JsonResponse(
                {
                    "ok": True,
                    "supplier_key": supplier_key,
                    "job": supplier_payload["job"] if supplier_payload is not None else None,
                    "supplier": supplier_payload,
                },
                status=202 if job.status in ("queued", "running") else 200,
            )
        )

    snapshot = (
        SupplierSnapshot.objects.only("key", "display_name", "handle")
        .filter(key=supplier_key)
        .first()
    )
    label = f"\u2068{snapshot.label if snapshot else supplier_key}\u2069"
    if supplier_feed.updates_are_off():
        messages.warning(
            request,
            gettext(
                "به‌روزرسانی تأمین‌کننده‌ها فعلاً کار نمی‌کند. وقتی راه بیفتد، فهرست "
                "%(supplier)s هم به‌روز می‌شود."
            )
            % {"supplier": label},
        )
    else:
        messages.success(
            request,
            gettext(
                "فهرست %(supplier)s در صف به‌روزرسانی است. چند دقیقه‌ی دیگر صفحه را "
                "دوباره باز کنید."
            )
            % {"supplier": label},
        )
    return redirect(target)


def _batch_summary(batch_id: str) -> dict[str, Any] | None:
    cleaned = _clean_batch_id(batch_id)
    if not cleaned:
        latest_active = (
            SupplierRefreshJob.objects.filter(
                status__in=[SupplierRefreshJob.Status.QUEUED, SupplierRefreshJob.Status.RUNNING]
            )
            .exclude(batch_id="")
            .order_by("-queued_at", "-id")
            .values_list("batch_id", flat=True)
            .first()
        )
        cleaned = _clean_batch_id(latest_active or "")
    if not cleaned:
        return None
    counts_by_status = {
        row["status"]: int(row["total"])
        for row in SupplierRefreshJob.objects.filter(batch_id=cleaned)
        .values("status")
        .annotate(total=Count("id"))
    }
    if not counts_by_status:
        return None
    queued = counts_by_status.get(SupplierRefreshJob.Status.QUEUED, 0)
    running = counts_by_status.get(SupplierRefreshJob.Status.RUNNING, 0)
    succeeded = counts_by_status.get(SupplierRefreshJob.Status.SUCCEEDED, 0)
    failed = counts_by_status.get(SupplierRefreshJob.Status.FAILED, 0)
    summary = {
        "id": cleaned,
        "total": queued + running + succeeded + failed,
        "queued": queued,
        "running": running,
        "succeeded": succeeded,
        "failed": failed,
        "done": succeeded + failed,
    }
    return summary if queued + running else summary | _batch_result(succeeded, failed)


def _batch_result(succeeded: int, failed: int) -> dict[str, str]:
    """What came of a refresh of many suppliers, in one sentence."""
    if not failed:
        tone, text = "done", gettext("به‌روزرسانی تمام شد. %(done)s فهرست به‌روز شد.")
    elif succeeded:
        tone = "attention"
        text = gettext(
            "به‌روزرسانی تمام شد. %(done)s فهرست به‌روز شد و %(failed)s فهرست به‌روز نشد."
        )
    else:
        tone = "problem"
        text = gettext("به‌روزرسانی تمام شد، ولی %(failed)s فهرست به‌روز نشد.")
    counts = {
        "done": formatting.to_panel_digits(succeeded),
        "failed": formatting.to_panel_digits(failed),
    }
    return {"tone": tone, "result": text % counts}


def supplier_status_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Return owner-only JSON status for async supplier refresh jobs."""
    _require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    now = timezone.now()
    # Read batch summary before the atomic snapshot+job query so a completed batch never
    # pairs with older supplier snapshots under READ COMMITTED.
    batch = _batch_summary(request.GET.get("batch", ""))
    latest_job_qs = SupplierRefreshJob.objects.filter(supplier_id=OuterRef("pk")).order_by(
        "-queued_at", "-id"
    )
    # Single SQL statement reads each SupplierSnapshot, its active counts, and its latest job
    # from one MVCC snapshot so a terminal job is never reported alongside an older snapshot.
    snapshots = list(
        SupplierSnapshot.objects.defer("avatar_data", "items", "notes")
        .annotate(
            _active_count=Count("catalog_items", filter=Q(catalog_items__is_active=True)),
            _avail_count=Count(
                "catalog_items",
                filter=Q(
                    catalog_items__is_active=True,
                    catalog_items__stock_status__in=["in_stock", "manual"],
                ),
            ),
            _latest_job_id=Subquery(latest_job_qs.values("pk")[:1]),
            _latest_job_status=Subquery(latest_job_qs.values("status")[:1]),
            _latest_job_error_code=Subquery(latest_job_qs.values("error_code")[:1]),
            _latest_job_queued_at=Subquery(latest_job_qs.values("queued_at")[:1]),
            _latest_job_finished_at=Subquery(latest_job_qs.values("finished_at")[:1]),
        )
        .order_by("sort_order", "id")
    )
    queued_count = 0
    running_count = 0
    payload_suppliers: list[dict[str, Any]] = []
    for snap in snapshots:
        job = _job_from_annotated_snapshot(snap)
        if job is not None:
            if job.status == SupplierRefreshJob.Status.QUEUED:
                queued_count += 1
            elif job.status == SupplierRefreshJob.Status.RUNNING:
                running_count += 1
        payload_suppliers.append(_serialize_status_supplier(snap, job=job, now=now))
    overview = _status_overview_counts(payload_suppliers, snapshots)
    return _private(
        JsonResponse(
            {
                "active_count": queued_count + running_count,
                "queued_count": queued_count,
                "running_count": running_count,
                "updates_off": supplier_feed.updates_are_off(),
                "batch": batch,
                "overview": overview,
                "suppliers": payload_suppliers,
            }
        )
    )


def _delete_url(supplier_key: str) -> str:
    return reverse("admin:catalog_product_supplier_delete", kwargs={"supplier_key": supplier_key})


def _restore_supplier(request: HttpRequest, key: str) -> HttpResponse:
    if not supplier_feed.restore_supplier(key):
        # The list was open since before, and it is back already.
        return redirect("admin:catalog_product_supplier")
    messages.success(
        request, _("تأمین‌کننده برگشت. «به‌روزرسانی فهرست» را بزنید تا پیشنهادهایش را ببینید.")
    )
    return redirect("admin:catalog_product_supplier_detail", supplier_key=key)


def _delete_losses(supplier: SupplierSnapshot) -> tuple[list[str], Plan | None]:
    """What goes with a supplier, in sentences, and a plan that nobody can supply after it."""
    from apps.catalog import supplier_offers_admin

    losses = [gettext("مشخصات تأمین‌کننده و توضیحاتی که برایش نوشته‌اید حذف می‌شود.")]
    if offers := supplier.catalog_items.count():
        losses.append(
            gettext("%(count)s پیشنهاد آن با تاریخچه‌ی تغییرات و هشدارهایش حذف می‌شود.")
            % {"count": formatting.to_panel_digits(offers)}
        )
    left = None
    links = PlanSupplierLink.objects.filter(supplier_item__supplier=supplier)
    plans = Plan.objects.select_related("product", "watch_state").order_by("pk")
    stay: dict[int, list[PlanSupplierLink]] = {}
    for link in supplier_watch.plan_links(links.values_list("plan_id", flat=True)):
        if link.supplier_item.supplier_id != supplier.pk:
            stay.setdefault(link.plan_id, []).append(link)
    rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
    for plan in plans.filter(pk__in=links.values("plan")):
        supply = supplier_watch.evaluate_plan_supply(
            plan,
            stay.get(plan.pk, []),
            usdt_rate_toman=rate,
            state=getattr(plan, "watch_state", None),
        )
        # Also where the other one ran out and its list no longer says how many it has.
        is_stopped = supply.is_stopped or (supply.current_eval is not None and supply.has_none)
        if plan.pk in stay and supply.supply_state == supplier_watch.STOPPED_FOR_LOSS:
            text = gettext(
                "بعد از حذف، پلن «%(plan)s» فروخته نمی‌شود، چون قیمت تأمین‌کننده‌ی دیگرش از قیمت "
                "فروش بیشتر است."
            )
        elif plan.pk in stay and is_stopped:
            text = gettext(
                "بعد از حذف، پلن «%(plan)s» فروخته نمی‌شود، چون تأمین‌کننده‌ی دیگرش موجودی ندارد."
            )
        elif plan.pk in stay and supply.current_eval is None:
            text = gettext(
                "تأمین‌کننده‌ی دیگر پلن «%(plan)s» هنوز آماده نیست. بعد از حذف، قیمت و موجودی این "
                "پلن را بررسی کنید."
            )
        elif plan.pk in stay:
            text = gettext(
                "پلن «%(plan)s» تأمین‌کننده‌ی دیگری هم دارد. از این به بعد قیمت تأمین و موجودی آن "
                "را از همان می‌گیریم."
            )
        else:
            text = gettext(
                "پلن «%(plan)s» بدون تأمین‌کننده می‌ماند. قیمت تأمین و موجودی آن دیگر خودکار عوض "
                "نمی‌شود و تا وقتی «در حال فروش» روشن است، فروخته می‌شود."
            )
        if plan.pk not in stay or is_stopped or supply.current_eval is None:
            left = left or plan
        losses.append(text % {"plan": supplier_offers_admin.plan_name(plan)})
    return losses, left


def supplier_delete_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str
) -> HttpResponse:
    """Ask, with what goes and what becomes of its plans, and delete the supplier."""
    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    directory = reverse("admin:catalog_product_supplier")
    own_page = reverse(
        "admin:catalog_product_supplier_detail", kwargs={"supplier_key": supplier_key}
    )
    back_url = read_return_to(request) or directory
    if request.method == "POST":
        # Another supplier may cost more than the one that leaves, or have none.
        plans = Plan.objects.filter(is_available=True, product__status=Product.Status.ACTIVE)
        supplied = plans.filter(supplier_links__supplier_item__supplier__key=supplier_key)
        its_own = set(supplied.values_list("pk", flat=True))
        with supplier_watch.noted_raises(request.user) as raised:
            name = supplier_feed.delete_supplier(supplier_key)
        if name is None:
            raise Http404
        messages.success(
            request, gettext("تأمین‌کننده‌ی «%(name)s» حذف شد.") % {"name": f"\u2068{name}\u2069"}
        )
        text = gettext(
            "فروش %(count)s پلن متوقف است، چون تأمین‌کننده‌ی دیگری نمی‌تواند جایش را بگیرد."
        )
        stopped = plans.filter(pk__in=its_own, supplier_stock=0).values_list("pk", flat=True)
        _say_the_stopped(request, set(stopped), text)
        text = gettext("قیمت سایت %(count)s پلن بالا رفت تا حداقل سودشان بماند.")
        _say_the_raised(request, raised, text)
        # Its own page is gone with it, and so is its row in the list.
        return redirect(directory if back_url.startswith(own_page) else back_url.partition("#")[0])
    supplier = supplier_feed.get_snapshot(key=supplier_key)
    if supplier is None:
        raise Http404
    losses, left = _delete_losses(supplier)
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("حذف تأمین‌کننده"),
        "supplier": supplier,
        "losses": losses,
        "comes_back": supplier_feed.is_api_configured_for(supplier_key),
        "supply_url": left
        and reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": left.pk}),
        "back_url": back_url,
    }
    return _private(render(request, "admin/catalog/supplier_delete.html", context))


def supplier_catalog_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str = supplier_feed.SNAPSHOT_KEY
) -> HttpResponse:
    """Render one supplier's catalog or handle queued refresh, shared rate, and profile edits."""
    from apps.catalog import supplier_offers_admin

    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

    supplier_feed.reconcile_legacy_snapshots_if_needed()

    snapshot = supplier_feed.get_snapshot(key=supplier_key)
    configured = supplier_feed.is_api_configured_for(supplier_key)
    if snapshot is None and (
        supplier_key in supplier_feed.removed_suppliers()
        or (not configured and supplier_key != supplier_feed.SNAPSHOT_KEY)
    ):
        raise Http404

    profile_error = ""
    profile_values: dict[str, str] | None = None
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "refresh":
            confirm_drop_token = (
                request.POST["confirm_drop_token"].strip()
                if "confirm_drop_token" in request.POST
                else None
            )
            try:
                job = supplier_feed.enqueue_supplier_refresh(
                    key=supplier_key, confirm_drop_token=confirm_drop_token
                )
            except supplier_feed.SupplierFeedError as exc:
                messages.error(
                    request,
                    supplier_feed.error_message(exc.code, wait_seconds=exc.wait_seconds),
                )
            else:
                if job.status == SupplierRefreshJob.Status.SUCCEEDED:
                    messages.success(
                        request,
                        gettext("فهرست به‌روز شد و %(count)s پیشنهاد دارد.")
                        % {"count": formatting.to_panel_digits(job.item_count)},
                    )
                elif job.status == SupplierRefreshJob.Status.FAILED:
                    messages.error(
                        request,
                        supplier_feed.error_message(job.error_code or "upstream_error"),
                    )
                else:
                    messages.success(
                        request,
                        (
                            _("فهرست در صف به‌روزرسانی است.")
                            if supplier_feed.updates_are_off()
                            else _("فهرست تا چند دقیقه‌ی دیگر به‌روز می‌شود.")
                        ),
                    )
            return _redirect_with_filters(request, supplier_key=supplier_key)
        if action == "save_rate":
            if _save_typed_rates(request):
                return _redirect_with_filters(request, supplier_key=supplier_key)
        elif action == "update_profile":
            profile_values = {
                "display_name": request.POST.get("display_name", "").strip(),
                "kind": request.POST.get("kind", SupplierSnapshot.Kind.TELEGRAM_BOT).strip(),
                "handle": request.POST.get("handle", "").strip(),
                "external_id": request.POST.get("external_id", "").strip(),
                "language": request.POST.get("language", "").strip(),
                "notes": request.POST.get("notes", "").strip(),
            }
            try:
                supplier_feed.update_supplier_profile(
                    supplier_key,
                    display_name=profile_values["display_name"],
                    kind=profile_values["kind"],
                    handle=profile_values["handle"],
                    external_id=profile_values["external_id"],
                    language=profile_values["language"],
                    notes=profile_values["notes"],
                    avatar=request.FILES.get("avatar"),
                    clear_avatar=request.POST.get("clear_avatar") == "1",
                )
            except ValidationError as exc:
                profile_error = " ".join(exc.messages)
            else:
                messages.success(request, _("مشخصات تأمین‌کننده ذخیره شد."))
                return _redirect_with_filters(request, supplier_key=supplier_key)
        else:
            return HttpResponseBadRequest()

    now = timezone.now()
    snapshot = supplier_feed.get_snapshot(key=supplier_key)
    settings_row = supplier_feed.reconcile_legacy_rate_if_needed()
    stats = {"total": 0, "in_stock": 0, "manual": 0, "out_of_stock": 0}
    if snapshot is not None:
        agg = SupplierItem.objects.filter(supplier=snapshot, is_active=True).aggregate(
            total=Count("id"),
            in_stock=Count("id", filter=Q(stock_status="in_stock")),
            manual=Count("id", filter=Q(stock_status="manual")),
            out_of_stock=Count("id", filter=Q(stock_status="out_of_stock")),
        )
        stats = {k: int(v or 0) for k, v in agg.items()}

    base_url = reverse(
        "admin:catalog_product_supplier_detail", kwargs={"supplier_key": supplier_key}
    )
    listing = supplier_offers_admin.build_offer_list(
        request,
        base_url=base_url,
        filters=supplier_offers_admin.read_offer_filters(request, default_sort="supplier"),
        rate=supplier_watch.usdt_rate_of(settings_row),
        supplier=snapshot or SupplierSnapshot(key=supplier_key),
    )
    if supplier_offers_admin.wants_fragment(request):
        return supplier_offers_admin.fragment(
            request, "admin/catalog/_offer_list_fragment.html", listing
        )

    wait_seconds: int | None = None
    wait_reason = ""
    active_job = None
    if snapshot is not None:
        active_job = _active_jobs_by_supplier().get(snapshot.pk)
        waits_until = supplier_feed.owner_waits_until(snapshot)
        if waits_until and waits_until > now:
            wait_seconds = max(1, int((waits_until - now).total_seconds()))
            wait_reason = "rate_limited"
        elif (
            snapshot.refresh_token
            and snapshot.refresh_expires_at
            and snapshot.refresh_expires_at > now
        ):
            wait_seconds = max(1, int((snapshot.refresh_expires_at - now).total_seconds()))
            wait_reason = "refresh_in_progress"
        elif snapshot.last_attempted_at is not None:
            elapsed = (now - snapshot.last_attempted_at).total_seconds()
            if 0 <= elapsed < supplier_feed.COOLDOWN_SECONDS:
                wait_seconds = max(1, int(supplier_feed.COOLDOWN_SECONDS - elapsed + 0.999))
                wait_reason = "cooldown"

    last_error_code = snapshot.last_error_code if snapshot is not None else ""
    last_error_message = (
        supplier_feed.snapshot_error(
            snapshot, wait_seconds=wait_seconds if last_error_code == "rate_limited" else None
        )
        if snapshot is not None
        else ""
    )
    freshness = supplier_feed.supplier_freshness_state(snapshot, now=now)
    supplier_label = snapshot.label if snapshot is not None else str(_("فهرست تأمین‌کننده"))
    if profile_values is None:
        profile_values = {
            "display_name": snapshot.display_name if snapshot is not None else "",
            "kind": (snapshot.kind if snapshot is not None else SupplierSnapshot.Kind.TELEGRAM_BOT),
            "handle": snapshot.handle if snapshot is not None else "",
            "external_id": snapshot.external_id if snapshot is not None else "",
            "language": snapshot.language if snapshot is not None else "",
            "notes": snapshot.notes if snapshot is not None else "",
        }

    status_url, batch_summary = _status_url_and_batch(request)
    # The list, the plan or the order this supplier was opened from, else the list of suppliers.
    back_url = read_return_to(request) or reverse("admin:catalog_product_supplier")
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        # Isolated, so the marks around a Latin name stay on their own side in a Persian line.
        "title": f"\u2068{supplier_label}\u2069",
        "supplier_key": supplier_key,
        "supplier_label": supplier_label,
        "supplier_kind_label": (
            snapshot.get_kind_display()
            if snapshot is not None
            else str(SupplierSnapshot.Kind.TELEGRAM_BOT.label)
        ),
        "supplier_avatar_url": _avatar_url(snapshot),
        "supplier_monogram": snapshot.monogram if snapshot is not None else "SP",
        "offers_url": reverse("admin:catalog_product_supplier_offers"),
        "back_url": back_url,
        "back_label": gettext("بازگشت به %(place)s") % {"place": place_name(back_url)},
        "status_url": status_url,
        "batch_summary": batch_summary,
        **refresh_program(request),
        "changes_url": f"{reverse('admin:catalog_product_supplier_changes')}?{urlencode({'supplier': supplier_key})}",
        "delete_url": (
            with_return_to(_delete_url(supplier_key), request.get_full_path()) if snapshot else ""
        ),
        "kind_choices": SupplierSnapshot.Kind.choices,
        "profile_values": profile_values,
        "profile_error": profile_error,
        "is_primary_slot": supplier_key == supplier_feed.SNAPSHOT_KEY,
        "snapshot": snapshot,
        "freshness": freshness,
        "freshness_label": str(FRESHNESS_LABELS.get(freshness, "")),
        "freshness_tone": FRESHNESS_TONES.get(freshness, "neutral"),
        "wallet_balance_display": supplier_feed.format_wallet_balance(snapshot),
        "wallet_balance_updated_at": (
            snapshot.wallet_balance_updated_at if snapshot is not None else None
        ),
        "wallet_checked_at": snapshot.wallet_checked_at if snapshot is not None else None,
        "wallet_error_code": snapshot.wallet_error_code if snapshot is not None else "",
        "wallet_error_message": (
            supplier_feed.error_message(snapshot.wallet_error_code)
            if snapshot is not None and snapshot.wallet_error_code
            else ""
        ),
        "diff_chips": _diff_chips(snapshot.last_diff_summary if snapshot is not None else None),
        "diff_highlights": _last_changes(snapshot.last_diff_summary if snapshot else None),
        "active_job_status": active_job.status if active_job is not None else "",
        "active_job_label": (
            str(JOB_STATUS_LABELS.get(active_job.status, "")) if active_job is not None else ""
        ),
        "stats": stats,
        **listing,
        "configured": configured,
        "wait_reason": wait_reason,
        "wait_seconds": wait_seconds or 0,
        "wait_message": (
            supplier_feed.error_message(wait_reason, wait_seconds=wait_seconds)
            if wait_reason
            else ""
        ),
        "last_error_code": last_error_code,
        "last_error_message": last_error_message,
        "drop_confirm_token": supplier_feed.drop_warning_token(snapshot),
        "avatar_box": _avatar_box("edit-sup-avatar"),
        **supplier_offers_admin.rate_context(
            settings_row, next_url=request.get_full_path(), request=request
        ),
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_catalog.html", context))


def _price_moves(
    old: Decimal | None, new: Decimal | None, old_currency: str, new_currency: str
) -> dict[str, Any]:
    """The two prices of a change as its row shows them, and how far apart they are."""

    def shown(amount: Decimal | None, currency: str) -> str:
        if amount is None:
            return ""
        text = supplier_feed.format_currency_amount(
            supplier_feed._trim_decimal_str(amount), currency or "USD"
        )
        # Isolated, so a price keeps its own order inside a Persian sentence.
        return f"\u2066{text}\u2069"

    before, after = shown(old, old_currency), shown(new, new_currency)
    return {
        "old_price_display": before,
        "new_price_display": after,
        "price_moved": bool(before and after and before != after),
        "price_change": _change_percent(old, new) if old_currency == new_currency else "",
    }


def _change_percent(old: Decimal | None, new: Decimal | None) -> str:
    """How far a price moved, in words. Many prices move by a cent, and that is not «0%»."""
    if old is None or new is None or old == new or old <= 0:
        return ""
    share = abs(new - old) * 100 / old
    if share < 1:
        return gettext("کمتر از ۱٪")
    pattern = gettext("%(share)s٪ کمتر") if new < old else gettext("%(share)s٪ بیشتر")
    return pattern % {"share": formatting.to_panel_digits(round(share))}


def _last_changes(summary: dict[str, Any] | None) -> list[dict[str, Any]]:
    """What the last update found, as rows of the same list as the page of changes."""

    def amount(value: Any) -> Decimal | None:
        return Decimal(str(value)) if value else None

    return [
        {
            "name": row["name"],
            "kind_label": supplier_feed.CHANGE_KIND_LABELS.get(row["kind"], row["kind"]),
            "kind_tone": CHANGE_TONES.get(row["kind"], "neutral"),
            **_price_moves(
                amount(row["old_price"]), amount(row["new_price"]), row["currency"], row["currency"]
            ),
        }
        for row in (summary or {}).get("highlights", [])
    ]


def _linked_plans_of_changes(rows: Sequence[SupplierItemChange]) -> dict[tuple[int, str], Any]:
    """The plans supplied by the offers on this page of changes, in one query."""
    found: dict[tuple[int, str], list[PlanSupplierLink]] = {}
    if not rows:
        return found
    links = (
        PlanSupplierLink.objects.filter(
            supplier_item__supplier_id__in={row.supplier_id for row in rows},
            supplier_item__product_id__in={row.product_id for row in rows},
        )
        .select_related("plan__product")
        .annotate(
            _supplier_id=F("supplier_item__supplier_id"), _product_id=F("supplier_item__product_id")
        )
        .order_by("plan__product__name", "plan__sort_order", "id")
    )
    for link in links:
        found.setdefault((link._supplier_id, link._product_id), []).append(link)
    return found


def _listed_offers_of_changes(rows: Sequence[SupplierItemChange]) -> set[tuple[int, str]]:
    """Which offers on this page of changes the offers list still shows, in one query."""
    if not rows:
        return set()
    return set(
        SupplierItem.objects.filter(
            is_active=True,
            supplier_id__in={row.supplier_id for row in rows},
            product_id__in={row.product_id for row in rows},
        ).values_list("supplier_id", "product_id")
    )


def _change_chips(
    params: list[tuple[str, str]], base_url: str, labels: dict[str, str]
) -> list[dict[str, str]]:
    """The filters in use, each with the address that drops only it."""
    chips = []
    for pair in params:
        rest = [other for other in params if other != pair]
        key, value = pair
        chips.append(
            {
                "label": labels.get(f"{key}:{value}", value),
                "href": f"{base_url}?{urlencode(rest)}" if rest else base_url,
            }
        )
    return chips


def _day_label(day: Any, today: Any) -> str:
    date = formatting.panel_jalali(day)
    if day == today:
        return gettext("امروز، %(date)s") % {"date": date}
    if day == today - timedelta(days=1):
        return gettext("دیروز، %(date)s") % {"date": date}
    return date


def supplier_changes_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """What changed in the suppliers' lists, by day: prices, stock, new and removed offers."""
    _require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    all_suppliers = list(
        SupplierSnapshot.objects.only("id", "key", "display_name", "handle", "sort_order").order_by(
            "sort_order", "id"
        )
    )
    valid_keys = {sup.key for sup in all_suppliers}
    selected_suppliers = [
        key for key in dict.fromkeys(request.GET.getlist("supplier")) if key in valid_keys
    ]
    kind = request.GET.get("kind", "all").strip()
    if kind not in CHANGE_KIND_KEYS:
        kind = "all"
    section = request.GET.get("section", "all").strip()
    if (
        section != "all"
        and section not in supplier_feed.SECTION_LABELS
        and section not in supplier_feed.LEGACY_SECTION_ALIASES
    ):
        section = "all"
    days_raw = request.GET.get("days", "all").strip()
    if days_raw not in CHANGE_DAYS_KEYS:
        days_raw = "all"
    q = supplier_feed.clamp_search_query(request.GET.get("q", ""))
    product_id = supplier_feed.sanitize_query_text(request.GET.get("product_id", ""), max_len=128)
    linked_only = request.GET.get("linked", "").strip() == "1"

    qs = supplier_feed.query_supplier_changes(
        supplier_keys=selected_suppliers if selected_suppliers else None,
        kind=kind,
        section=section,
        days=int(days_raw) if days_raw != "all" else None,
        q=q,
        product_id=product_id,
    )
    if linked_only:
        qs = qs.filter(
            Exists(
                PlanSupplierLink.objects.filter(
                    supplier_item__supplier_id=OuterRef("supplier_id"),
                    supplier_item__product_id=OuterRef("product_id"),
                )
            )
        )
    paginator = Paginator(qs, PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    params: list[tuple[str, str]] = [("supplier", key) for key in selected_suppliers]
    for key, value in (("kind", kind), ("section", section), ("days", days_raw)):
        if value != "all":
            params.append((key, value))
    if q:
        params.append(("q", q))
    if product_id:
        params.append(("product_id", product_id))
    if linked_only:
        params.append(("linked", "1"))
    # One offer's changes are opened from that offer, and lead back to it.
    return_to = read_return_to(request)
    base_url = reverse("admin:catalog_product_supplier_changes")
    here = [*params, ("page", str(page_obj.number))] if page_obj.number > 1 else params
    list_url = f"{base_url}?{urlencode(here)}" if here else base_url

    rows = list(page_obj.object_list)
    linked_plans = _linked_plans_of_changes(rows)
    listed_offers = _listed_offers_of_changes(rows)
    offers_url = reverse("admin:catalog_product_supplier_offers")

    changes: list[dict[str, Any]] = []
    for row in rows:
        old_stock = supplier_feed.STOCK_LABELS.get(row.old_stock_status, row.old_stock_status)
        new_stock = supplier_feed.STOCK_LABELS.get(row.new_stock_status, row.new_stock_status)
        local = timezone.localtime(row.detected_at)
        changes.append(
            {
                "id": row.pk,
                "supplier_label": row.supplier.label,
                "supplier_detail_url": with_return_to(
                    reverse(
                        "admin:catalog_product_supplier_detail",
                        kwargs={"supplier_key": row.supplier.key},
                    ),
                    list_url,
                ),
                "product_id": row.product_id,
                "item_name": row.item_name,
                "section_label": supplier_feed.section_label_for(row.section_key),
                "kind": row.kind,
                "kind_label": str(supplier_feed.CHANGE_KIND_LABELS.get(row.kind, row.kind)),
                "kind_tone": CHANGE_TONES.get(row.kind, "neutral"),
                **_price_moves(
                    row.old_price_amount, row.new_price_amount, row.old_currency, row.new_currency
                ),
                "stock_moved": bool(old_stock and new_stock and old_stock != new_stock),
                "old_stock_label": old_stock,
                "new_stock_label": new_stock,
                "inferred": row.inferred,
                "day": local.date(),
                "clock": formatting.to_panel_digits(local.strftime("%H:%M")),
                # A removed offer is not in the offers list, and a link there would find nothing.
                "item_offer_url": (
                    f"{offers_url}?{urlencode({'supplier': row.supplier.key, 'q': row.product_id})}"
                    if (row.supplier_id, row.product_id) in listed_offers
                    else ""
                ),
                "plans": [
                    {
                        "product": link.plan.product.name,
                        "plan": link.plan.title,
                        "url": with_return_to(
                            reverse(
                                "admin:catalog_product_supplier_watch_plan",
                                kwargs={"plan_id": link.plan_id},
                            ),
                            list_url,
                        ),
                    }
                    for link in linked_plans.get((row.supplier_id, row.product_id), [])
                ],
            }
        )

    section_options = [
        ("all", _("همه‌ی بخش‌ها")),
        *[(k, v) for k, v in supplier_feed.SECTION_LABELS.items()],
    ]
    chip_labels = {
        f"supplier:{sup.key}": gettext("تأمین‌کننده: %(value)s") % {"value": sup.label}
        for sup in all_suppliers
    }
    chip_labels |= {
        f"kind:{key}": gettext("نوع تغییر: %(value)s") % {"value": label}
        for key, label in CHANGE_KIND_OPTIONS
    }
    chip_labels |= {
        f"days:{key}": gettext("زمان: %(value)s") % {"value": label}
        for key, label in CHANGE_DAYS_OPTIONS
    }
    chip_labels |= {
        f"section:{section}": gettext("بخش: %(value)s")
        % {"value": supplier_feed.section_label_for(section)},
        f"q:{q}": gettext("جستجو: %(value)s") % {"value": q},
        f"product_id:{product_id}": gettext("شناسه: %(value)s") % {"value": product_id},
        "linked:1": gettext("فقط پیشنهادهای متصل به پلن"),
    }
    today = timezone.localdate()
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("تغییرات پیشنهادها"),
        "changes": changes,
        "days": [
            {"label": _day_label(day, today), "changes": list(group)}
            for day, group in groupby(changes, key=lambda change: change["day"])
        ],
        "page_obj": page_obj,
        "matched_count": paginator.count,
        "base_url": base_url,
        "search_clear_url": (
            with_return_to(
                f"{base_url}?{urlencode([(key, value) for key, value in params if key != 'q'])}",
                return_to,
            )
            if q
            else ""
        ),
        "clear_url": with_return_to(base_url, return_to),
        "return_to": return_to,
        "back_label": gettext("بازگشت به %(place)s") % {"place": place_name(return_to)},
        "suppliers_url": reverse("admin:catalog_product_supplier"),
        "supplier_choices": [
            {
                "key": sup.key,
                "label": sup.label,
                "search_blob": supplier_feed.fold_for_match(f"{sup.label} {sup.key} {sup.handle}"),
                "selected": sup.key in selected_suppliers,
            }
            for sup in all_suppliers
        ],
        "selected_count": len(selected_suppliers),
        "kind_options": CHANGE_KIND_OPTIONS,
        "days_options": CHANGE_DAYS_OPTIONS,
        "section_options": section_options,
        "filters": {
            "kind": kind,
            "section": section,
            "days": days_raw,
            "q": q,
            "product_id": product_id,
            "linked": linked_only,
        },
        "chips": [
            {**chip, "href": with_return_to(chip["href"], return_to)}
            for chip in _change_chips(params, base_url, chip_labels)
        ],
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_changes.html", context))
