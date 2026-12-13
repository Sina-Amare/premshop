"""Owner-only Unfold panel view for browsing and refreshing the supplier snapshot."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseNotAllowed,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import supplier_feed
from apps.catalog.models import SupplierSnapshot
from apps.core import formatting

SORT_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("supplier", _("ترتیب تأمین‌کننده در هر بخش")),
    ("sold", _("بیشترین فروش")),
    ("price_asc", _("ارزان‌ترین")),
    ("price_desc", _("گران‌ترین")),
    ("stock", _("بیشترین موجودی")),
    ("name", _("نام محصول")),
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


def _read_filters(request: HttpRequest) -> dict[str, str]:
    section = request.GET.get("section", "all").strip()
    if section != "all" and section not in supplier_feed.SECTION_LABELS:
        section = "all"
    stock = request.GET.get("stock", "all").strip()
    if stock not in STOCK_FILTER_KEYS:
        stock = "all"
    warranty = request.GET.get("warranty", "all").strip()
    if warranty != "all" and warranty not in supplier_feed.WARRANTY_LABELS:
        warranty = "all"
    product_type = request.GET.get("type", "all").strip()
    if len(product_type) > 64:
        product_type = "all"
    sort = request.GET.get("sort", "supplier").strip()
    if sort not in SORT_KEYS:
        sort = "supplier"
    return {
        "section": section,
        "q": request.GET.get("q", "").strip()[:120],
        "stock": stock,
        "warranty": warranty,
        "type": product_type,
        "sort": sort,
    }


def _redirect_with_filters(request: HttpRequest, *, supplier_key: str) -> HttpResponse:
    base = reverse("admin:catalog_product_supplier_detail", kwargs={"supplier_key": supplier_key})
    params: dict[str, str] = {}
    for key in FILTER_QUERY_KEYS:
        raw = request.GET.get(key, "").strip()
        if raw:
            params[key] = raw[:120] if key == "q" else raw
    if params:
        return redirect(f"{base}?{urlencode(params)}")
    return redirect(base)


def _avatar_url(snapshot: SupplierSnapshot | None) -> str:
    if snapshot is None or not snapshot.avatar_sha256:
        return ""
    base = reverse("admin:catalog_product_supplier_avatar", kwargs={"supplier_key": snapshot.key})
    return f"{base}?v={snapshot.avatar_sha256[:12]}"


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


def _supplier_card_data(snapshot: SupplierSnapshot, *, index: int) -> dict[str, Any]:
    raw_items = snapshot.items or []
    avail_count = sum(1 for row in raw_items if row.get("stock_status") in ("in_stock", "manual"))
    api_connected = supplier_feed.is_api_configured_for(snapshot.key)
    return {
        "index": index,
        "key": snapshot.key,
        "label": snapshot.label,
        "display_name": snapshot.display_name,
        "kind": snapshot.kind,
        "kind_label": snapshot.get_kind_display(),
        "handle": snapshot.handle,
        "external_id": snapshot.external_id,
        "language": snapshot.language,
        "notes": snapshot.notes,
        "avatar_url": _avatar_url(snapshot),
        "monogram": snapshot.monogram,
        "item_count": snapshot.item_count,
        "available_count": avail_count,
        "fetched_at": snapshot.fetched_at,
        "last_error_code": snapshot.last_error_code,
        "api_connected": api_connected,
        "detail_url": reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": snapshot.key}
        ),
    }


def supplier_directory_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """List all owner-managed suppliers first, with add-supplier support."""
    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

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

    suppliers = supplier_feed.list_suppliers()
    cards = [_supplier_card_data(row, index=idx) for idx, row in enumerate(suppliers, start=1)]
    primary_configured = supplier_feed.is_api_configured_for(supplier_feed.SNAPSHOT_KEY)
    primary_exists = any(row.key == supplier_feed.SNAPSHOT_KEY for row in suppliers)
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("فهرست تأمین‌کننده‌ها"),
        "suppliers": cards,
        "supplier_count": len(cards),
        "kind_choices": SupplierSnapshot.Kind.choices,
        "form_values": form_values,
        "form_error": form_error,
        "form_open": bool(form_error) or not cards,
        "primary_configured": primary_configured,
        "primary_exists": primary_exists,
        "primary_detail_url": reverse(
            "admin:catalog_product_supplier_detail",
            kwargs={"supplier_key": supplier_feed.SNAPSHOT_KEY},
        ),
    }
    return _private(render(request, "admin/catalog/supplier_directory.html", context))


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
        if parts:
            chips.append(" · ".join(parts))
        else:
            chips.append(str(promo.get("type", "")))
    return chips


def _build_groups(items: list[dict[str, Any]], *, sort: str) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        grouped.setdefault(item["section_key"], []).append(item)
    groups: list[dict[str, Any]] = []
    ordered_keys = sorted(grouped.keys(), key=lambda key: supplier_feed.SECTION_ORDER.get(key, 999))
    for key in ordered_keys:
        sec_items = grouped[key]
        prices = [Decimal(str(it["price_amount"])) for it in sec_items]
        in_stock = sum(1 for it in sec_items if it["stock_status"] in ("in_stock", "manual"))
        min_p = min(prices) if prices else None
        max_p = max(prices) if prices else None
        groups.append(
            {
                "key": key,
                "label": str(supplier_feed.SECTION_LABELS.get(key, key)),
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
    if sort == "supplier":
        return groups
    return groups


def supplier_catalog_view(
    admin_instance: Any, request: HttpRequest, *, supplier_key: str = supplier_feed.SNAPSHOT_KEY
) -> HttpResponse:
    """Render one supplier's cached catalog or handle refresh, rate, and profile edits."""
    _require_owner(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])

    snapshot = supplier_feed.get_snapshot(key=supplier_key)
    if snapshot is None and supplier_key != supplier_feed.SNAPSHOT_KEY:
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
                refreshed = supplier_feed.refresh_snapshot(
                    confirm_drop_token=confirm_drop_token, key=supplier_key
                )
            except supplier_feed.SupplierFeedError as exc:
                messages.error(
                    request,
                    supplier_feed.error_message(exc.code, wait_seconds=exc.wait_seconds),
                )
            else:
                count_text = formatting.to_panel_digits(refreshed.item_count)
                messages.success(
                    request,
                    gettext("فهرست تأمین‌کننده با %(count)s محصول بروزرسانی شد.")
                    % {"count": count_text},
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
                    supplier_feed.save_usdt_rate(parsed_rate, key=supplier_key)
                    if parsed_rate is None:
                        messages.success(request, _("نرخ تتر پاک شد."))
                    else:
                        messages.success(
                            request,
                            gettext("نرخ تتر روی %(rate)s ذخیره شد.")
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

    snapshot = supplier_feed.get_snapshot(key=supplier_key)
    filters = _read_filters(request)
    filtered_items, section_counts = supplier_feed.query_snapshot_items(
        snapshot,
        section=filters["section"],
        q=filters["q"],
        stock=filters["stock"],
        warranty=filters["warranty"],
        product_type=filters["type"],
        sort=filters["sort"],
    )

    for item in filtered_items:
        item["warranty_tone"] = WARRANTY_TONES.get(item["warranty_bucket"], "neutral")
        item["stock_tone"] = STOCK_TONES.get(item["stock_status"], "neutral")
        item["requirement_chips"] = _format_requirements(item.get("purchase_requirements", {}))
        item["promotion_chips"] = _format_promotions(item.get("promotions", []))

    all_raw = snapshot.items if snapshot is not None else []
    stats = {
        "total": len(all_raw),
        "in_stock": sum(1 for row in all_raw if row.get("stock_status") == "in_stock"),
        "manual": sum(1 for row in all_raw if row.get("stock_status") == "manual"),
        "out_of_stock": sum(1 for row in all_raw if row.get("stock_status") == "out_of_stock"),
    }
    product_types = sorted(
        {str(row.get("product_type", "")) for row in all_raw if row.get("product_type")}
    )
    type_options = [
        ("all", _("همه‌ی نوع‌ها")),
        *[(pt, str(supplier_feed.PRODUCT_TYPE_LABELS.get(pt, pt))) for pt in product_types],
    ]

    # Build section pills preserving active non-section filters (including q="all").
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

    now = timezone.now()
    configured = supplier_feed.is_api_configured_for(supplier_key)
    wait_seconds: int | None = None
    wait_reason = ""
    if snapshot is not None:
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

    saved_rate = (
        int(snapshot.usdt_rate_toman)
        if snapshot is not None and snapshot.usdt_rate_toman is not None
        else None
    )
    rate_input_value = (
        rate_input_override
        if rate_input_override is not None
        else (formatting.panel_toman(saved_rate, with_unit=False) if saved_rate is not None else "")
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

    i18n_payload = {
        "currency": gettext("تومان"),
        "unset": gettext("نرخ تتر را وارد کنید"),
        "invalidRate": gettext("نرخ تتر معتبر نیست"),
        "rateHint": gettext(
            "با تایپ عدد، تخمین هزینه‌ی تومانی همه‌ی محصول‌ها در لحظه حساب می‌شود. خالی گذاشتن و ذخیره، نرخ را پاک می‌کند."
        ),
        "showingPattern": gettext("نمایش %(shown)s از %(total)s محصول"),
        "itemUnit": gettext("محصول"),
        "availUnit": gettext("در دسترس"),
        "copied": gettext("کپی شد"),
        "copyLabel": gettext("کپی شناسه"),
        "english": formatting.panel_is_english(),
        "maxRate": supplier_feed.SupplierSnapshot.MAX_USDT_RATE_TOMAN,
    }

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

    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": supplier_label,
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
        "kind_choices": SupplierSnapshot.Kind.choices,
        "profile_values": profile_values,
        "profile_error": profile_error,
        "is_primary_slot": supplier_key == supplier_feed.SNAPSHOT_KEY,
        "snapshot": snapshot,
        "stats": stats,
        "filters": filters,
        "has_active_filters": has_active_filters,
        "is_full_snapshot": not has_narrowing_filter,
        "section_pills": section_pills,
        "groups": _build_groups(filtered_items, sort=filters["sort"]),
        "matched_count": len(filtered_items),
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
        "supplier_i18n": i18n_payload,
    }
    return _private(render(request, "admin/catalog/supplier_catalog.html", context))
