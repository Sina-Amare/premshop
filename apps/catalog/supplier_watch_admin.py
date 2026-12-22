"""Owner-only Unfold panel views for supplier Watch Overview and Plan Review."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import Case, F, IntegerField, Q, Subquery, Value, When
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import (
    plan_matching,
    supplier_admin,
    supplier_feed,
    supplier_offers_admin,
    supplier_watch,
)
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
from apps.core.admin_return import place_name
from apps.core.panel_links import RETURN_PARAM, read_return_to, with_return_to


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


def render_plan_supply_inline_html(plan: Plan | None, *, back: str = "") -> SafeString:
    """The owner's summary of a plan's suppliers, on the product form and the plan form.

    `back` is the address of that form: every link leads to a page that returns there."""
    if plan is None or plan.pk is None:
        return render_to_string(
            "admin/catalog/product/_plan_supply_inline.html",
            {"unsaved": True},
        )
    settings_row = watch_settings_from_obj(plan)
    links = list(plan.supplier_links.all())
    summary = build_plan_sourcing_panel(plan, links, settings_row=settings_row)
    offers = reverse("admin:catalog_product_supplier_offers")
    summary["plan_watch_url"] = with_return_to(summary["plan_watch_url"], back)
    summary["choose_url"] = with_return_to(f"{offers}?plan={plan.pk}", back)
    for link in summary["links"]:
        link["anchor_url"] = with_return_to(link["anchor_url"], back)
    return render_to_string(
        "admin/catalog/product/_plan_supply_inline.html",
        {"unsaved": False, "summary": summary},
    )


# The page's lists, each with its own address.
WATCH_TABS: tuple[tuple[str, Any], ...] = (
    ("all", _("وصل‌شده")),
    ("attention", _("نیازمند بررسی")),
    ("missing", _("بدون تأمین‌کننده")),
)
# Narrower views of «نیازمند بررسی». Home links to one of them by its address.
WATCH_PROBLEM_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("attention", _("همه‌ی مشکل‌ها")),
    ("below_cost", _("زیان در قیمت فعلی")),
    ("supply", _("مشکل تأمین یا تأیید")),
)
WATCH_FILTER_KEYS = {key for key, _label in (*WATCH_TABS, *WATCH_PROBLEM_OPTIONS)}
WATCH_PROBLEM_KEYS = {key for key, _label in WATCH_PROBLEM_OPTIONS}
LINKED_PLANS_PER_PAGE = 40
# Counted in products: a product with two plans stays whole on one page.
UNSUPPLIED_PRODUCTS_PER_PAGE = 20
ALERTS_PER_PAGE = 20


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


def _margin_percent_display(margin: supplier_watch.PlanMarginSummary) -> str:
    """Profit or loss as a share of what the customer pays now, or nothing to show."""
    if margin.margin_toman is None or margin.pre_code_price <= 0:
        return ""
    share = round(abs(margin.margin_toman) * 100 / int(margin.pre_code_price))
    return f"{formatting.to_panel_digits(share)}{'%' if formatting.panel_is_english() else '٪'}"


def _plan_issues(
    supply: supplier_watch.PlanSupplySummary, margin: supplier_watch.PlanMarginSummary
) -> list[dict[str, str]]:
    """Why a linked plan needs the operator, the costliest reason first."""
    issues: list[dict[str, str]] = []
    if margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE:
        issues.append({"text": gettext("قیمت فعلی کمتر از هزینه‌ی تأمین است."), "tone": "problem"})
    if supply.supply_state != PlanWatchState.SupplyState.PRIMARY_USABLE:
        issues.append(
            {
                "text": supply.blocking_summary,
                "tone": supplier_watch.SUPPLY_STATE_TONES[supply.supply_state],
            }
        )
    elif any(ev.verification_status != "verified" for ev in supply.link_evals):
        issues.append(
            {"text": gettext("یک تأمین‌کننده‌ی جایگزین تأیید نشده است."), "tone": "attention"}
        )
    if margin.scheduled_promo_below_cost:
        issues.append(
            {
                "text": gettext("تخفیف زمان‌بندی‌شده کمتر از هزینه‌ی تأمین است."),
                "tone": "attention",
            }
        )
    if any(code.below_cost for code in margin.single_unit_codes) or margin.cart_dependent_warnings:
        issues.append(
            {"text": gettext("یک کد تخفیف فعال می‌تواند فروش را زیان‌ده کند."), "tone": "attention"}
        )
    return issues


def _quote_display(item: SupplierItem) -> str:
    """The supplier's own price, without the zeros its four stored decimals add."""
    return supplier_feed.format_currency_amount(
        supplier_feed._trim_decimal_str(item.price_amount), item.price_currency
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
        "driving_quote_display": (_quote_display(driving_ev.item) if driving_ev else ""),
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
        "margin_percent_display": _margin_percent_display(margin),
        "margin_is_loss": margin.margin_toman is not None and margin.margin_toman < 0,
        "issues": _plan_issues(supply, margin),
        "ready_backup_count": len(supply.ready_backups),
        "backup_total": max(0, len(supply.link_evals) - 1),
        "needs_attention": needs_attention,
        "has_discount_risk": has_discount_risk,
    }


