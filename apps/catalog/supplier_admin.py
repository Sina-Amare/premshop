"""Owner-only Unfold panel views for multi-supplier catalogs, offers, and changes."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, OuterRef, Q, Subquery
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
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import supplier_feed, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    Product,
    SupplierItem,
    SupplierRefreshJob,
    SupplierSnapshot,
)
from apps.core import formatting

PAGE_SIZE = 60
INSTANT_FILTER_LIMIT = 1_000

SORT_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("supplier", _("ترتیب تأمین‌کننده در هر بخش")),
    ("cheapest_available", _("ارزان‌ترین موجود به‌روز")),
    ("sold", _("بیشترین فروش")),
    ("price_asc", _("ارزان‌ترین")),
    ("price_desc", _("گران‌ترین")),
    ("stock", _("بیشترین موجودی")),
    ("name", _("نام محصول")),
)
OFFER_SORT_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("cheapest_available", _("ارزان‌ترین موجود به‌روز")),
    ("price_asc", _("ارزان‌ترین")),
    ("price_desc", _("گران‌ترین")),
    ("sold", _("بیشترین فروش")),
    ("stock", _("بیشترین موجودی")),
    ("name", _("نام محصول")),
    ("supplier", _("ترتیب تأمین‌کننده")),
)
SORT_KEYS = {key for key, _ in SORT_OPTIONS}

STOCK_FILTER_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی وضعیت‌های موجودی")),
    ("available", _("فقط در دسترس (موجود یا دستی)")),
    ("in_stock", _("موجود با تعداد مشخص")),
    ("manual", _("سفارشی / دستی")),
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
    ("added", _("محصول جدید")),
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

FILTER_QUERY_KEYS = ("section", "q", "stock", "warranty", "type", "sort")
_FILTER_DEFAULTS = {
    "section": "all",
    "q": "",
    "stock": "all",
    "warranty": "all",
    "type": "all",
    "sort": "supplier",
}

WARRANTY_TONES: dict[str, str] = {
    "days_28_plus": "done",
    "full_term": "progress",
    "days_8_27": "progress",
    "short": "attention",
    "conditional": "attention",
    "none": "problem",
    "unknown": "neutral",
}

STOCK_TONES: dict[str, str] = {
    "in_stock": "done",
    "manual": "progress",
    "out_of_stock": "problem",
    "unknown": "neutral",
}

FRESHNESS_LABELS: dict[str, Any] = {
    "fresh": _("به‌روز"),
    "stale": _("قدیمی (بیش از ۶ ساعت)"),
    "unverified": _("تأییدنشده (خطای آخرین بروزرسانی)"),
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
    "added": "progress",
    "removed": "neutral",
}

JOB_STATUS_LABELS: dict[str, Any] = {
    "queued": _("در صف بروزرسانی"),
    "running": _("در حال دریافت فهرست"),
    "succeeded": _("بروزرسانی انجام شد"),
    "failed": _("بروزرسانی ناموفق"),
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
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k != "batch"]
    params.append(("batch", cleaned))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), parts.fragment))


def _safe_return_url(raw: str, *, fallback: str) -> str:
    candidate = (raw or "").strip()
    if not candidate:
        return fallback
    parsed = urlsplit(candidate)
    if parsed.scheme or parsed.netloc or not candidate.startswith("/"):
        return fallback
    dir_prefix = reverse("admin:catalog_product_supplier")
    sup_prefix = reverse("admin:catalog_product_supplier_offers").rsplit("offers/", 1)[0]
    if parsed.path.startswith(dir_prefix) or parsed.path.startswith(sup_prefix):
        return candidate
    return fallback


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
    params: dict[str, str] = {}
    for key in FILTER_QUERY_KEYS:
        raw = request.GET.get(key, "")
        cleaned = (
            supplier_feed.clamp_search_query(raw)
            if key == "q"
            else supplier_feed.sanitize_query_text(raw, max_len=64)
        )
        if cleaned:
            params[key] = cleaned
    if params:
        return redirect(f"{base}?{urlencode(params)}")
    return redirect(base)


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


def _supplier_nav_tabs(active: str) -> list[dict[str, Any]]:
    return [
        {
            "key": "directory",
            "label": _("فهرست تأمین‌کننده‌ها"),
            "href": reverse("admin:catalog_product_supplier"),
            "active": active == "directory",
        },
        {
            "key": "offers",
            "label": _("همه‌ی پیشنهادها"),
            "href": reverse("admin:catalog_product_supplier_offers"),
            "active": active == "offers",
        },
        {
            "key": "changes",
            "label": _("تغییرات اخیر"),
            "href": reverse("admin:catalog_product_supplier_changes"),
            "active": active == "changes",
        },
        {
            "key": "watch",
            "label": _("پایش و قیمت‌گذاری"),
            "href": reverse("admin:catalog_product_supplier_watch"),
            "active": active == "watch",
        },
    ]


def _rate_i18n_payload() -> dict[str, Any]:
    return {
        "currency": gettext("تومان"),
        "unset": gettext("نرخ تتر را وارد کنید"),
        "invalidRate": gettext("نرخ تتر معتبر نیست"),
        "rateHint": gettext(
            "این نرخ مشترک روی همه‌ی تأمین‌کننده‌ها اعمال می‌شود و با تایپ عدد تخمین دلاری/تتری در لحظه به‌روز می‌شود. خالی گذاشتن و ذخیره، نرخ را پاک می‌کند."
        ),
        "showingPattern": gettext("نمایش %(shown)s از %(total)s محصول"),
        "dirShowingPattern": gettext("نمایش %(shown)s از %(total)s تأمین‌کننده"),
        "batchProgressPattern": gettext("در حال بروزرسانی · %(done)s از %(total)s انجام شد"),
        "pollErrorText": gettext("بررسی خودکار وضعیت متوقف شد."),
        "pollRetryLabel": gettext("بررسی دوباره"),
        "pickerAllLabel": gettext("همه‌ی تأمین‌کننده‌ها"),
        "pickerSelectedPattern": gettext("%(count)s انتخاب‌شده"),
        "itemUnit": gettext("محصول"),
        "availUnit": gettext("در دسترس"),
        "copied": gettext("کپی شد"),
        "copyLabel": gettext("کپی شناسه"),
        "copySummaryLabel": gettext("کپی خلاصه"),
        "retryLabel": gettext("تلاش مجدد"),
        "refreshLabel": gettext("بروزرسانی"),
        "dropReviewLabel": gettext("بررسی و تأیید کاهش"),
        "lastAttemptLabel": gettext("آخرین تلاش"),
        "lastSuccessLabel": gettext("پیشنهادهای فعلی از"),
        "retryDoneMessage": gettext("بروزرسانی انجام شد."),
        "retryFailedMessage": gettext(
            "تلاش مجدد ناموفق بود. پیشنهادهای قبلی همچنان نمایش داده می‌شوند."
        ),
        "retryNetworkError": gettext("ارتباط با سرور برای شروع بروزرسانی برقرار نشد."),
        "retryAfterPattern": gettext("امکان تلاش مجدد از %(when)s"),
        "retryCountdownPattern": gettext("امکان تلاش مجدد تا %(seconds)s ثانیه‌ی دیگر."),
        "retryReadyHint": gettext(
            "پیشنهادهای قبلی همچنان فعال‌اند؛ می‌توانید همین تأمین‌کننده را دوباره امتحان کنید."
        ),
        "walletFailedLabel": gettext("آخرین بررسی ناموفق (موجودی قبلی)"),
        "walletUnavailableLabel": gettext("در دسترس نیست"),
        "english": formatting.panel_is_english(),
        "maxRate": supplier_feed.SupplierSnapshot.MAX_USDT_RATE_TOMAN,
    }


def _diff_chips(summary: dict[str, Any] | None) -> list[dict[str, str]]:
    if not isinstance(summary, dict) or summary.get("baseline"):
        return []
    chips: list[dict[str, str]] = []
    mapping = (
        ("price_drops", _("کاهش قیمت"), "done"),
        ("price_hikes", _("افزایش قیمت"), "problem"),
        ("currency_changed", _("تغییر واحد پول"), "attention"),
        ("restocked", _("بازگشت به موجودی"), "done"),
        ("out_of_stock", _("ناموجود شد"), "problem"),
        ("added", _("جدید"), "progress"),
        ("removed", _("حذف‌شده"), "neutral"),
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
        sep = "، " if not formatting.panel_is_english() else ", "
        months = sep.join(formatting.to_panel_digits(m) for m in allowed)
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
            parts.append(f"${promo['unit_usd_price']}")
        if promo.get("unit_local_price") is not None and promo.get("unit_local_currency"):
            parts.append(
                supplier_feed.format_currency_amount(
                    str(promo["unit_local_price"]), str(promo["unit_local_currency"])
                )
            )
        if parts:
            chips.append(" · ".join(parts))
        else:
            chips.append(str(promo.get("type", "")))
    return chips


def _decorate_item(item: dict[str, Any]) -> dict[str, Any]:
    item["warranty_tone"] = WARRANTY_TONES.get(item["warranty_bucket"], "neutral")
    item["stock_tone"] = STOCK_TONES.get(item["stock_status"], "neutral")
    item["freshness_label"] = str(FRESHNESS_LABELS.get(item["supplier_freshness"], ""))
    item["freshness_tone"] = FRESHNESS_TONES.get(item["supplier_freshness"], "neutral")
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
        item["change_hint_tone"] = CHANGE_TONES.get(item["change_hint"], "neutral")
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


def _build_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        grouped.setdefault(item["section_key"], []).append(item)
    groups: list[dict[str, Any]] = []
    ordered_keys = sorted(grouped.keys(), key=lambda key: supplier_feed.SECTION_ORDER.get(key, 999))
    for key in ordered_keys:
        sec_items = grouped[key]
        usd_prices = [
            Decimal(str(it["usd_equivalent_price"]))
            for it in sec_items
            if it.get("usd_equivalent_price")
        ]
        in_stock = sum(1 for it in sec_items if it["stock_status"] in ("in_stock", "manual"))
        min_p = min(usd_prices) if usd_prices else None
        max_p = max(usd_prices) if usd_prices else None
        groups.append(
            {
                "key": key,
                "label": supplier_feed.section_label_for(key),
                "count": len(sec_items),
                "available_count": in_stock,
                "min_price_display": (
                    supplier_feed.format_usd_display(str(min_p)) if min_p is not None else ""
                ),
                "max_price_display": (
                    supplier_feed.format_usd_display(str(max_p)) if max_p is not None else ""
                ),
                "same_price_bounds": min_p == max_p,
                "items": sec_items,
            }
        )
    return groups


def _watch_link_context_for_items(
    item_ids: Sequence[int],
) -> tuple[list[dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    """Fetch bounded Plan choices and existing links for visible offer rows in O(1) queries."""
    plans = list(
        Plan.objects.select_related("product")
        .filter(product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE])
        .only("id", "title", "sort_order", "product__name")
        .order_by("product__name", "sort_order", "id")[:200]
    )
    if not plans:
        plans = list(
            Plan.objects.select_related("product")
            .only("id", "title", "sort_order", "product__name")
            .order_by("product__name", "sort_order", "id")[:50]
        )
    plan_choices = [{"id": p.pk, "label": f"{p.product.name} · {p.title}"} for p in plans]
    linked_by_item: dict[int, list[dict[str, Any]]] = {}
    if item_ids:
        links = (
            PlanSupplierLink.objects.filter(supplier_item_id__in=item_ids)
            .select_related("plan", "plan__product", "supplier_item")
            .prefetch_related("plan__product__specs", "plan__product__sections")
            .order_by("priority", "id")
        )
        for lnk in links:
            verification_label = ""
            if lnk.verified_at is None:
                verification_label = gettext("در انتظار تأیید")
            elif lnk.verified_offer_fingerprint != supplier_watch.compute_offer_fingerprint(
                lnk.supplier_item
            ) or lnk.verified_promise_fingerprint != supplier_watch.compute_promise_fingerprint(
                lnk.plan
            ):
                verification_label = gettext("نیاز به تأیید دوباره")
            role_label = (
                gettext("اصلی")
                if lnk.priority == 1
                else gettext("جایگزین %(num)s")
                % {"num": formatting.to_panel_digits(lnk.priority - 1)}
            )
            linked_by_item.setdefault(lnk.supplier_item_id, []).append(
                {
                    "plan_id": lnk.plan_id,
                    "product_name": lnk.plan.product.name,
                    "plan_title": lnk.plan.title,
                    "role_label": role_label,
                    "verification_label": verification_label,
                    "plan_url": (
                        reverse(
                            "admin:catalog_product_supplier_watch_plan",
                            kwargs={"plan_id": lnk.plan_id},
                        )
                        + f"#link-{lnk.pk}"
                    ),
                }
            )
    return plan_choices, linked_by_item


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


_DIR_STATUS_KEYS = {"all", "fresh", "attention", "stale", "manual"}
_DIR_SORT_KEYS = {"default", "items_desc", "recent", "name", "errors_first"}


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
    if snapshot.retry_after_until and snapshot.retry_after_until > now:
        wait = max(1, int((snapshot.retry_after_until - now).total_seconds()))
        return wait, "rate_limited", snapshot.retry_after_until
    if snapshot.refresh_token and snapshot.refresh_expires_at and snapshot.refresh_expires_at > now:
        wait = max(1, int((snapshot.refresh_expires_at - now).total_seconds()))
        return wait, "refresh_in_progress", snapshot.refresh_expires_at
    if snapshot.last_attempted_at is not None:
        elapsed = (now - snapshot.last_attempted_at).total_seconds()
        if elapsed < supplier_feed.COOLDOWN_SECONDS:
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
    error_text = (
        supplier_feed.error_message(
            snapshot.last_error_code,
            wait_seconds=wait_seconds if snapshot.last_error_code == "rate_limited" else None,
        )
        if snapshot.last_error_code
        else ""
    )

    if not api_connected:
        recovery_kind = "manual"
        next_action_kind = "none"
        next_action_label = ""
        next_action_hint = ""
    elif active_job is not None:
        recovery_kind = "active_job"
        next_action_kind = "pending"
        next_action_label = str(JOB_STATUS_LABELS.get(active_job.status, active_job.status))
        next_action_hint = ""
    elif has_drop_confirm:
        recovery_kind = "suspicious_drop"
        next_action_kind = "drop_review"
        next_action_label = str(_("بررسی و تأیید کاهش"))
        next_action_hint = str(
            _("فهرست قبلی همچنان فعال است. کاهش محصول‌ها را بررسی و در صورت صحت تأیید کنید.")
        )
    elif wait_reason == "rate_limited" and wait_seconds is not None:
        recovery_kind = "rate_limited"
        next_action_kind = "wait"
        next_action_label = str(_("تلاش مجدد"))
        next_action_hint = gettext("محدودیت نرخ تأمین‌کننده؛ امکان تلاش مجدد در %(when)s.") % {
            "when": retry_after_display
        }
    elif wait_reason == "cooldown" and wait_seconds is not None:
        recovery_kind = "cooldown"
        next_action_kind = "wait"
        next_action_label = (
            str(_("تلاش مجدد"))
            if snapshot.last_error_code or snapshot.fetched_at is None
            else str(_("بروزرسانی"))
        )
        next_action_hint = gettext("امکان تلاش مجدد تا %(seconds)s ثانیه‌ی دیگر.") % {
            "seconds": formatting.to_panel_digits(wait_seconds)
        }
    elif snapshot.last_error_code or snapshot.fetched_at is None:
        recovery_kind = "retryable_error"
        next_action_kind = "retry"
        next_action_label = str(_("تلاش مجدد"))
        next_action_hint = (
            str(
                _(
                    "پیشنهادهای قبلی همچنان فعال‌اند؛ می‌توانید همین تأمین‌کننده را دوباره امتحان کنید."
                )
            )
            if snapshot.fetched_at
            else str(
                _("هنوز فهرستی دریافت نشده؛ می‌توانید همین تأمین‌کننده را دوباره امتحان کنید.")
            )
        )
    else:
        recovery_kind = "ok"
        next_action_kind = "refresh"
        next_action_label = str(_("بروزرسانی"))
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
    if not api_connected:
        status_bucket = "manual"
    elif snapshot.last_error_code or freshness == "never":
        status_bucket = "attention"
    elif freshness == "stale":
        status_bucket = "stale"
    else:
        status_bucket = "fresh"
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
        "status_bucket": status_bucket,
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
    }


def _status_url_and_batch(request: HttpRequest) -> tuple[str, dict[str, Any] | None]:
    batch = _batch_summary(request.GET.get("batch", ""))
    base_status = reverse("admin:catalog_product_supplier_status")
    if batch is not None and (batch["queued"] + batch["running"] > 0):
        return f"{base_status}?{urlencode({'batch': batch['id']})}", batch
    return base_status, None


def supplier_directory_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """List all owner-managed suppliers with balances, freshness, diff chips, and Refresh All."""
    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

    supplier_feed.reconcile_legacy_rate_if_needed()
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
    saved_rate = supplier_feed.get_shared_usdt_rate()
    rate_input_value = (
        formatting.panel_toman(saved_rate, with_unit=False) if saved_rate is not None else ""
    )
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
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("فهرست تأمین‌کننده‌ها"),
        "nav_tabs": _supplier_nav_tabs("directory"),
        "suppliers": cards,
        "supplier_count": len(cards),
        "overview": overview,
        "pending_slots": pending_slots,
        "configured_count": len(configured_keys),
        "has_active_jobs": has_active_jobs,
        "batch_summary": batch_summary,
        "status_url": status_url,
        "refresh_all_url": reverse("admin:catalog_product_supplier_refresh_all"),
        "retry_failed_url": reverse("admin:catalog_product_supplier_retry_failed"),
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "offers_url": reverse("admin:catalog_product_supplier_offers"),
        "changes_url": reverse("admin:catalog_product_supplier_changes"),
        "return_url": return_url,
        "dir_filters": {"status": dir_status, "q": dir_q, "sort": dir_sort},
        "rate_input_value": rate_input_value,
        "saved_rate": saved_rate,
        "kind_choices": SupplierSnapshot.Kind.choices,
        "form_values": form_values,
        "form_error": form_error,
        "form_open": bool(form_error) or not cards,
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_directory.html", context))


def supplier_shared_rate_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Update the shared shop USDT-to-toman rate across all suppliers."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    target = _safe_return_url(request.POST.get("next", ""), fallback=fallback)
    if "usdt_rate" not in request.POST:
        messages.error(request, _("مقدار نرخ تتر فرستاده نشد."))
        return redirect(target)
    try:
        parsed_rate = supplier_feed.parse_toman_rate(request.POST["usdt_rate"])
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(target)
    supplier_feed.save_shared_usdt_rate(parsed_rate)
    if parsed_rate is None:
        messages.success(request, _("نرخ مشترک تتر پاک شد."))
    else:
        messages.success(
            request,
            gettext("نرخ مشترک تتر روی %(rate)s ذخیره شد.")
            % {"rate": supplier_feed.format_estimate_toman(parsed_rate)},
        )
    return redirect(target)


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
        messages.success(
            request,
            gettext("بروزرسانی %(count)s تأمین‌کننده در صف پس‌زمینه ثبت شد.")
            % {"count": formatting.to_panel_digits(len(queued))},
        )
    if skipped:
        messages.warning(
            request,
            gettext(
                "%(count)s تأمین‌کننده فعلاً قابل صف‌گذاری نبود (در حال اجرا یا محدودیت زمانی)."
            )
            % {"count": formatting.to_panel_digits(len(skipped))},
        )
    return redirect(_with_batch_param(target, batch_id) if queued else target)


def supplier_retry_failed_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Enqueue background refreshes only for configured suppliers that errored or never fetched."""
    _require_owner(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    fallback = reverse("admin:catalog_product_supplier")
    target = _safe_return_url(request.POST.get("next", ""), fallback=fallback)
    batch_id, queued, skipped = supplier_feed.enqueue_failed_refreshes()
    if not queued and not skipped:
        messages.info(request, gettext("تأمین‌کننده‌ی ناموفقی برای تلاش مجدد وجود ندارد."))
        return redirect(target)
    if queued:
        messages.success(
            request,
            gettext("تلاش مجدد برای %(count)s تأمین‌کننده در صف پس‌زمینه ثبت شد.")
            % {"count": formatting.to_panel_digits(len(queued))},
        )
    if skipped:
        messages.warning(
            request,
            gettext(
                "%(count)s تأمین‌کننده فعلاً قابل صف‌گذاری نبود (در حال اجرا یا محدودیت زمانی)."
            )
            % {"count": formatting.to_panel_digits(len(skipped))},
        )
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
    if not api_connected:
        status_bucket = "manual"
    elif snap.last_error_code or freshness == "never":
        status_bucket = "attention"
    elif freshness == "stale":
        status_bucket = "stale"
    else:
        status_bucket = "fresh"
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
        "status_bucket": status_bucket,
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
                "error_message": (
                    supplier_feed.error_message(job.error_code) if job.error_code else ""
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
    configured_keys = supplier_feed.list_configured_keys()
    existing_keys = {row["key"] for row in payload_suppliers}
    pending_count = sum(1 for key in configured_keys if key not in existing_keys)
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
            + pending_count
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

    messages.success(
        request,
        gettext("بروزرسانی تأمین‌کننده در صف پس‌زمینه ثبت شد."),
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
    return {
        "id": cleaned,
        "total": queued + running + succeeded + failed,
        "queued": queued,
        "running": running,
        "succeeded": succeeded,
        "failed": failed,
        "done": succeeded + failed,
    }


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
                "batch": batch,
                "overview": overview,
                "suppliers": payload_suppliers,
            }
        )
    )


