"""Owner-only Unfold panel views for supplier Watch Overview and Plan Review."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import F, Q, Subquery
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import supplier_admin, supplier_feed, supplier_offers_admin, supplier_watch
from apps.catalog.models import (
    Plan,
    PlanSupplierLink,
    PlanWatchState,
    Product,
    SupplierAlert,
    SupplierItem,
    SupplierSettings,
)
from apps.core import formatting


def annotate_watch_settings(qs: Any) -> Any:
    """Attach singleton SupplierSettings fields via Subquery so lazy admin rendering stays O(1)."""
    return qs.annotate(
        _watch_usdt_rate=Subquery(
            SupplierSettings.objects.filter(id=1).values("usdt_rate_toman")[:1]
        ),
        _watch_interval_minutes=Subquery(
            SupplierSettings.objects.filter(id=1).values("watch_interval_minutes")[:1]
        ),
    )


def watch_settings_from_obj(obj: Any) -> SupplierSettings:
    if hasattr(obj, "_watch_interval_minutes"):
        return SupplierSettings(
            id=1,
            usdt_rate_toman=getattr(obj, "_watch_usdt_rate", None),
            watch_interval_minutes=getattr(obj, "_watch_interval_minutes", None) or 15,
        )
    return SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)


def summarize_plan_links_light(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    settings_row: SupplierSettings,
    now: Any | None = None,
) -> dict[str, Any]:
    """Compact O(1) sourcing summary for Product and Plan admin changelist columns."""
    ref = now or timezone.now()
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    if not links:
        return {
            "has_links": False,
            "primary_label": "",
            "backup_count": 0,
            "status_label": str(_("تأمین‌کننده متصل نشده")),
            "status_tone": "neutral",
            "plan_watch_url": plan_watch_url,
        }
    supply = supplier_watch.evaluate_plan_supply(
        plan, links, watch_interval_minutes=settings_row.watch_interval_minutes, now=ref
    )
    primary = supply.link_evals[0]
    if primary.usable:
        status_label, status_tone = str(_("آماده")), "done"
    elif supply.ready_backups:
        status_label, status_tone = str(_("جایگزین آماده")), "attention"
    elif any(ev.reasons == ("unverified",) for ev in supply.link_evals):
        status_label, status_tone = str(_("در انتظار تأیید")), "attention"
    elif any(
        ev.verification_status in {"offer_drifted", "promise_drifted"} for ev in supply.link_evals
    ):
        status_label, status_tone = str(_("نیاز به تأیید دوباره")), "attention"
    else:
        status_label, status_tone = str(_("فعلاً در دسترس نیست")), "problem"
    return {
        "has_links": True,
        "primary_label": primary.supplier.label,
        "backup_count": len(supply.link_evals) - 1,
        "status_label": status_label,
        "status_tone": status_tone,
        "plan_watch_url": plan_watch_url,
    }


def build_plan_sourcing_panel(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    settings_row: SupplierSettings,
    now: Any | None = None,
) -> dict[str, Any]:
    """Detailed sourcing card context for Product and Plan change forms (O(1) on prefetched rows)."""
    ref = now or timezone.now()
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    ordered = list(links)
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    if not ordered:
        return {
            "plan": plan,
            "plan_watch_url": plan_watch_url,
            "has_links": False,
            "supply_label": str(_("تأمین‌کننده متصل نشده")),
            "supply_tone": "neutral",
            "estimated_cost_display": "",
            "margin_toman_display": "",
            "margin_is_loss": False,
            "margin_tone": "neutral",
            "unverified_count": 0,
            "links": [],
        }
    supply = supplier_watch.evaluate_plan_supply(
        plan, ordered, watch_interval_minutes=settings_row.watch_interval_minutes, now=ref
    )
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        supply.margin_driving_eval,
        usdt_rate_toman=usdt_rate,
        at=ref,
        active_codes=[],
    )
    link_entries: list[dict[str, Any]] = []
    for idx, ev in enumerate(supply.link_evals):
        item = ev.item
        est = (
            supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate)
            if item.usd_equivalent_price is not None and usdt_rate is not None
            else None
        )
        if ev.usable:
            status_label, status_tone = str(_("فعال")), "done"
        elif ev.reasons == ("unverified",):
            status_label, status_tone = str(_("در انتظار تأیید")), "attention"
        elif ev.verification_status in {"offer_drifted", "promise_drifted"}:
            status_label, status_tone = str(_("نیاز به تأیید دوباره")), "problem"
        elif not item.is_active:
            status_label, status_tone = str(_("حذف‌شده از تأمین‌کننده")), "problem"
        elif ev.reading.state in {"confirmed_oos", "inferred_oos"}:
            status_label, status_tone = (
                str(supplier_watch.READING_LABELS[ev.reading.state]),
                "problem",
            )
        else:
            status_label, status_tone = str(_("فعلاً در دسترس نیست")), "problem"
        link_entries.append(
            {
                "role_label": (
                    gettext("اصلی")
                    if ev.link.priority == 1
                    else gettext("جایگزین %(num)s") % {"num": formatting.to_panel_digits(idx)}
                ),
                "supplier_label": ev.supplier.label,
                "offer_name": item.name,
                "price_display": supplier_feed.format_currency_amount(
                    str(item.price_amount), item.price_currency
                ),
                "estimate_display": formatting.panel_toman(est) if est is not None else "",
                "status_label": status_label,
                "status_tone": status_tone,
                "anchor_url": f"{plan_watch_url}#link-{ev.link.pk}",
            }
        )
    unverified_count = sum(1 for ev in supply.link_evals if ev.verification_status != "verified")
    return {
        "plan": plan,
        "plan_watch_url": plan_watch_url,
        "has_links": True,
        "supply_label": str(supplier_watch.SUPPLY_STATE_LABELS[supply.supply_state]),
        "supply_tone": supplier_watch.SUPPLY_STATE_TONES[supply.supply_state],
        "estimated_cost_display": (
            formatting.panel_toman(margin.estimated_cost)
            if margin.estimated_cost is not None
            else ""
        ),
        "margin_toman_display": (
            formatting.panel_toman(abs(margin.margin_toman))
            if margin.margin_toman is not None
            else ""
        ),
        "margin_is_loss": margin.margin_toman is not None and margin.margin_toman < 0,
        "margin_tone": supplier_watch.MARGIN_STATE_TONES[margin.margin_state],
        "unverified_count": unverified_count,
        "links": link_entries,
    }


def render_plan_supply_inline_html(plan: Plan | None) -> SafeString:
    """Render the owner-only supplier summary block inside PlanInline and PlanAdmin."""
    if plan is None or plan.pk is None:
        return render_to_string(
            "admin/catalog/product/_plan_supply_inline.html",
            {"unsaved": True},
        )
    settings_row = watch_settings_from_obj(plan)
    links = list(plan.supplier_links.all())
    summary = build_plan_sourcing_panel(plan, links, settings_row=settings_row)
    return render_to_string(
        "admin/catalog/product/_plan_supply_inline.html",
        {"unsaved": False, "summary": summary},
    )


WATCH_FILTER_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی پلن‌های متصل")),
    ("attention", _("نیازمند بررسی")),
    ("below_cost", _("زیان در قیمت فعلی")),
    ("supply", _("مشکل تأمین یا تأیید")),
)
WATCH_FILTER_KEYS = {key for key, _ in WATCH_FILTER_OPTIONS}

ALERT_STATUS_TONES: dict[str, str] = {
    SupplierAlert.Status.SENT: "done",
    SupplierAlert.Status.PENDING: "progress",
    SupplierAlert.Status.SENDING: "progress",
    SupplierAlert.Status.FAILED: "problem",
    SupplierAlert.Status.SKIPPED: "neutral",
}


def _parse_bounded_int(raw: str, *, field_label: str, low: int, high: int) -> int:
    cleaned = str(raw or "").strip().translate(supplier_feed._ALL_DIGITS_TO_LATIN)
    if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
        raise supplier_watch.WatchServiceError(
            "invalid_int",
            gettext("مقدار «%(field)s» باید عددی بین %(low)s تا %(high)s باشد.")
            % {
                "field": field_label,
                "low": formatting.to_panel_digits(low),
                "high": formatting.to_panel_digits(high),
            },
        )
    value = int(cleaned)
    if not (low <= value <= high):
        raise supplier_watch.WatchServiceError(
            "out_of_bounds",
            gettext("مقدار «%(field)s» باید عددی بین %(low)s تا %(high)s باشد.")
            % {
                "field": field_label,
                "low": formatting.to_panel_digits(low),
                "high": formatting.to_panel_digits(high),
            },
        )
    return value


def _live_discount_codes(at: Any) -> list[Any]:
    from apps.orders.models import DiscountCode

    return list(
        DiscountCode.objects.filter(is_active=True)
        .filter(Q(valid_from__isnull=True) | Q(valid_from__lte=at))
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))
        .filter(Q(max_uses__isnull=True) | Q(used_count__lt=F("max_uses")))
        .prefetch_related("products")
        .order_by("code")
    )


def _format_plan_row(
    plan: Plan,
    links: list[PlanSupplierLink],
    *,
    watch_interval_minutes: int,
    usdt_rate: int | None,
    now: Any,
    active_codes: list[Any],
) -> dict[str, Any]:
    supply = supplier_watch.evaluate_plan_supply(
        plan, links, watch_interval_minutes=watch_interval_minutes, now=now
    )
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        supply.margin_driving_eval,
        usdt_rate_toman=usdt_rate,
        at=now,
        active_codes=active_codes,
    )
    needs_attention = (
        supply.supply_state != PlanWatchState.SupplyState.PRIMARY_USABLE
        or margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
        or margin.scheduled_promo_below_cost
        or any(ev.verification_status != "verified" for ev in supply.link_evals)
        or any(code.below_cost for code in margin.single_unit_codes)
        or bool(margin.cart_dependent_warnings)
    )
    primary_ev = supply.primary_eval
    driving_ev = supply.margin_driving_eval
    has_discount_risk = any(code.below_cost for code in margin.single_unit_codes) or bool(
        margin.cart_dependent_warnings
    )
    return {
        "plan": plan,
        "product": plan.product,
        "plan_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
        "supply": supply,
        "supply_label": str(supplier_watch.SUPPLY_STATE_LABELS[supply.supply_state]),
        "supply_tone": supplier_watch.SUPPLY_STATE_TONES[supply.supply_state],
        "margin": margin,
        "margin_label": str(supplier_watch.MARGIN_STATE_LABELS[margin.margin_state]),
        "margin_tone": supplier_watch.MARGIN_STATE_TONES[margin.margin_state],
        "primary_supplier_label": primary_ev.supplier.label if primary_ev else "—",
        "primary_reading_label": (
            str(supplier_watch.READING_LABELS[primary_ev.reading.state]) if primary_ev else "—"
        ),
        "primary_reading_tone": (
            supplier_watch.READING_TONES[primary_ev.reading.state] if primary_ev else "neutral"
        ),
        "primary_wallet_warning": bool(primary_ev and primary_ev.reading.has_wallet_warning),
        "driving_supplier_label": driving_ev.supplier.label if driving_ev else "",
        "driving_quote_display": (
            supplier_feed.format_currency_amount(
                str(driving_ev.item.price_amount), driving_ev.item.price_currency
            )
            if driving_ev
            else ""
        ),
        "estimated_cost_display": (
            formatting.panel_toman(margin.estimated_cost)
            if margin.estimated_cost is not None
            else str(_("نامشخص"))
        ),
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        "cost_price_display": formatting.panel_toman(plan.cost_price),
        "margin_toman_display": (
            formatting.panel_toman(abs(margin.margin_toman))
            if margin.margin_toman is not None
            else str(_("نامشخص"))
        ),
        "margin_is_loss": margin.margin_toman is not None and margin.margin_toman < 0,
        "ready_backup_count": len(supply.ready_backups),
        "backup_total": max(0, len(supply.link_evals) - 1),
        "needs_attention": needs_attention,
        "has_discount_risk": has_discount_risk,
    }


def _decorate_alert(alert: SupplierAlert) -> dict[str, Any]:
    can_retry = alert.status in (SupplierAlert.Status.FAILED, SupplierAlert.Status.SKIPPED)
    return {
        "alert": alert,
        "kind_label": alert.get_kind_display(),
        "status_label": alert.get_status_display(),
        "status_tone": ALERT_STATUS_TONES.get(alert.status, "neutral"),
        "severity_label": alert.get_severity_display(),
        "severity_tone": (
            "problem" if alert.severity == SupplierAlert.Severity.URGENT else "neutral"
        ),
        "created_display": formatting.panel_moment(alert.created_at),
        "sent_display": formatting.panel_moment(alert.sent_at) if alert.sent_at else "",
        "plan_url": (
            reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": alert.plan_id})
            if alert.plan_id
            else ""
        ),
        "ack_url": reverse(
            "admin:catalog_product_supplier_watch_alert_ack", kwargs={"alert_id": alert.pk}
        ),
        "retry_url": reverse(
            "admin:catalog_product_supplier_watch_alert_retry", kwargs={"alert_id": alert.pk}
        ),
        "can_retry": can_retry,
    }


def linked_plan_rows(settings_row: SupplierSettings, now: Any) -> list[dict[str, Any]]:
    """Use live supply and margin rules in both the Watch list and its Home summary."""
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    all_links = list(
        PlanSupplierLink.objects.select_related(
            "plan", "plan__product", "supplier_item", "supplier_item__supplier"
        )
        .prefetch_related("plan__product__specs", "plan__product__sections")
        .order_by("plan__product__name", "plan__sort_order", "plan_id", "priority", "id")
    )
    links_by_plan: dict[int, list[PlanSupplierLink]] = {}
    plans_by_id: dict[int, Plan] = {}
    for lnk in all_links:
        links_by_plan.setdefault(lnk.plan_id, []).append(lnk)
        plans_by_id[lnk.plan_id] = lnk.plan

    active_codes = _live_discount_codes(now) if links_by_plan else []
    return [
        _format_plan_row(
            plans_by_id[pid],
            plan_links,
            watch_interval_minutes=settings_row.watch_interval_minutes,
            usdt_rate=usdt_rate,
            now=now,
            active_codes=active_codes,
        )
        for pid, plan_links in links_by_plan.items()
    ]


def supplier_watch_overview_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    supplier_admin._require_owner(request)
    now = timezone.now()
    settings_row = supplier_watch.get_watch_settings()
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    filter_key = request.GET.get("filter", "all").strip()
    if filter_key not in WATCH_FILTER_KEYS:
        filter_key = "all"
    rows = linked_plan_rows(settings_row, now)

    attention_count = sum(1 for r in rows if r["needs_attention"])
    below_cost_count = sum(
        1
        for r in rows
        if r["margin"].margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
    )
    supply_issue_count = sum(
        1 for r in rows if r["supply"].supply_state != PlanWatchState.SupplyState.PRIMARY_USABLE
    )

    if filter_key == "attention":
        visible_rows = [r for r in rows if r["needs_attention"]]
    elif filter_key == "below_cost":
        visible_rows = [
            r
            for r in rows
            if r["margin"].margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
        ]
    elif filter_key == "supply":
        visible_rows = [
            r for r in rows if r["supply"].supply_state != PlanWatchState.SupplyState.PRIMARY_USABLE
        ]
    else:
        visible_rows = rows

    alerts = SupplierAlert.objects.select_related("plan", "plan__product", "supplier")
    unread = alerts.filter(acknowledged_at__isnull=True)
    unread_alerts = unread.count()
    unread_only = request.GET.get("alerts") == "unread"
    alerts_page = Paginator(unread if unread_only else alerts, 50).get_page(
        request.GET.get("alerts_page")
    )
    recent_alerts = [_decorate_alert(a) for a in alerts_page]

    available_plans = list(
        Plan.objects.select_related("product")
        .filter(product__status__in=[Product.Status.ACTIVE, Product.Status.UNAVAILABLE])
        .order_by("product__name", "sort_order", "id")[:200]
    )
    if not available_plans:
        available_plans = list(
            Plan.objects.select_related("product").order_by("product__name", "sort_order", "id")[
                :50
            ]
        )

    watch_url = reverse("admin:catalog_product_supplier_watch")
    filter_tabs = [
        {
            "key": key,
            "label": label,
            "href": watch_url if key == "all" else f"{watch_url}?{urlencode({'filter': key})}",
            "active": key == filter_key,
        }
        for key, label in WATCH_FILTER_OPTIONS
    ]

    context = {
        **admin_instance.admin_site.each_context(request),
        "title": _("پایش و قیمت‌گذاری پلن‌ها"),
        "opts": Product._meta,
        "nav_tabs": supplier_admin._supplier_nav_tabs("watch"),
        "settings_row": settings_row,
        "telegram_configured": supplier_watch._telegram_configured(),
        "watch_settings_url": reverse("admin:catalog_product_supplier_watch_settings"),
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "rate_input_value": f"{usdt_rate:,}" if usdt_rate is not None else "",
        "return_url": request.get_full_path(),
        "total_linked_plans": len(rows),
        "attention_count": attention_count,
        "below_cost_count": below_cost_count,
        "supply_issue_count": supply_issue_count,
        "unread_alerts": unread_alerts,
        "unread_only": unread_only,
        "alerts_page": alerts_page,
        "filter_tabs": filter_tabs,
        "plan_rows": visible_rows,
        "recent_alerts": recent_alerts,
        "available_plans": available_plans,
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
    }
    return supplier_admin._private(
        render(request, "admin/catalog/supplier_watch_overview.html", context)
    )


def supplier_watch_settings_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    fallback = reverse("admin:catalog_product_supplier_watch")
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback=fallback)
    settings_row = supplier_watch.get_watch_settings()
    action = request.POST.get("watch_action", "save").strip()
    try:
        if action == "pause":
            supplier_watch.save_watch_settings(
                watch_enabled=False,
                watch_interval_minutes=settings_row.watch_interval_minutes,
                hike_threshold_percent=settings_row.price_alert_threshold_percent,
                drop_threshold_percent=settings_row.price_drop_alert_threshold_percent,
            )
            messages.success(
                request,
                gettext(
                    "پایش زمان‌بندی‌شده متوقف شد. بروزرسانی‌های زمان‌بندی‌شده‌ی در صف لغو می‌شوند و هشدارهای ثبت‌شده همچنان ارسال می‌شوند."
                ),
            )
        elif action == "resume":
            supplier_watch.save_watch_settings(
                watch_enabled=True,
                watch_interval_minutes=settings_row.watch_interval_minutes,
                hike_threshold_percent=settings_row.price_alert_threshold_percent,
                drop_threshold_percent=settings_row.price_drop_alert_threshold_percent,
            )
            messages.success(request, gettext("پایش زمان‌بندی‌شده فعال شد."))
        else:
            watch_enabled = request.POST.get("watch_enabled") == "on"
            interval = _parse_bounded_int(
                request.POST.get("watch_interval_minutes", ""),
                field_label=gettext("بازه‌ی پایش"),
                low=supplier_watch.MIN_WATCH_INTERVAL_MINUTES,
                high=supplier_watch.MAX_WATCH_INTERVAL_MINUTES,
            )
            hike_pct = _parse_bounded_int(
                request.POST.get("price_alert_threshold_percent", ""),
                field_label=gettext("آستانه‌ی افزایش قیمت"),
                low=supplier_watch.MIN_ALERT_THRESHOLD_PERCENT,
                high=supplier_watch.MAX_ALERT_THRESHOLD_PERCENT,
            )
            drop_pct = _parse_bounded_int(
                request.POST.get("price_drop_alert_threshold_percent", ""),
                field_label=gettext("آستانه‌ی کاهش قیمت"),
                low=supplier_watch.MIN_ALERT_THRESHOLD_PERCENT,
                high=supplier_watch.MAX_ALERT_THRESHOLD_PERCENT,
            )
            supplier_watch.save_watch_settings(
                watch_enabled=watch_enabled,
                watch_interval_minutes=interval,
                hike_threshold_percent=hike_pct,
                drop_threshold_percent=drop_pct,
            )
            messages.success(request, gettext("تنظیمات پایش ذخیره شد."))
    except supplier_watch.WatchServiceError as exc:
        messages.error(request, exc.message)
    return supplier_admin._private(redirect(next_url))


def _build_plan_review_context(
    admin_instance: Any,
    request: HttpRequest,
    plan: Plan,
    *,
    selected_link_id: int | None = None,
    just_linked_id: int | None = None,
    approval_error: str = "",
    submitted_form: dict[str, str] | None = None,
) -> dict[str, Any]:
    now = timezone.now()
    settings_row = supplier_watch.get_watch_settings()
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    links = list(
        PlanSupplierLink.objects.select_related(
            "supplier_item", "supplier_item__supplier", "verified_by"
        )
        .filter(plan_id=plan.pk)
        .order_by("priority", "id")
    )
    supply = supplier_watch.evaluate_plan_supply(
        plan, links, watch_interval_minutes=settings_row.watch_interval_minutes, now=now
    )
    active_codes = _live_discount_codes(now)
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        supply.margin_driving_eval,
        usdt_rate_toman=usdt_rate,
        at=now,
        active_codes=active_codes,
    )

    # Choose eligible reference link for price approval.
    eligible_links: list[supplier_watch.LinkUsability] = []
    if supply.primary_eval is not None and supply.primary_eval.usable:
        eligible_links = [supply.primary_eval]
    elif supply.ready_backups:
        eligible_links = list(supply.ready_backups)

    chosen_eval: supplier_watch.LinkUsability | None = None
    if eligible_links:
        if selected_link_id is not None:
            chosen_eval = next(
                (ev for ev in eligible_links if ev.link.pk == selected_link_id), eligible_links[0]
            )
        else:
            chosen_eval = eligible_links[0]

    approval_token: str | None = None
    approval_estimate: int | None = None
    approval_quote_display = ""
    if (
        chosen_eval is not None
        and usdt_rate is not None
        and chosen_eval.item.usd_equivalent_price is not None
    ):
        approval_estimate = supplier_feed.estimate_toman(
            str(chosen_eval.item.usd_equivalent_price), usdt_rate
        )
        approval_quote_display = supplier_feed.format_currency_amount(
            str(chosen_eval.item.price_amount), chosen_eval.item.price_currency
        )
        approval_token = supplier_watch.build_approval_token(
            plan, chosen_eval.link, usdt_rate_toman=usdt_rate, at=now
        )

    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    link_cards: list[dict[str, Any]] = []
    for idx, ev in enumerate(supply.link_evals):
        item = ev.item
        sup = ev.supplier
        est = (
            supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate)
            if item.usd_equivalent_price is not None and usdt_rate is not None
            else None
        )
        ver_labels = {
            "verified": (
                (_("فعال برای این پلن"), "done") if ev.usable else (_("تأییدشده"), "done")
            ),
            "unverified": (_("در انتظار تأیید شما"), "attention"),
            "offer_drifted": (_("مشخصات تأمین‌کننده تغییر کرده"), "problem"),
            "promise_drifted": (_("شرایط پلن تغییر کرده"), "problem"),
        }
        ver_label, ver_tone = ver_labels[ev.verification_status]
        state_pill_label = ""
        state_pill_tone = ""
        if ev.reasons == ("unverified",):
            ver_label, ver_tone = _("آماده‌ی تأیید"), "attention"
        elif not ev.usable and ev.verification_status == "verified":
            state_pill_label, state_pill_tone = str(_("فعلاً در دسترس نیست")), "problem"
        link_cards.append(
            {
                "eval": ev,
                "link": ev.link,
                "item": item,
                "supplier": sup,
                "is_primary": ev.link.priority == 1,
                "is_just_linked": just_linked_id is not None and ev.link.pk == just_linked_id,
                "can_move_up": idx > 0,
                "can_move_down": idx < len(supply.link_evals) - 1,
                "role_label": (
                    gettext("تأمین‌کننده‌ی اصلی")
                    if ev.link.priority == 1
                    else gettext("جایگزین %(num)s") % {"num": formatting.to_panel_digits(idx)}
                ),
                "reading_label": str(supplier_watch.READING_LABELS[ev.reading.state]),
                "reading_tone": supplier_watch.READING_TONES[ev.reading.state],
                "error_message": (
                    supplier_feed.error_message(ev.reading.error_code)
                    if ev.reading.error_code
                    else ""
                ),
                "wallet_error_message": (
                    supplier_feed.error_message(ev.reading.wallet_error_code)
                    if ev.reading.wallet_error_code
                    else ""
                ),
                "fetched_display": (
                    formatting.panel_moment(ev.reading.fetched_at)
                    if ev.reading.fetched_at
                    else str(_("دریافت‌نشده"))
                ),
                "ver_label": str(ver_label),
                "ver_tone": ver_tone,
                "state_pill_label": state_pill_label,
                "state_pill_tone": state_pill_tone,
                "reason_messages": [
                    str(supplier_watch.USABILITY_REASON_LABELS.get(code, code))
                    for code in ev.reasons
                ],
                "price_display": supplier_feed.format_currency_amount(
                    str(item.price_amount), item.price_currency
                ),
                "estimate_display": (
                    formatting.panel_toman(est) if est is not None else str(_("بدون تخمین تومانی"))
                ),
                "verify_url": reverse(
                    "admin:catalog_product_supplier_watch_link_verify",
                    kwargs={"link_id": ev.link.pk},
                ),
                "primary_url": reverse(
                    "admin:catalog_product_supplier_watch_link_primary",
                    kwargs={"link_id": ev.link.pk},
                ),
                "move_url": reverse(
                    "admin:catalog_product_supplier_watch_link_move",
                    kwargs={"link_id": ev.link.pk},
                ),
                "remove_url": reverse(
                    "admin:catalog_product_supplier_watch_link_remove",
                    kwargs={"link_id": ev.link.pk},
                ),
                "retry_supplier_url": reverse(
                    "admin:catalog_product_supplier_refresh_one",
                    kwargs={"supplier_key": sup.key},
                ),
                "is_configured": supplier_feed.is_api_configured_for(sup.key),
                "select_url": f"{plan_url}?{urlencode({'ref_link': ev.link.pk})}",
                "is_selected_ref": chosen_eval is not None and chosen_eval.link.pk == ev.link.pk,
                "is_eligible_ref": any(elig.link.pk == ev.link.pk for elig in eligible_links),
            }
        )

    offer_q = supplier_feed.clamp_search_query(request.GET.get("offer_q", ""))
    linked_item_ids = {lnk.supplier_item_id for lnk in links}
    candidate_offers: list[dict[str, Any]] = []
    if offer_q:
        folded = supplier_feed.fold_for_match(offer_q)
        qs = (
            SupplierItem.objects.select_related("supplier")
            .filter(is_active=True)
            .exclude(pk__in=linked_item_ids)
        )
        for token in folded.split()[:6]:
            qs = qs.filter(
                Q(search_text__contains=token)
                | Q(supplier__display_name__icontains=token)
                | Q(supplier__key__icontains=token)
            )
        for it in qs.order_by("usd_equivalent_price", "supplier__sort_order", "id")[:25]:
            candidate_offers.append(
                {
                    "item": it,
                    "supplier_label": it.supplier.label,
                    "price_display": supplier_feed.format_currency_amount(
                        str(it.price_amount), it.price_currency
                    ),
                    "stock_label": str(
                        supplier_feed.STOCK_LABELS.get(it.stock_status, it.stock_status)
                    ),
                    "warranty_label": str(
                        supplier_feed.WARRANTY_LABELS.get(it.warranty_bucket, it.warranty_bucket)
                    ),
                }
            )

    default_cost = (
        submitted_form["new_cost_price"]
        if submitted_form and "new_cost_price" in submitted_form
        else (
            str(approval_estimate) if approval_estimate is not None else str(int(plan.cost_price))
        )
    )
    default_sale = (
        submitted_form["new_sale_price"]
        if submitted_form and "new_sale_price" in submitted_form
        else str(int(plan.sale_price))
    )
    default_promo_action = submitted_form.get("promo_action", "keep") if submitted_form else "keep"
    default_promo_price = (
        submitted_form.get("new_promo_price", "")
        if submitted_form
        else (str(int(plan.promo_price)) if plan.promo_price is not None else "")
    )
    default_confirm_loss = bool(submitted_form and submitted_form.get("confirm_loss") == "on")

    return {
        **admin_instance.admin_site.each_context(request),
        "title": gettext("بررسی تأمین و قیمت: %(plan)s") % {"plan": str(plan)},
        "opts": Product._meta,
        "nav_tabs": supplier_admin._supplier_nav_tabs("watch"),
        "watch_overview_url": reverse("admin:catalog_product_supplier_watch"),
        "product_admin_url": reverse("admin:catalog_product_change", args=[plan.product_id]),
        "plan_admin_url": reverse("admin:catalog_plan_change", args=[plan.pk]),
        "has_unverified_links": any(
            ev.verification_status != "verified" for ev in supply.link_evals
        ),
        "plan": plan,
        "product": plan.product,
        "settings_row": settings_row,
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "rate_input_value": f"{usdt_rate:,}" if usdt_rate is not None else "",
        "return_url": plan_url,
        "supply": supply,
        "supply_label": str(supplier_watch.SUPPLY_STATE_LABELS[supply.supply_state]),
        "supply_tone": supplier_watch.SUPPLY_STATE_TONES[supply.supply_state],
        "margin": margin,
        "margin_label": str(supplier_watch.MARGIN_STATE_LABELS[margin.margin_state]),
        "margin_tone": supplier_watch.MARGIN_STATE_TONES[margin.margin_state],
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        "cost_price_display": formatting.panel_toman(plan.cost_price),
        "promo_price_display": (
            formatting.panel_toman(plan.promo_price) if plan.promo_price is not None else ""
        ),
        "estimated_cost_display": (
            formatting.panel_toman(margin.estimated_cost)
            if margin.estimated_cost is not None
            else str(_("نامشخص"))
        ),
        "margin_toman_display": (
            formatting.panel_toman(abs(margin.margin_toman))
            if margin.margin_toman is not None
            else str(_("نامشخص"))
        ),
        "margin_is_loss": margin.margin_toman is not None and margin.margin_toman < 0,
        "price_confirmed_display": (
            formatting.panel_moment(plan.price_confirmed_at)
            if plan.price_confirmed_at
            else str(_("ثبت‌نشده"))
        ),
        "link_cards": link_cards,
        "eligible_links": eligible_links,
        "chosen_eval": chosen_eval,
        "approval_token": approval_token,
        "approval_estimate": approval_estimate,
        "approval_estimate_display": (
            formatting.panel_toman(approval_estimate) if approval_estimate is not None else ""
        ),
        "approval_quote_display": approval_quote_display,
        "approve_url": reverse(
            "admin:catalog_product_supplier_watch_plan_approve", kwargs={"plan_id": plan.pk}
        ),
        "approval_error": approval_error,
        "form_cost_price": default_cost,
        "form_sale_price": default_sale,
        "form_promo_action": default_promo_action,
        "form_promo_price": default_promo_price,
        "form_confirm_loss": default_confirm_loss,
        "link_create_url": reverse("admin:catalog_product_supplier_watch_link_create"),
        "offer_q": offer_q,
        "candidate_offers": candidate_offers,
        "plan_url": plan_url,
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
    }


def supplier_watch_plan_view(
    admin_instance: Any, request: HttpRequest, *, plan_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    plan = (
        Plan.objects.select_related("product")
        .prefetch_related("product__specs", "product__sections")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None:
        raise Http404
    raw_ref = request.GET.get("ref_link", "").strip()
    selected_link_id = int(raw_ref) if raw_ref.isascii() and raw_ref.isdigit() else None
    raw_linked = request.GET.get("linked", "").strip()
    just_linked_id = int(raw_linked) if raw_linked.isascii() and raw_linked.isdigit() else None
    context = _build_plan_review_context(
        admin_instance,
        request,
        plan,
        selected_link_id=selected_link_id,
        just_linked_id=just_linked_id,
    )
    return supplier_admin._private(
        render(request, "admin/catalog/supplier_watch_plan.html", context)
    )


def supplier_watch_plan_approve_view(
    admin_instance: Any, request: HttpRequest, *, plan_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan = (
        Plan.objects.select_related("product")
        .prefetch_related("product__specs", "product__sections")
        .filter(pk=plan_id)
        .first()
    )
    if plan is None:
        raise Http404

    token = request.POST.get("approval_token", "").strip()
    promo_action = request.POST.get("promo_action", "keep").strip()
    confirm_loss = request.POST.get("confirm_loss") == "on"
    raw_cost = request.POST.get("new_cost_price", "")
    raw_sale = request.POST.get("new_sale_price", "")
    raw_promo = request.POST.get("new_promo_price", "")
    raw_ref = request.POST.get("ref_link_id", "").strip()
    selected_link_id = int(raw_ref) if raw_ref.isascii() and raw_ref.isdigit() else None
    submitted = {
        "new_cost_price": raw_cost,
        "new_sale_price": raw_sale,
        "promo_action": promo_action,
        "new_promo_price": raw_promo,
        "confirm_loss": "on" if confirm_loss else "",
    }
    try:
        new_cost = supplier_watch.parse_toman_amount(raw_cost)
        new_sale = supplier_watch.parse_toman_amount(raw_sale)
        if new_cost is None or new_sale is None:
            raise supplier_watch.ApprovalValidationError(
                "invalid_price",
                gettext("مبلغ قیمت را به صورت عدد صحیح مثبت وارد کنید."),
            )
        new_promo = (
            supplier_watch.parse_toman_amount(raw_promo) if promo_action == "update" else None
        )
        result = supplier_watch.apply_supplier_price_approval(
            token=token,
            user=request.user,
            new_cost_price=new_cost,
            new_sale_price=new_sale,
            promo_action=promo_action,
            new_promo_price=new_promo,
            confirm_loss=confirm_loss,
        )
    except (supplier_watch.StaleApprovalError, supplier_watch.ApprovalValidationError) as exc:
        plan.refresh_from_db()
        context = _build_plan_review_context(
            admin_instance,
            request,
            plan,
            selected_link_id=selected_link_id,
            approval_error=exc.message,
            submitted_form=submitted,
        )
        return supplier_admin._private(
            render(request, "admin/catalog/supplier_watch_plan.html", context)
        )

    messages.success(
        request,
        gettext("قیمت جدید پلن «%(plan)s» ثبت و در تاریخچه ذخیره شد.") % {"plan": str(result.plan)},
    )
    from apps.catalog.admin import warn_if_below_cost

    warn_if_below_cost(request, result.plan)
    return supplier_admin._private(
        redirect(reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}))
    )


def _link_target(link_id: int) -> tuple[int | None, int | None]:
    """The plan and the offer of a link, read before the action can remove it."""
    found = (
        PlanSupplierLink.objects.filter(pk=link_id).values_list("plan_id", "supplier_item_id")
    ).first()
    return found if found is not None else (None, None)


def _after_link_action(
    admin_instance: Any,
    request: HttpRequest,
    *,
    plan_id: int | None,
    item_id: int | None,
    notice: str = "",
    error: str = "",
    linked: int | None = None,
) -> HttpResponse:
    """Answer where the operator is: the offer they are linking, else the plan's page.

    A form on an offer sends ``offer_page``. The script gets that offer's panel back in the
    same row; without it the offer's own page opens, which leads back to the filtered list.
    """
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback="")
    if request.POST.get("offer_page") == "1" and item_id is not None:
        item = supplier_offers_admin.offer_queryset().filter(pk=item_id).first()
        plan_mode = supplier_offers_admin.digits_id(request.POST.get("plan_mode"))
        plan = (
            Plan.objects.select_related("product").filter(pk=plan_mode).first()
            if plan_mode is not None
            else None
        )
        if item is not None and supplier_offers_admin.wants_fragment(request):
            return supplier_offers_admin.render_offer(
                request,
                item,
                admin_instance=admin_instance,
                list_url=next_url,
                plan=plan,
                just_linked=linked,
                notice=notice,
                error=error,
            )
        if item is not None:
            next_url = supplier_offers_admin.offer_url(item.pk, list_url=next_url, plan=plan)
    if error:
        messages.error(request, error)
    else:
        messages.success(request, notice)
    if not next_url and plan_id is not None:
        next_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_id})
        if linked is not None:
            next_url = f"{next_url}?{urlencode({'linked': linked})}#link-{linked}"
    return supplier_admin._private(
        redirect(next_url or reverse("admin:catalog_product_supplier_watch"))
    )


def supplier_watch_link_create_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id = supplier_offers_admin.digits_id(request.POST.get("plan_id"))
    item_id = supplier_offers_admin.digits_id(request.POST.get("supplier_item_id"))
    if plan_id is None or item_id is None:
        return _after_link_action(
            admin_instance,
            request,
            plan_id=None,
            item_id=item_id,
            error=gettext("پلن یا پیشنهاد انتخاب‌شده معتبر نیست."),
        )
    try:
        link = supplier_watch.add_plan_link(plan_id, item_id)
    except supplier_watch.WatchServiceError as exc:
        return _after_link_action(
            admin_instance, request, plan_id=plan_id, item_id=item_id, error=exc.message
        )
    plan = Plan.objects.select_related("product").get(pk=plan_id)
    pattern = (
        gettext("«%(supplier)s» تأمین‌کننده‌ی اصلی «%(plan)s» شد.")
        if link.priority == 1
        else gettext("«%(supplier)s» تأمین‌کننده‌ی جایگزین «%(plan)s» شد.")
    )
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=pattern
        % {
            "supplier": f"\u2068{link.supplier_item.supplier.label}\u2069",
            "plan": supplier_offers_admin.plan_name(plan),
        },
        linked=link.pk,
    )


def supplier_watch_link_verify_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    try:
        supplier_watch.verify_plan_link(
            link_id,
            user=request.user,
            note=request.POST.get("verification_note", ""),
            allow_manual_as_ready=request.POST.get("allow_manual_as_ready") == "on",
            expected_offer_fingerprint=request.POST.get("expected_offer_fingerprint", "").strip(),
            expected_promise_fingerprint=request.POST.get(
                "expected_promise_fingerprint", ""
            ).strip(),
        )
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("هم‌خوانی مشخصات این پیشنهاد با پلن تأیید شد.")
    return _after_link_action(
        admin_instance, request, plan_id=plan_id, item_id=item_id, notice=notice, error=error
    )


def supplier_watch_link_primary_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    try:
        supplier_watch.set_primary_link(link_id)
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("تأمین‌کننده‌ی اصلی این پلن تغییر کرد.")
    return _after_link_action(
        admin_instance, request, plan_id=plan_id, item_id=item_id, notice=notice, error=error
    )


def supplier_watch_link_move_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    try:
        supplier_watch.move_plan_link(link_id, request.POST.get("direction", "").strip())
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("ترتیب اولویت تأمین‌کننده‌ها به‌روز شد.")
    return _after_link_action(
        admin_instance, request, plan_id=plan_id, item_id=item_id, notice=notice, error=error
    )


def supplier_watch_link_remove_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    try:
        supplier_watch.remove_plan_link(link_id)
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("اتصال تأمین‌کننده حذف شد.")
    return _after_link_action(
        admin_instance, request, plan_id=plan_id, item_id=item_id, notice=notice, error=error
    )


def supplier_watch_alert_ack_view(
    admin_instance: Any, request: HttpRequest, *, alert_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    fallback = reverse("admin:catalog_product_supplier_watch")
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback=fallback)
    supplier_watch.acknowledge_alert(alert_id)
    messages.success(request, gettext("بررسی هشدار ثبت شد."))
    return supplier_admin._private(redirect(next_url))


def supplier_watch_alert_retry_view(
    admin_instance: Any, request: HttpRequest, *, alert_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    fallback = reverse("admin:catalog_product_supplier_watch")
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback=fallback)
    try:
        supplier_watch.manual_retry_alert(alert_id)
    except supplier_watch.WatchServiceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, gettext("هشدار دوباره در صف ارسال تلگرام قرار گرفت."))
    return supplier_admin._private(redirect(next_url))