def _alert_title(alert: SupplierAlert, plan: Plan | None) -> str:
    """The alert's title for this page.

    A plan's name is often Latin and followed by a Persian digit, and the two then change
    places on screen: each name gets its own direction. The dash between them belongs to
    the Telegram message, the panel joins the same names with a comma.
    """
    title = alert.title
    if plan is None:
        return title
    product, name = plan.product.name, plan.title
    comma = ", " if formatting.panel_is_english() else "، "
    return title.replace(f"{product} — {name}", f"\u2068{product}\u2069{comma}\u2068{name}\u2069")


def _decorate_alert(alert: SupplierAlert, *, list_url: str = "") -> dict[str, Any]:
    can_retry = alert.status in (SupplierAlert.Status.FAILED, SupplierAlert.Status.SKIPPED)
    return {
        "alert": alert,
        "title": _alert_title(alert, alert.plan),
        "status_label": alert.get_status_display(),
        "severity_label": alert.get_severity_display(),
        "is_urgent": alert.severity == SupplierAlert.Severity.URGENT,
        "plan_url": (
            with_return_to(
                reverse(
                    "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": alert.plan_id}
                ),
                list_url,
            )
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


def _list_url(params: Sequence[tuple[str, str]]) -> str:
    base = reverse("admin:catalog_product_supplier_watch")
    return f"{base}?{urlencode(params)}" if params else base


def _search_linked_rows(rows: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """Linked plans by product, plan or supplier name, spelled as the shop's own search allows."""
    if not query:
        return rows
    product_ids = set(Product.objects.search(query).values_list("pk", flat=True))
    words = supplier_feed.fold_for_match(query).split()

    def is_found(row: dict[str, Any]) -> bool:
        if row["product"].pk in product_ids:
            return True
        names = [row["product"].name, row["plan"].title]
        names += [ev.supplier.label for ev in row["supply"].link_evals]
        text = supplier_feed.fold_for_match(" ".join(names))
        return all(word in text for word in words)

    return [row for row in rows if is_found(row)]


def _unsupplied_products(*, query: str, status: str) -> tuple[Any, Any]:
    """Products with a plan nobody supplies, and those plans. Drafts count: a plan is given a
    supplier before its product is published."""
    plans = plan_matching.plans_without_supplier()
    if status != "all":
        plans = plans.filter(product__status=status)
    if query:
        found = Product.objects.search(query).order_by().values("pk")
        plans = plans.filter(Q(product_id__in=found) | Q(title__icontains=query))
    # What customers can already buy comes before what is still being written.
    products = (
        Product.objects.filter(pk__in=plans.values("product_id"))
        .only("id", "name", "status")
        .annotate(
            _on_sale_first=Case(
                When(status=Product.Status.ACTIVE, then=Value(0)),
                When(status=Product.Status.UNAVAILABLE, then=Value(1)),
                default=Value(2),
                output_field=IntegerField(),
            )
        )
        .order_by("_on_sale_first", "name", "id")
    )
    return products, plans


def _unsupplied_groups(products: Any, plans: Any, *, list_url: str) -> list[dict[str, Any]]:
    """One product with the plans that need an offer, in two queries for the whole page."""
    offers_url = reverse("admin:catalog_product_supplier_offers")
    shown = list(products)
    by_product: dict[int, list[dict[str, Any]]] = {}
    rows = plans.filter(product_id__in=[product.pk for product in shown]).order_by(
        "sort_order", "id"
    )
    for plan in rows.only("id", "title", "sale_price", "is_available", "product_id"):
        by_product.setdefault(plan.product_id, []).append(
            {
                "plan": plan,
                "sale_price_display": formatting.panel_toman(plan.sale_price),
                "offers_url": f"{offers_url}?{urlencode({'plan': plan.pk})}",
            }
        )
    return [
        {
            "product": product,
            "is_published": product.status == Product.Status.ACTIVE,
            "product_url": with_return_to(
                reverse("admin:catalog_product_change", args=[product.pk]), list_url
            ),
            "plans": by_product.get(product.pk, []),
        }
        for product in shown
    ]


def supplier_watch_overview_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Each plan's supplier, cost and profit, and the plans nobody supplies yet."""
    supplier_admin._require_owner(request)
    now = timezone.now()
    settings_row = supplier_watch.get_watch_settings()
    usdt_rate = (
        int(settings_row.usdt_rate_toman) if settings_row.usdt_rate_toman is not None else None
    )
    rows = linked_plan_rows(settings_row, now)
    attention_rows = [row for row in rows if row["needs_attention"]]
    below_cost_rows = [
        row
        for row in rows
        if row["margin"].margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
    ]
    missing_count = plan_matching.plans_without_supplier().count()

    filter_key = request.GET.get("filter", "").strip()
    if filter_key not in WATCH_FILTER_KEYS:
        # With nothing linked yet, the useful list is the one that starts the work.
        filter_key = "all" if rows or not missing_count else "missing"
    tab_key = "attention" if filter_key in WATCH_PROBLEM_KEYS else filter_key
    query = supplier_feed.clamp_search_query(request.GET.get("q", ""))
    status = request.GET.get("status", "all").strip()
    if status not in Product.Status.values or tab_key != "missing":
        status = "all"

    params: list[tuple[str, str]] = [("filter", filter_key)]
    if query:
        params.append(("q", query))
    if status != "all":
        params.append(("status", status))
    page_number = request.GET.get("page", "")

    unsupplied_groups: list[dict[str, Any]] = []
    plan_rows: list[dict[str, Any]] = []
    if tab_key == "missing":
        products, plans = _unsupplied_products(query=query, status=status)
        page_obj = Paginator(products, UNSUPPLIED_PRODUCTS_PER_PAGE).get_page(page_number)
        # A search or a status narrows the plans; without them the tab's own count is the answer.
        matched_count = plans.count() if query or status != "all" else missing_count
    else:
        chosen = {
            "attention": attention_rows,
            "below_cost": below_cost_rows,
            "supply": [
                row
                for row in rows
                if row["supply"].supply_state != PlanWatchState.SupplyState.PRIMARY_USABLE
            ],
        }.get(filter_key, sorted(rows, key=lambda row: not row["needs_attention"]))
        chosen = _search_linked_rows(chosen, query)
        matched_count = len(chosen)
        page_obj = Paginator(chosen, LINKED_PLANS_PER_PAGE).get_page(page_number)
    here = [*params, ("page", str(page_obj.number))] if page_obj.number > 1 else params
    list_url = _list_url(here)
    if tab_key == "missing":
        unsupplied_groups = _unsupplied_groups(page_obj.object_list, plans, list_url=list_url)
    else:
        plan_rows = [
            {**row, "review_url": with_return_to(row["plan_url"], list_url)}
            for row in page_obj.object_list
        ]

    alerts = SupplierAlert.objects.select_related("plan", "plan__product", "supplier")
    unread = alerts.filter(acknowledged_at__isnull=True)
    unread_alerts = unread.count()
    alerts_choice = request.GET.get("alerts", "")
    # Without a choice in the address, what is still unread is what matters.
    unread_only = alerts_choice == "unread" or (alerts_choice != "all" and unread_alerts > 0)
    alerts_page = Paginator(unread if unread_only else alerts, ALERTS_PER_PAGE).get_page(
        request.GET.get("alerts_page")
    )
    alerts_list_url = _list_url(
        [*here, *([("alerts", alerts_choice)] if alerts_choice in {"all", "unread"} else [])]
    )

    counts = {"all": len(rows), "attention": len(attention_rows), "missing": missing_count}
    kept = [("q", query)] if query else []
    context = {
        **admin_instance.admin_site.each_context(request),
        "title": _("تأمین و سود پلن‌ها"),
        "opts": Product._meta,
        "settings_row": settings_row,
        "telegram_configured": supplier_watch._telegram_configured(),
        "watch_settings_url": reverse("admin:catalog_product_supplier_watch_settings"),
        **supplier_offers_admin.rate_context(usdt_rate, next_url=list_url),
        "total_linked_plans": len(rows),
        "attention_count": len(attention_rows),
        "below_cost_count": len(below_cost_rows),
        "missing_count": missing_count,
        "matched_count": matched_count,
        "narrowed": bool(query) or status != "all" or filter_key in {"below_cost", "supply"},
        "clear_url": _list_url([("filter", tab_key)]),
        "base_url": reverse("admin:catalog_product_supplier_watch"),
        "list_url": list_url,
        "missing_url": _list_url([("filter", "missing")]),
        "offers_url": reverse("admin:catalog_product_supplier_offers"),
        "tab_key": tab_key,
        "filter_key": filter_key,
        "tabs": [
            {
                "key": key,
                "label": label,
                "count": counts[key],
                "href": _list_url([("filter", key), *kept]),
                "active": key == tab_key,
            }
            for key, label in WATCH_TABS
        ],
        "problem_options": WATCH_PROBLEM_OPTIONS,
        "status_options": [("all", _("همه‌ی وضعیت‌ها")), *Product.Status.choices],
        "status": status,
        "q": query,
        "page_obj": page_obj,
        "page_base": f"{_list_url(params)}&page=",
        "plan_rows": plan_rows,
        "unsupplied_groups": unsupplied_groups,
        "unread_alerts": unread_alerts,
        "unread_only": unread_only,
        "alerts_open": unread_alerts > 0 or alerts_choice in {"all", "unread"},
        "alerts_page": alerts_page,
        "alerts_list_url": alerts_list_url,
        "alerts_all_url": _list_url([*here, ("alerts", "all")]),
        "alerts_unread_url": _list_url([*here, ("alerts", "unread")]),
        "alerts_page_base": f"{alerts_list_url}&alerts_page=",
        "recent_alerts": [
            _decorate_alert(alert, list_url=alerts_list_url) for alert in alerts_page
        ],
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
                    "پایش زمان‌بندی‌شده متوقف شد. به‌روزرسانی‌های زمان‌بندی‌شده‌ی در صف لغو می‌شوند و هشدارهای ثبت‌شده همچنان ارسال می‌شوند."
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


def _link_state(ev: supplier_watch.LinkUsability) -> tuple[Any, str]:
    """One state per linked offer: whether the plan can be bought from it, and if not, why."""
    if ev.verification_status == "unverified":
        return _("در انتظار تأیید شما"), "attention"
    if ev.verification_status == "offer_drifted":
        return _("مشخصات پیشنهاد عوض شده"), "attention"
    if ev.verification_status == "promise_drifted":
        return _("شرایط پلن عوض شده"), "attention"
    if ev.usable:
        return _("آماده‌ی تأمین"), "done"
    return _("فعلاً در دسترس نیست"), "problem"


def _link_card(
    ev: supplier_watch.LinkUsability,
    position: int,
    total: int,
    *,
    usdt_rate: int | None,
    just_linked_id: int | None,
) -> dict[str, Any]:
    item = ev.item
    estimate = (
        supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate)
        if item.usd_equivalent_price is not None and usdt_rate is not None
        else None
    )
    state_label, state_tone = _link_state(ev)

    def action(name: str) -> str:
        return reverse(
            f"admin:catalog_product_supplier_watch_link_{name}", kwargs={"link_id": ev.link.pk}
        )

    return {
        "eval": ev,
        "link": ev.link,
        "item": item,
        "supplier": ev.supplier,
        "verified": ev.verification_status == "verified",
        "is_primary": ev.link.priority == 1,
        "is_just_linked": ev.link.pk == just_linked_id,
        "can_move_up": position > 1,
        "can_move_down": 0 < position < total - 1,
        "role_label": (
            gettext("تأمین‌کننده‌ی اصلی")
            if ev.link.priority == 1
            else gettext("جایگزین %(num)s") % {"num": formatting.to_panel_digits(position)}
        ),
        "state_label": state_label,
        "state_tone": state_tone,
        "error_message": (
            supplier_feed.error_message(ev.reading.error_code) if ev.reading.error_code else ""
        ),
        "wallet_error_message": (
            supplier_feed.error_message(ev.reading.wallet_error_code)
            if ev.reading.has_wallet_warning and ev.reading.wallet_error_code
            else ""
        ),
        "issues": [
            supplier_watch.USABILITY_REASON_LABELS.get(code, code)
            for code in ev.reasons
            # The state already says that the offer waits for its first comparison.
            if code != "unverified"
        ],
        "price_display": _quote_display(item),
        "estimate_display": formatting.panel_toman(estimate) if estimate is not None else "",
        "offer_url": supplier_offers_admin.offer_url(item.pk),
        "supplier_url": reverse(
            "admin:catalog_product_supplier_detail", kwargs={"supplier_key": ev.supplier.key}
        ),
        "verify_url": action("verify"),
        "primary_url": action("primary"),
        "move_url": action("move"),
        "remove_url": action("remove"),
        "refresh_url": (
            reverse(
                "admin:catalog_product_supplier_refresh_one",
                kwargs={"supplier_key": ev.supplier.key},
            )
            if supplier_feed.is_api_configured_for(ev.supplier.key)
            else ""
        ),
    }


def _plan_decisions(
    plan: Plan,
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
    cards: Sequence[dict[str, Any]],
    *,
    usdt_rate: int | None,
    settings_row: SupplierSettings,
    offers_url: str,
) -> list[dict[str, Any]]:
    """What the operator still has to settle for this plan, each with the step that settles it."""
    if not cards:
        return [
            {
                "text": gettext(
                    "این پلن هنوز تأمین‌کننده ندارد و هزینه و سود آن حساب نمی‌شود. یک پیشنهاد هم‌خوان پیدا کنید و وصل کنید."
                ),
                "tone": "attention",
                "label": gettext("پیدا کردن پیشنهاد"),
                "href": offers_url,
                "leaves_page": True,
            }
        ]
    decisions: list[dict[str, Any]] = []
    primary = cards[0]
    backup = next((card for card in cards[1:] if card["eval"].usable), None)
    for card in cards:
        if card["verified"]:
            continue
        name = {"role": card["role_label"], "supplier": f"\u2068{card['supplier'].label}\u2069"}
        if card["eval"].verification_status == "unverified":
            text = gettext(
                "%(role)s (%(supplier)s) هنوز با پلن مقایسه و تأیید نشده است و قیمت و موجودی آن به حساب نمی‌آید."
            )
        elif card["eval"].verification_status == "offer_drifted":
            text = gettext("مشخصات پیشنهاد %(role)s (%(supplier)s) بعد از تأیید شما عوض شده است.")
        else:
            text = gettext("شرایط پلن بعد از تأیید %(role)s (%(supplier)s) عوض شده است.")
        decisions.append(
            {
                "text": text % name,
                "tone": "attention",
                "label": gettext("مقایسه و تأیید"),
                "href": f"#link-{card['link'].pk}",
            }
        )
    if primary["verified"] and not primary["eval"].usable:
        reasons = " ".join(str(reason) for reason in primary["issues"])
        blocked: dict[str, Any] = {"text": reasons, "tone": "problem"}
        only_reading = all(code.startswith("catalog_") for code in primary["eval"].reasons)
        if only_reading and primary["refresh_url"]:
            blocked |= {
                "label": gettext("به‌روزرسانی تأمین‌کننده"),
                "action": primary["refresh_url"],
                "sends_next": True,
            }
        elif backup is not None:
            blocked |= {
                "label": gettext("انتخاب %(supplier)s به‌عنوان اصلی")
                % {"supplier": f"\u2068{backup['supplier'].label}\u2069"},
                "action": backup["primary_url"],
            }
        else:
            blocked |= {
                "label": gettext("پیدا کردن پیشنهاد دیگر"),
                "href": offers_url,
                "leaves_page": True,
            }
        decisions.append(blocked)
    if usdt_rate is None:
        decisions.append(
            {
                "text": gettext("نرخ تتر ثبت نشده است و هزینه‌ی تومانی پلن حساب نمی‌شود."),
                "tone": "attention",
                "label": gettext("ثبت نرخ تتر"),
                "href": "#supplier-usdt-rate",
            }
        )
    price_step = {"label": gettext("بازبینی قیمت"), "href": "#watch-approval-heading"}
    if margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE:
        decisions.append(
            {
                "text": gettext("قیمت فعلی %(amount)s کمتر از هزینه‌ی تأمین است.")
                % {"amount": formatting.panel_toman(abs(margin.margin_toman or 0))},
                "tone": "problem",
                **price_step,
            }
        )
    elif margin.estimated_cost is not None and plan.cost_price > 0:
        change = (margin.estimated_cost - int(plan.cost_price)) * 100 / int(plan.cost_price)
        rise = change >= settings_row.price_alert_threshold_percent
        fall = -change >= settings_row.price_drop_alert_threshold_percent
        if rise or fall:
            pattern = (
                gettext("هزینه‌ی تأمین از %(old)s به %(new)s بیشتر شده است.")
                if rise
                else gettext("هزینه‌ی تأمین از %(old)s به %(new)s کمتر شده است.")
            )
            decisions.append(
                {
                    "text": pattern
                    % {
                        "old": formatting.panel_toman(plan.cost_price),
                        "new": formatting.panel_toman(margin.estimated_cost),
                    },
                    "tone": "attention",
                    **price_step,
                }
            )
    if margin.scheduled_promo_below_cost:
        decisions.append(
            {
                "text": gettext(
                    "تخفیف زمان‌بندی‌شده‌ی این پلن کمتر از هزینه‌ی تأمین است. قیمت تخفیفی را پیش از شروع آن اصلاح کنید."
                ),
                "tone": "attention",
                **price_step,
            }
        )
    if any(code.below_cost for code in margin.single_unit_codes) or margin.cart_dependent_warnings:
        decisions.append(
            {
                "text": gettext("یک کد تخفیف فعال می‌تواند فروش این پلن را زیان‌ده کند."),
                "tone": "attention",
                "label": gettext("دیدن اثر کدها"),
                "href": "#watch-discounts",
            }
        )
    return decisions


HISTORY_ENTRIES = 10


def _audit_lines(entry: LogEntry) -> list[str]:
    """A price approval keeps full sentences, any other change keeps field names."""
    try:
        parts = json.loads(entry.change_message)
        fields = parts[0]["changed"]["fields"]
    except ValueError, TypeError, KeyError, IndexError:
        fields = []
    if fields and str(fields[0]).startswith("پیشنهاد مرجع"):
        return [str(line) for line in fields]
    return [str(entry.get_change_message() or entry)]


def _plan_history(plan: Plan) -> list[dict[str, Any]]:
    """The latest changes and alerts of one plan together, newest first."""
    entries = (
        LogEntry.objects.filter(
            content_type=ContentType.objects.get_for_model(Plan), object_id=str(plan.pk)
        )
        .select_related("user")
        .order_by("-action_time")[:HISTORY_ENTRIES]
    )
    alerts = SupplierAlert.objects.filter(plan=plan).order_by("-created_at")[:HISTORY_ENTRIES]
    events: list[dict[str, Any]] = [
        {"at": entry.action_time, "who": str(entry.user), "lines": _audit_lines(entry)}
        for entry in entries
    ]
    events += [
        {
            "at": alert.created_at,
            "who": gettext("بررسی خودکار"),
            "lines": [_alert_title(alert, plan)],
        }
        for alert in alerts
    ]
    return sorted(events, key=lambda event: event["at"], reverse=True)[:HISTORY_ENTRIES]


def _price_form(
    plan: Plan, estimate: int | None, submitted: dict[str, str] | None
) -> dict[str, Any]:
    """What the price form shows: what was just sent, else today's cost and the current prices."""
    promo = str(int(plan.promo_price)) if plan.promo_price is not None else ""
    if submitted is None:
        return {
            "cost": str(estimate if estimate is not None else int(plan.cost_price)),
            "sale": str(int(plan.sale_price)),
            "promo_action": "keep",
            "promo": promo,
            "confirm_loss": False,
        }
    return {
        "cost": submitted["new_cost_price"],
        "sale": submitted["new_sale_price"],
        "promo_action": submitted["promo_action"],
        "promo": submitted["new_promo_price"],
        "confirm_loss": submitted["confirm_loss"] == "on",
    }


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
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        supply.margin_driving_eval,
        usdt_rate_toman=usdt_rate,
        at=now,
        active_codes=_live_discount_codes(now),
    )

    # A price is approved from a supplier that can deliver now: the main one, else a backup.
    eligible_links: list[supplier_watch.LinkUsability] = []
    if supply.primary_eval is not None and supply.primary_eval.usable:
        eligible_links = [supply.primary_eval]
    elif supply.ready_backups:
        eligible_links = list(supply.ready_backups)
    chosen_eval = next(
        (ev for ev in eligible_links if ev.link.pk == selected_link_id),
        eligible_links[0] if eligible_links else None,
    )
    approval_token: str | None = None
    approval_estimate: int | None = None
    if (
        chosen_eval is not None
        and usdt_rate is not None
        and chosen_eval.item.usd_equivalent_price is not None
    ):
        approval_estimate = supplier_feed.estimate_toman(
            str(chosen_eval.item.usd_equivalent_price), usdt_rate
        )
        approval_token = supplier_watch.build_approval_token(
            plan, chosen_eval.link, usdt_rate_toman=usdt_rate, at=now
        )

    base_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    # One step back is enough: an address inside an address inside an address grows unreadable.
    return_to = with_return_to(read_return_to(request), "")
    plan_url = with_return_to(base_url, return_to)
    back_url = return_to or reverse("admin:catalog_product_supplier_watch")
    offers_url = (
        f"{reverse('admin:catalog_product_supplier_offers')}?{urlencode({'plan': plan.pk})}"
    )
    link_cards = [
        _link_card(
            ev,
            position,
            len(supply.link_evals),
            usdt_rate=usdt_rate,
            just_linked_id=just_linked_id,
        )
        for position, ev in enumerate(supply.link_evals)
    ]
    cost_is_estimate = margin.estimated_cost is not None
    supply_label, supply_tone = (
        (
            supplier_watch.SUPPLY_STATE_LABELS[supply.supply_state],
            supplier_watch.SUPPLY_STATE_TONES[supply.supply_state],
        )
        if links
        else (_("بدون تأمین‌کننده"), "attention")
    )
    return {
        **admin_instance.admin_site.each_context(request),
        "title": gettext("تأمین و سود پلن"),
        "opts": Product._meta,
        "plan": plan,
        "product": plan.product,
        "back_url": back_url,
        "back_label": gettext("بازگشت به %(place)s") % {"place": place_name(back_url)},
        "return_to": return_to,
        "return_param": RETURN_PARAM,
        "plan_url": plan_url,
        "product_url": with_return_to(
            reverse("admin:catalog_product_change", args=[plan.product_id]), plan_url
        ),
        "plan_edit_url": with_return_to(
            reverse("admin:catalog_plan_change", args=[plan.pk]), plan_url
        ),
        "plan_history_url": reverse("admin:catalog_plan_history", args=[plan.pk]),
        "offers_url": offers_url,
        **supplier_offers_admin.rate_context(usdt_rate, next_url=plan_url),
        "supply": supply,
        "supply_label": supply_label,
        "supply_tone": supply_tone,
        "margin": margin,
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        "cost_price_display": formatting.panel_toman(plan.cost_price),
        "cost_is_estimate": cost_is_estimate,
        "cost_display": formatting.panel_toman(
            margin.estimated_cost if margin.estimated_cost is not None else plan.cost_price
        ),
        "recorded_cost_differs": cost_is_estimate
        and int(plan.cost_price) != int(margin.estimated_cost or 0),
        "promo_price_display": (
            formatting.panel_toman(plan.promo_price) if plan.promo_price is not None else ""
        ),
        "margin_display": (
            formatting.panel_toman(abs(margin.margin_toman))
            if margin.margin_toman is not None
            else ""
        ),
        "margin_percent_display": _margin_percent_display(margin),
        "margin_is_loss": margin.margin_toman is not None and margin.margin_toman < 0,
        "stock_display": (
            gettext("بدون محدودیت")
            if plan.stock_quantity is None
            else gettext("%(count)s عدد")
            % {"count": formatting.to_panel_digits(plan.stock_quantity)}
        ),
        "decisions": _plan_decisions(
            plan,
            supply,
            margin,
            link_cards,
            usdt_rate=usdt_rate,
            settings_row=settings_row,
            offers_url=offers_url,
        ),
        "link_cards": link_cards,
        "reference_choices": (
            [
                {
                    "label": ev.supplier.label,
                    "url": with_return_to(f"{base_url}?ref_link={ev.link.pk}", return_to),
                    "selected": chosen_eval is not None and ev.link.pk == chosen_eval.link.pk,
                }
                for ev in eligible_links
            ]
            if len(eligible_links) > 1
            else []
        ),
        "chosen_eval": chosen_eval,
        "approval_token": approval_token,
        "approval_estimate_display": (
            formatting.panel_toman(approval_estimate) if approval_estimate is not None else ""
        ),
        "approval_quote_display": (
            _quote_display(chosen_eval.item) if chosen_eval is not None else ""
        ),
        "approve_url": reverse(
            "admin:catalog_product_supplier_watch_plan_approve", kwargs={"plan_id": plan.pk}
        ),
        "approval_error": approval_error,
        "price_form": _price_form(plan, approval_estimate, submitted_form),
        # A loss is confirmed only where one is possible: today, or in what was just sent.
        "asks_loss": submitted_form is not None
        or margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE,
        "code_risk": any(code.below_cost for code in margin.single_unit_codes)
        or bool(margin.cart_dependent_warnings),
        "history": _plan_history(plan),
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
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    return supplier_admin._private(redirect(with_return_to(plan_url, read_return_to(request))))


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
    on_offer = request.POST.get("offer_page") == "1"
    if on_offer and item_id is None:
        # The link went away in another tab. The offer is still what the operator is looking at.
        item_id = supplier_offers_admin.digits_id(request.POST.get("supplier_item_id"))
    if on_offer and item_id is not None:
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
            next_url = supplier_offers_admin.offer_url(
                item.pk, list_url=next_url, plan=plan, linked=linked
            )
    if error:
        messages.error(request, error)
    else:
        messages.success(request, notice)
    if not next_url and plan_id is not None:
        next_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_id})
        if linked is not None:
            next_url = f"{next_url}?{urlencode({'linked': linked})}#link-{linked}"
        next_url = with_return_to(next_url, read_return_to(request))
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
        changed = {"offer_changed_since_review", "promise_changed_since_review"}
        if exc.code in changed and request.POST.get("offer_page") == "1":
            # The answer already carries the new comparison, so nothing has to be reopened.
            error = gettext(
                "پیش از تأیید، مشخصات پیشنهاد یا پلن تغییر کرد. مقایسه‌ی جدید را ببینید و دوباره تأیید کنید."
            )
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