def supplier_catalog_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str = supplier_feed.SNAPSHOT_KEY
) -> HttpResponse:
    """Render one supplier's catalog or handle queued refresh, shared rate, and profile edits."""
    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

    supplier_feed.reconcile_legacy_rate_if_needed()
    supplier_feed.reconcile_legacy_snapshots_if_needed()

    snapshot = supplier_feed.get_snapshot(key=supplier_key)
    configured = supplier_feed.is_api_configured_for(supplier_key)
    if snapshot is None and not configured and supplier_key != supplier_feed.SNAPSHOT_KEY:
        raise Http404

    rate_error = ""
    rate_input_override: str | None = None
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
                        gettext("فهرست تأمین‌کننده با %(count)s محصول بروزرسانی شد.")
                        % {"count": job.item_count},
                    )
                elif job.status == SupplierRefreshJob.Status.FAILED:
                    messages.error(
                        request,
                        supplier_feed.error_message(job.error_code or "upstream_error"),
                    )
                else:
                    messages.success(
                        request,
                        _("درخواست بروزرسانی در صف پس‌زمینه ثبت شد و به‌زودی اعمال می‌شود."),
                    )
            return _redirect_with_filters(request, supplier_key=supplier_key)
        if action == "save_rate":
            if "usdt_rate" not in request.POST:
                rate_error = str(_("مقدار نرخ تتر فرستاده نشد."))
            else:
                raw_rate = request.POST["usdt_rate"]
                try:
                    parsed_rate = supplier_feed.parse_toman_rate(raw_rate)
                except ValidationError as exc:
                    rate_error = " ".join(exc.messages)
                    rate_input_override = raw_rate
                else:
                    supplier_feed.save_shared_usdt_rate(parsed_rate)
                    if parsed_rate is None:
                        messages.success(request, _("نرخ مشترک تتر پاک شد."))
                    else:
                        messages.success(
                            request,
                            gettext("نرخ مشترک تتر روی %(rate)s ذخیره شد.")
                            % {"rate": supplier_feed.format_estimate_toman(parsed_rate)},
                        )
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
    saved_rate = supplier_feed.get_shared_usdt_rate()
    filters = _read_filters(request, default_sort="supplier")

    stats = {"total": 0, "in_stock": 0, "manual": 0, "out_of_stock": 0}
    product_types: list[str] = []
    if snapshot is not None:
        agg = SupplierItem.objects.filter(supplier=snapshot, is_active=True).aggregate(
            total=Count("id"),
            in_stock=Count("id", filter=Q(stock_status="in_stock")),
            manual=Count("id", filter=Q(stock_status="manual")),
            out_of_stock=Count("id", filter=Q(stock_status="out_of_stock")),
        )
        stats = {k: int(v or 0) for k, v in agg.items()}
        product_types = sorted(
            {
                str(pt)
                for pt in SupplierItem.objects.filter(supplier=snapshot, is_active=True)
                .exclude(product_type="")
                .order_by("product_type")
                .values_list("product_type", flat=True)
                .distinct()
            }
        )

    type_options = [
        ("all", _("همه‌ی نوع‌ها")),
        *[(pt, str(supplier_feed.PRODUCT_TYPE_LABELS.get(pt, pt))) for pt in product_types],
    ]

    qs, section_counts = supplier_feed.query_supplier_items(
        supplier_keys=[supplier_key],
        section=filters["section"],
        q=filters["q"],
        stock=filters["stock"],
        warranty=filters["warranty"],
        product_type=filters["type"],
        sort=filters["sort"],
        group_by_section=True,
        now=now,
    )

    has_narrowing_filter = any(
        [
            filters["section"] != "all",
            bool(filters["q"]),
            filters["stock"] != "all",
            filters["warranty"] != "all",
            filters["type"] != "all",
        ]
    )
    use_instant = stats["total"] <= INSTANT_FILTER_LIMIT and not has_narrowing_filter
    page_obj = None
    if use_instant:
        raw_objs = list(qs)
        matched_count = len(raw_objs)
    else:
        paginator = Paginator(qs, PAGE_SIZE)
        page_obj = paginator.get_page(request.GET.get("page"))
        raw_objs = list(page_obj.object_list)
        matched_count = paginator.count

    watch_plan_choices, linked_by_item = _watch_link_context_for_items([obj.pk for obj in raw_objs])
    filtered_items = []
    for obj in raw_objs:
        decorated = _decorate_item(
            supplier_feed.serialize_supplier_item(obj, rate_toman=saved_rate, now=now)
        )
        item_links = linked_by_item.get(obj.pk, [])
        linked_ids = {lp["plan_id"] for lp in item_links}
        decorated["linked_plans"] = item_links
        decorated["available_watch_plans"] = [
            p for p in watch_plan_choices if p["id"] not in linked_ids
        ]
        filtered_items.append(decorated)

    base_params = {
        k: v
        for k, v in filters.items()
        if k != "section" and v and v != _FILTER_DEFAULTS.get(k, "")
    }
    base_url = reverse(
        "admin:catalog_product_supplier_detail", kwargs={"supplier_key": supplier_key}
    )
    section_pills: list[dict[str, Any]] = [
        {
            "key": "all",
            "label": str(_("همه‌ی بخش‌ها")),
            "count": sum(section_counts.values()),
            "active": filters["section"] == "all",
            "href": f"{base_url}?{urlencode(base_params)}" if base_params else base_url,
        }
    ]
    for sec_key, sec_label in supplier_feed.SECTION_LABELS.items():
        count = section_counts.get(sec_key, 0)
        if count == 0 and filters["section"] != sec_key:
            continue
        sec_params = {**base_params, "section": sec_key}
        section_pills.append(
            {
                "key": sec_key,
                "label": str(sec_label),
                "count": count,
                "active": filters["section"] == sec_key,
                "href": f"{base_url}?{urlencode(sec_params)}",
            }
        )

    wait_seconds: int | None = None
    wait_reason = ""
    active_job = None
    if snapshot is not None:
        active_job = _active_jobs_by_supplier().get(snapshot.pk)
        if snapshot.retry_after_until and snapshot.retry_after_until > now:
            wait_seconds = max(1, int((snapshot.retry_after_until - now).total_seconds()))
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
            if elapsed < supplier_feed.COOLDOWN_SECONDS:
                wait_seconds = max(1, int(supplier_feed.COOLDOWN_SECONDS - elapsed + 0.999))
                wait_reason = "cooldown"

    rate_input_value = (
        rate_input_override
        if rate_input_override is not None
        else (formatting.panel_toman(saved_rate, with_unit=False) if saved_rate is not None else "")
    )
    has_active_filters = has_narrowing_filter or filters["sort"] != "supplier"
    last_error_code = snapshot.last_error_code if snapshot is not None else ""
    last_error_message = (
        supplier_feed.error_message(
            last_error_code,
            wait_seconds=wait_seconds if last_error_code == "rate_limited" else None,
        )
        if last_error_code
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

    pagination_base = urlencode(
        {k: v for k, v in filters.items() if v and v != _FILTER_DEFAULTS.get(k, "")}
    )
    status_url, batch_summary = _status_url_and_batch(request)
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": supplier_label,
        "nav_tabs": _supplier_nav_tabs(""),
        "supplier_key": supplier_key,
        "supplier_label": supplier_label,
        "supplier_kind_label": (
            snapshot.get_kind_display()
            if snapshot is not None
            else str(SupplierSnapshot.Kind.TELEGRAM_BOT.label)
        ),
        "supplier_avatar_url": _avatar_url(snapshot),
        "supplier_monogram": snapshot.monogram if snapshot is not None else "SP",
        "directory_url": reverse("admin:catalog_product_supplier"),
        "detail_url": base_url,
        "status_url": status_url,
        "batch_summary": batch_summary,
        "changes_url": f"{reverse('admin:catalog_product_supplier_changes')}?{urlencode({'supplier': supplier_key})}",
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
        "diff_highlights": [
            {
                **h,
                "kind_label": str(
                    supplier_feed.CHANGE_KIND_LABELS.get(h.get("kind", ""), h.get("kind", ""))
                ),
            }
            for h in (
                (snapshot.last_diff_summary or {}).get("highlights", [])
                if snapshot is not None and isinstance(snapshot.last_diff_summary, dict)
                else []
            )
            if isinstance(h, dict)
        ],
        "active_job_status": active_job.status if active_job is not None else "",
        "active_job_label": (
            str(JOB_STATUS_LABELS.get(active_job.status, "")) if active_job is not None else ""
        ),
        "stats": stats,
        "filters": filters,
        "has_active_filters": has_active_filters,
        "is_full_snapshot": use_instant,
        "page_obj": page_obj,
        "pagination_base": pagination_base,
        "section_pills": section_pills,
        "groups": _build_groups(filtered_items),
        "matched_count": matched_count,
        "sort_options": SORT_OPTIONS,
        "stock_options": STOCK_FILTER_OPTIONS,
        "warranty_options": [
            ("all", _("همه‌ی وضعیت‌های گارانتی")),
            *[
                (
                    key,
                    _("۲۸ روز و بیشتر (شامل مشروط‌ها)") if key == "days_28_plus" else label,
                )
                for key, label in supplier_feed.WARRANTY_BUCKETS
            ],
        ],
        "type_options": type_options,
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
        "rate_input_value": rate_input_value,
        "rate_error": rate_error,
        "saved_rate": saved_rate,
        "watch_plan_choices": watch_plan_choices,
        "watch_link_create_url": reverse("admin:catalog_product_supplier_watch_link_create"),
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_catalog.html", context))


def supplier_offers_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Owner-only cross-supplier price-sorted offer list (paginated, Apply Filters)."""
    _require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    supplier_feed.reconcile_legacy_rate_if_needed()
    supplier_feed.reconcile_legacy_snapshots_if_needed()

    now = timezone.now()
    all_suppliers = list(
        SupplierSnapshot.objects.only(
            "id", "key", "display_name", "handle", "fetched_at", "last_error_code", "sort_order"
        ).order_by("sort_order", "id")
    )
    valid_keys = {sup.key for sup in all_suppliers}
    selected_suppliers = [key for key in request.GET.getlist("supplier") if key in valid_keys]
    filters = _read_filters(request, default_sort="cheapest_available")

    distinct_currencies = sorted(
        {
            str(cur).strip().upper()
            for cur in SupplierItem.objects.filter(is_active=True)
            .exclude(price_currency="")
            .order_by("price_currency")
            .values_list("price_currency", flat=True)
            .distinct()
        }
    )
    currency_options: list[tuple[str, Any]] = [("all", _("همه‌ی واحدهای پول"))]
    if any(c in supplier_feed.USD_EQUIVALENT_CURRENCIES for c in distinct_currencies):
        currency_options.append(("usd_group", _("دلار و تتر (USD / USDT)")))
    for code in distinct_currencies:
        currency_options.append((code, code))
    valid_currency_keys = {k for k, _ in currency_options}
    raw_currency = request.GET.get("currency", "all").strip()
    currency_filter = (
        raw_currency
        if raw_currency in valid_currency_keys
        else (raw_currency.upper() if raw_currency.upper() in valid_currency_keys else "all")
    )
    raw_min_usd = supplier_feed.sanitize_query_text(request.GET.get("min_usd", ""), max_len=32)
    raw_max_usd = supplier_feed.sanitize_query_text(request.GET.get("max_usd", ""), max_len=32)
    min_usd_dec: Decimal | None = None
    max_usd_dec: Decimal | None = None
    min_usd_invalid = False
    max_usd_invalid = False
    price_errors: list[str] = []
    try:
        min_usd_dec = supplier_feed.parse_usd_bound(raw_min_usd)
    except ValidationError as exc:
        min_usd_invalid = True
        price_errors.extend(exc.messages)
    try:
        max_usd_dec = supplier_feed.parse_usd_bound(raw_max_usd)
    except ValidationError as exc:
        max_usd_invalid = True
        for msg in exc.messages:
            if msg not in price_errors:
                price_errors.append(msg)
    price_filter_error = " ".join(price_errors)
    fresh_only = request.GET.get("fresh", "").strip() == "1"
    filters["currency"] = currency_filter
    filters["min_usd"] = (
        raw_min_usd
        if min_usd_invalid
        else (supplier_feed._trim_decimal_str(min_usd_dec) if min_usd_dec is not None else "")
    )
    filters["max_usd"] = (
        raw_max_usd
        if max_usd_invalid
        else (supplier_feed._trim_decimal_str(max_usd_dec) if max_usd_dec is not None else "")
    )
    filters["fresh"] = "1" if fresh_only else ""

    product_types = sorted(
        {
            str(pt)
            for pt in SupplierItem.objects.filter(is_active=True)
            .exclude(product_type="")
            .order_by("product_type")
            .values_list("product_type", flat=True)
            .distinct()
        }
    )
    type_options = [
        ("all", _("همه‌ی نوع‌ها")),
        *[(pt, str(supplier_feed.PRODUCT_TYPE_LABELS.get(pt, pt))) for pt in product_types],
    ]

    if price_filter_error:
        qs = SupplierItem.objects.none()
        section_counts: dict[str, int] = {}
    else:
        qs, section_counts = supplier_feed.query_supplier_items(
            supplier_keys=selected_suppliers if selected_suppliers else None,
            section=filters["section"],
            q=filters["q"],
            stock=filters["stock"],
            warranty=filters["warranty"],
            product_type=filters["type"],
            currency=currency_filter,
            min_usd=min_usd_dec,
            max_usd=max_usd_dec,
            fresh_only=fresh_only,
            sort=filters["sort"],
            now=now,
        )
    paginator = Paginator(qs, PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    saved_rate = supplier_feed.get_shared_usdt_rate()
    page_objs = list(page_obj.object_list)
    watch_plan_choices, linked_by_item = _watch_link_context_for_items(
        [obj.pk for obj in page_objs]
    )
    offers = []
    for obj in page_objs:
        decorated = _decorate_item(
            supplier_feed.serialize_supplier_item(obj, rate_toman=saved_rate, now=now)
        )
        item_links = linked_by_item.get(obj.pk, [])
        linked_ids = {lp["plan_id"] for lp in item_links}
        decorated["linked_plans"] = item_links
        decorated["available_watch_plans"] = [
            p for p in watch_plan_choices if p["id"] not in linked_ids
        ]
        offers.append(decorated)

    base_url = reverse("admin:catalog_product_supplier_offers")
    base_params_list: list[tuple[str, str]] = [("supplier", key) for key in selected_suppliers]
    offer_defaults = {
        **_FILTER_DEFAULTS,
        "sort": "cheapest_available",
        "currency": "all",
        "min_usd": "",
        "max_usd": "",
        "fresh": "",
    }
    for k, v in filters.items():
        if k == "section":
            continue
        if v and v != offer_defaults.get(k, ""):
            base_params_list.append((k, v))

    section_pills: list[dict[str, Any]] = [
        {
            "key": "all",
            "label": str(_("همه‌ی بخش‌ها")),
            "count": sum(section_counts.values()),
            "active": filters["section"] == "all",
            "href": (f"{base_url}?{urlencode(base_params_list)}" if base_params_list else base_url),
        }
    ]
    for sec_key, sec_label in supplier_feed.SECTION_LABELS.items():
        count = section_counts.get(sec_key, 0)
        if count == 0 and filters["section"] != sec_key:
            continue
        pill_params = [*base_params_list, ("section", sec_key)]
        section_pills.append(
            {
                "key": sec_key,
                "label": str(sec_label),
                "count": count,
                "active": filters["section"] == sec_key,
                "href": f"{base_url}?{urlencode(pill_params)}",
            }
        )

    full_params_list = list(base_params_list)
    if filters["section"] != "all":
        full_params_list.append(("section", filters["section"]))
    pagination_base = urlencode(full_params_list)

    supplier_choices = [
        {
            "key": sup.key,
            "label": sup.label,
            "handle": sup.handle,
            "search_blob": supplier_feed.fold_for_match(f"{sup.label} {sup.key} {sup.handle}"),
            "selected": sup.key in selected_suppliers,
            "freshness": supplier_feed.supplier_freshness_state(sup, now=now),
            "freshness_label": str(
                FRESHNESS_LABELS.get(supplier_feed.supplier_freshness_state(sup, now=now), "")
            ),
        }
        for sup in all_suppliers
    ]
    selected_supplier_chips = [
        {"key": ch["key"], "label": ch["label"]} for ch in supplier_choices if ch["selected"]
    ]
    active_jobs = _active_jobs_by_supplier()
    status_url, batch_summary = _status_url_and_batch(request)
    has_active_jobs = bool(active_jobs) or bool(
        batch_summary and (batch_summary["queued"] + batch_summary["running"] > 0)
    )
    has_active_filters = bool(
        selected_suppliers
        or filters["section"] != "all"
        or filters["q"]
        or filters["stock"] != "all"
        or filters["warranty"] != "all"
        or filters["type"] != "all"
        or filters["currency"] != "all"
        or filters["min_usd"]
        or filters["max_usd"]
        or fresh_only
        or filters["sort"] != "cheapest_available"
    )
    rate_input_value = (
        formatting.panel_toman(saved_rate, with_unit=False) if saved_rate is not None else ""
    )
    total_active = SupplierItem.objects.filter(is_active=True).count()

    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("همه‌ی پیشنهادهای تأمین‌کننده‌ها"),
        "nav_tabs": _supplier_nav_tabs("offers"),
        "offers": offers,
        "page_obj": page_obj,
        "matched_count": paginator.count,
        "total_items": total_active,
        "pagination_base": pagination_base,
        "base_url": base_url,
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "refresh_all_url": reverse("admin:catalog_product_supplier_refresh_all"),
        "status_url": status_url,
        "batch_summary": batch_summary,
        "return_url": f"{base_url}?{pagination_base}" if pagination_base else base_url,
        "configured_count": len(supplier_feed.list_configured_keys()),
        "has_active_jobs": has_active_jobs,
        "supplier_choices": supplier_choices,
        "selected_suppliers": selected_suppliers,
        "selected_supplier_chips": selected_supplier_chips,
        "section_pills": section_pills,
        "filters": filters,
        "price_filter_error": price_filter_error,
        "min_usd_invalid": min_usd_invalid,
        "max_usd_invalid": max_usd_invalid,
        "has_active_filters": has_active_filters,
        "sort_options": OFFER_SORT_OPTIONS,
        "stock_options": STOCK_FILTER_OPTIONS,
        "currency_options": currency_options,
        "warranty_options": [
            ("all", _("همه‌ی وضعیت‌های گارانتی")),
            *[
                (
                    key,
                    _("۲۸ روز و بیشتر (شامل مشروط‌ها)") if key == "days_28_plus" else label,
                )
                for key, label in supplier_feed.WARRANTY_BUCKETS
            ],
        ],
        "type_options": type_options,
        "rate_input_value": rate_input_value,
        "saved_rate": saved_rate,
        "watch_plan_choices": watch_plan_choices,
        "watch_link_create_url": reverse("admin:catalog_product_supplier_watch_link_create"),
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_offers.html", context))


def supplier_changes_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Owner-only paginated recent price, currency, stock, and catalog changes."""
    _require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    all_suppliers = list(
        SupplierSnapshot.objects.only("id", "key", "display_name", "handle", "sort_order").order_by(
            "sort_order", "id"
        )
    )
    valid_keys = {sup.key for sup in all_suppliers}
    selected_suppliers = [key for key in request.GET.getlist("supplier") if key in valid_keys]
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
    days_int = int(days_raw) if days_raw != "all" else None
    q = supplier_feed.clamp_search_query(request.GET.get("q", ""))
    product_id = supplier_feed.sanitize_query_text(request.GET.get("product_id", ""), max_len=128)

    qs = supplier_feed.query_supplier_changes(
        supplier_keys=selected_suppliers if selected_suppliers else None,
        kind=kind,
        section=section,
        days=days_int,
        q=q,
        product_id=product_id,
    )
    paginator = Paginator(qs, PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    changes: list[dict[str, Any]] = []
    for row in page_obj.object_list:
        old_price = (
            supplier_feed.format_currency_amount(
                supplier_feed._trim_decimal_str(row.old_price_amount),
                row.old_currency or "USD",
            )
            if row.old_price_amount is not None
            else ""
        )
        new_price = (
            supplier_feed.format_currency_amount(
                supplier_feed._trim_decimal_str(row.new_price_amount),
                row.new_currency or "USD",
            )
            if row.new_price_amount is not None
            else ""
        )
        changes.append(
            {
                "id": row.pk,
                "supplier_key": row.supplier.key,
                "supplier_label": row.supplier.label,
                "supplier_avatar_url": _avatar_url(row.supplier),
                "supplier_monogram": row.supplier.monogram,
                "supplier_detail_url": reverse(
                    "admin:catalog_product_supplier_detail",
                    kwargs={"supplier_key": row.supplier.key},
                ),
                "product_id": row.product_id,
                "item_name": row.item_name,
                "brand_logo": supplier_feed.resolve_brand_logo(row.item_name),
                "section_label": supplier_feed.section_label_for(row.section_key),
                "kind": row.kind,
                "kind_label": str(supplier_feed.CHANGE_KIND_LABELS.get(row.kind, row.kind)),
                "kind_tone": CHANGE_TONES.get(row.kind, "neutral"),
                "old_price_display": old_price,
                "new_price_display": new_price,
                "old_stock_label": (
                    str(supplier_feed.STOCK_LABELS.get(row.old_stock_status, row.old_stock_status))
                    if row.old_stock_status
                    else ""
                ),
                "new_stock_label": (
                    str(supplier_feed.STOCK_LABELS.get(row.new_stock_status, row.new_stock_status))
                    if row.new_stock_status
                    else ""
                ),
                "inferred": row.inferred,
                "detected_at": row.detected_at,
                "item_offer_url": (
                    f"{reverse('admin:catalog_product_supplier_offers')}?"
                    f"{urlencode({'supplier': row.supplier.key, 'q': row.product_id})}"
                ),
            }
        )

    params_list: list[tuple[str, str]] = [("supplier", key) for key in selected_suppliers]
    if kind != "all":
        params_list.append(("kind", kind))
    if section != "all":
        params_list.append(("section", section))
    if days_raw != "all":
        params_list.append(("days", days_raw))
    if q:
        params_list.append(("q", q))
    if product_id:
        params_list.append(("product_id", product_id))
    base_url = reverse("admin:catalog_product_supplier_changes")

    supplier_choices = [
        {
            "key": sup.key,
            "label": sup.label,
            "handle": sup.handle,
            "search_blob": supplier_feed.fold_for_match(f"{sup.label} {sup.key} {sup.handle}"),
            "selected": sup.key in selected_suppliers,
        }
        for sup in all_suppliers
    ]
    selected_supplier_chips = [
        {"key": ch["key"], "label": ch["label"]} for ch in supplier_choices if ch["selected"]
    ]
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("تغییرات اخیر تأمین‌کننده‌ها"),
        "nav_tabs": _supplier_nav_tabs("changes"),
        "changes": changes,
        "page_obj": page_obj,
        "matched_count": paginator.count,
        "pagination_base": urlencode(params_list),
        "base_url": base_url,
        "supplier_choices": supplier_choices,
        "selected_suppliers": selected_suppliers,
        "selected_supplier_chips": selected_supplier_chips,
        "kind_options": CHANGE_KIND_OPTIONS,
        "days_options": CHANGE_DAYS_OPTIONS,
        "section_options": [
            ("all", _("همه‌ی بخش‌ها")),
            *[(k, v) for k, v in supplier_feed.SECTION_LABELS.items()],
        ],
        "filters": {
            "kind": kind,
            "section": section,
            "days": days_raw,
            "q": q,
            "product_id": product_id,
        },
        "has_active_filters": bool(params_list),
        "supplier_i18n": _rate_i18n_payload(),
    }
    return _private(render(request, "admin/catalog/supplier_changes.html", context))
