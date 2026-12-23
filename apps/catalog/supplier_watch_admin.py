"""Owner-only Unfold panel views for supplier Watch Overview and Plan Review."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import Case, F, IntegerField, Q, Subquery, Value, When
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, QueryDict
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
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
    SupplierRefreshJob,
    SupplierSettings,
)
from apps.catalog.promise_history import promise_changes
from apps.core import formatting
from apps.core.admin_return import place_name
from apps.core.panel_links import RETURN_PARAM, read_return_to, with_return_to
from apps.core.templatetags import panel_lists
from apps.core.templatetags.fa import panel_name


def annotate_watch_settings(qs: Any) -> Any:
    """Attach the shared rate via Subquery so lazy admin rendering stays O(1)."""
    return qs.annotate(
        _watch_usdt_rate=Subquery(
            SupplierSettings.objects.filter(id=1).values("usdt_rate_toman")[:1]
        ),
    )


def watch_settings_from_obj(obj: Any) -> SupplierSettings:
    if hasattr(obj, "_watch_usdt_rate"):
        return SupplierSettings(id=1, usdt_rate_toman=obj._watch_usdt_rate)
    return SupplierSettings.objects.filter(id=1).first() or SupplierSettings(id=1)


def _saved_rate(settings_row: SupplierSettings) -> int | None:
    rate = settings_row.usdt_rate_toman
    return int(rate) if rate is not None else None


def summarize_plan_links_light(
    plan: Plan, links: Sequence[PlanSupplierLink], *, now: Any | None = None
) -> dict[str, Any]:
    """Compact O(1) sourcing summary for Product and Plan admin changelist columns."""
    ref = now or timezone.now()
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, now=ref)
    state = supplier_watch.plan_state(supply)
    return {
        "has_links": bool(links),
        "primary_label": supply.primary_eval.supplier.label if supply.primary_eval else "",
        "backup_count": max(0, len(supply.link_evals) - 1),
        "status_label": str(state.label),
        "status_tone": state.tone,
        "plan_watch_url": plan_watch_url,
    }


def _toman(value: Any) -> str:
    return formatting.panel_toman(value) if value is not None else ""


def _share_of_price(amount: int, price: Any) -> str:
    """Profit or loss as a share of what the customer pays now, or nothing to show."""
    if int(price) <= 0:
        return ""
    share = round(abs(amount) * 100 / int(price))
    return formatting.panel_percent(share)


def _no_profit_reason(supply: supplier_watch.PlanSupplySummary, usdt_rate: int | None) -> str:
    """Why the profit is not calculated, where the state of the supply does not say it."""
    ev = supply.margin_driving_eval or supply.primary_eval
    if ev is None:
        return ""
    if usdt_rate is None:
        return gettext("نرخ تتر ثبت نشده است")
    if ev.item.usd_equivalent_price is None:
        return gettext("قیمت پیشنهاد به دلار یا تتر نیست")
    return ""


def plan_money(
    plan: Plan,
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
    *,
    usdt_rate: int | None,
    now: Any,
) -> dict[str, Any]:
    """Cost and profit as every page shows them, each figure with where it comes from.

    A supplier that only waits for a confirmation gives an estimate that says so. An old list
    gives its last figure in the note alone: a profit from last week must not look like today's.
    """
    estimate = supplier_watch.estimate_before_ready(plan, supply, usdt_rate_toman=usdt_rate, at=now)
    cost, profit, note = margin.estimated_cost, margin.margin_toman, ""
    is_estimate = False
    if profit is None and estimate is not None and estimate.is_current:
        cost, profit, is_estimate = estimate.cost, estimate.margin, True
        state = supplier_watch.link_state(supply.link_evals[0])
        note = (
            gettext("برآورد، تأمین‌کننده هنوز تأیید نشده است")
            if state.key == "unverified"
            else gettext("برآورد، تأمین‌کننده باید دوباره تأیید شود")
        )
    elif profit is None:
        note = _no_profit_reason(supply, usdt_rate)
        if estimate is not None:
            known = (
                gettext("آخرین برآورد: ضرر %(amount)s")
                if estimate.margin < 0
                else gettext("آخرین برآورد: سود %(amount)s")
            ) % {"amount": formatting.panel_toman(abs(estimate.margin))}
            note = known
    return {
        "cost_display": formatting.panel_toman(plan.cost_price if cost is None else cost),
        # False: the cost last recorded on the plan, which no supplier stands behind now.
        "cost_is_known": cost is not None,
        "recorded_cost_display": (
            formatting.panel_toman(plan.cost_price)
            if cost is not None and int(plan.cost_price) != cost
            else ""
        ),
        "margin_display": _toman(abs(profit)) if profit is not None else "",
        "margin_is_loss": profit is not None and profit < 0,
        "margin_is_estimate": is_estimate,
        "margin_percent_display": (
            _share_of_price(profit, margin.pre_code_price) if profit is not None else ""
        ),
        "margin_note": note,
        # The note is a figure of an old list, not the reason why there is none.
        "margin_is_past": profit is None and estimate is not None,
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
    usdt_rate = _saved_rate(settings_row)
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    supply = supplier_watch.evaluate_plan_supply(plan, links, now=ref)
    margin = supplier_watch.evaluate_plan_margin(
        plan, supply.margin_driving_eval, usdt_rate_toman=usdt_rate, at=ref, active_codes=[]
    )
    link_entries: list[dict[str, Any]] = []
    for idx, ev in enumerate(supply.link_evals):
        item = ev.item
        est = (
            supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate)
            if item.usd_equivalent_price is not None and usdt_rate is not None
            else None
        )
        state = supplier_watch.link_state(ev)
        link_entries.append(
            {
                "role_label": (
                    gettext("اصلی")
                    if ev.link.priority == 1
                    else gettext("جایگزین %(num)s") % {"num": formatting.to_panel_digits(idx)}
                ),
                "supplier_label": ev.supplier.label,
                "offer_name": item.name,
                "price_display": _quote_display(item),
                "estimate_display": _toman(est),
                "status_label": str(state.label),
                "status_tone": state.tone,
                "anchor_url": f"{plan_watch_url}#link-{ev.link.pk}",
            }
        )
    state = supplier_watch.plan_state(supply)
    return {
        "plan": plan,
        "plan_watch_url": plan_watch_url,
        "has_links": bool(link_entries),
        "supply_label": str(state.label),
        "supply_tone": state.tone,
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate, now=ref),
        "unverified_count": sum(ev.verification_status != "verified" for ev in supply.link_evals),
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


def _linked_with_promises(**filters: Any) -> list[PlanSupplierLink]:
    return list(
        PlanSupplierLink.objects.filter(verified_at__isnull=False, **filters)
        .select_related("plan__product", "supplier_item__supplier")
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
        .prefetch_related("plan__product__specs", "plan__product__sections")
        .order_by("plan__sort_order", "plan_id", "priority")
    )


def _promise_holds(link: PlanSupplierLink) -> bool:
    return link.verified_promise_fingerprint == supplier_watch.compute_promise_fingerprint(
        link.plan
    )


def confirmed_links(request: HttpRequest, **plans: Any) -> list[PlanSupplierLink]:
    """The links whose confirmation still holds, read before a form changes what they promise."""
    if not request.user.is_superuser:
        # Only the owner sees suppliers, so nobody else is told about them either.
        return []
    return [link for link in _linked_with_promises(**plans) if _promise_holds(link)]


def warn_of_lost_confirmations(request: HttpRequest, before: Sequence[PlanSupplierLink]) -> None:
    """Says so when a save changed a plan's promises, and with them ended a confirmation.

    The confirmation has to be given again on purpose; what must not happen is that it goes
    without a word while the form says only «saved».
    """
    if not before:
        return
    # Read again: a plan deleted by the same save has no link left to confirm.
    after = _linked_with_promises(pk__in=[link.pk for link in before])
    lost = {link.plan_id: link for link in reversed(after) if not _promise_holds(link)}
    if not lost:
        return
    if len(lost) == 1:
        (link,) = lost.values()
        text = gettext(
            "شرایط پلن «%(plan)s» تغییر کرد و تأمین‌کننده‌ی آن باید دوباره تأیید شود."
        ) % {"plan": link.plan}
        url = _confirm_address(link, read_return_to(request))
    else:
        text = gettext(
            "شرایط %(count)s پلن تغییر کرد و تأمین‌کننده‌ی آن‌ها باید دوباره تأیید شود."
        ) % {"count": formatting.to_panel_digits(len(lost))}
        name = next(iter(lost.values())).plan.product.name
        url = _list_url([("filter", "attention"), ("q", name)])
    messages.warning(
        request, format_html('{} <a href="{}">{}</a>', text, url, gettext("مقایسه و تأیید"))
    )


def _confirm_address(link: PlanSupplierLink, way_back: str) -> str:
    """Where a link is confirmed: its offer when the work goes on in the offers, else its plan."""
    list_url = urlsplit(way_back)._replace(fragment="").geturl()
    if urlsplit(way_back).path == reverse("admin:catalog_product_supplier_offers"):
        return supplier_offers_admin.offer_url(link.supplier_item_id, list_url=list_url)
    plan_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": link.plan_id}
    )
    return f"{with_return_to(plan_url, list_url)}#link-{link.pk}"


# The page's lists, each with its own address: what waits for the operator first.
WATCH_TABS: tuple[tuple[str, Any], ...] = (
    ("attention", _("نیازمند بررسی")),
    ("missing", _("بدون تأمین‌کننده")),
    ("all", _("متصل")),
)
# Narrower views of «نیازمند بررسی». Home links to one of them by its address.
WATCH_PROBLEM_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("attention", _("همه‌ی مشکل‌ها")),
    # The home page counts these two apart, and each count opens its own plans.
    ("misfits", _("با پلن هم‌خوان نیست")),
    ("waiting", _("در انتظار تأیید")),
    ("below_cost", _("ضرر در قیمت فعلی")),
    ("supply", _("مشکل تأمین یا تأیید")),
)
WATCH_FILTER_KEYS = {key for key, _label in (*WATCH_TABS, *WATCH_PROBLEM_OPTIONS)}
WATCH_PROBLEM_KEYS = {key for key, _label in WATCH_PROBLEM_OPTIONS}
LINKED_PLANS_PER_PAGE = 40
# Counted in products: a product with two plans stays whole on one page.
UNSUPPLIED_PRODUCTS_PER_PAGE = 20
ALERTS_PER_PAGE = 20


# The addresses inside the page that a link or a label leads to.
_WATCH_SETTING_IDS = {
    "watch_interval_minutes": "watch-interval",
    "price_alert_threshold_percent": "watch-hike-pct",
    "price_drop_alert_threshold_percent": "watch-drop-pct",
}
# The settings form in its own order: the name of each box, its label on the page and its bounds.
WATCH_SETTING_FIELDS: tuple[tuple[str, Any, int, int], ...] = (
    (
        "watch_interval_minutes",
        _("فاصله‌ی بررسی‌ها (دقیقه)"),
        supplier_watch.MIN_WATCH_INTERVAL_MINUTES,
        supplier_watch.MAX_WATCH_INTERVAL_MINUTES,
    ),
    (
        "price_alert_threshold_percent",
        _("هشدار افزایش قیمت (درصد)"),
        supplier_watch.MIN_ALERT_THRESHOLD_PERCENT,
        supplier_watch.MAX_ALERT_THRESHOLD_PERCENT,
    ),
    (
        "price_drop_alert_threshold_percent",
        _("هشدار کاهش قیمت (درصد)"),
        supplier_watch.MIN_ALERT_THRESHOLD_PERCENT,
        supplier_watch.MAX_ALERT_THRESHOLD_PERCENT,
    ),
)


def _bounded_int(raw: str, *, low: int, high: int) -> int | None:
    cleaned = str(raw or "").strip().translate(supplier_feed._ALL_DIGITS_TO_LATIN)
    # Python refuses to read a number of thousands of digits, and none of these has more than six.
    if not cleaned.isascii() or not cleaned.isdigit() or len(cleaned) > 12:
        return None
    value = int(cleaned)
    return value if low <= value <= high else None


def _read_watch_settings(posted: Any) -> tuple[dict[str, int], dict[str, str]]:
    """Every box of the settings form, and what is wrong with each one that is."""
    values: dict[str, int] = {}
    errors: dict[str, str] = {}
    for name, label, low, high in WATCH_SETTING_FIELDS:
        value = _bounded_int(posted.get(name, ""), low=low, high=high)
        if value is None:
            errors[name] = gettext("مقدار «%(field)s» باید عددی بین %(low)s و %(high)s باشد.") % {
                "field": label,
                "low": formatting.to_panel_digits(low),
                "high": formatting.to_panel_digits(high),
            }
        else:
            values[name] = value
    return values, errors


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


def _has_code_risk(margin: supplier_watch.PlanMarginSummary) -> bool:
    return any(code.below_cost for code in margin.single_unit_codes) or bool(
        margin.cart_dependent_warnings
    )


def _plan_issues(
    supply: supplier_watch.PlanSupplySummary, margin: supplier_watch.PlanMarginSummary
) -> list[dict[str, str]]:
    """What the state of a linked plan does not say yet, the costliest first."""
    issues: list[dict[str, str]] = []
    if margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE:
        issues.append({"text": gettext("قیمت فعلی کمتر از قیمت تأمین است."), "tone": "problem"})
    primary = supply.primary_eval
    if primary is not None and not primary.usable:
        state = supplier_watch.link_state(primary)
        if supply.ready_backups:
            issues.append(
                {
                    "text": gettext("تأمین‌کننده‌ی اصلی: %(state)s") % {"state": state.label},
                    "tone": state.tone,
                }
            )
        elif state.key == "mismatch":
            issues.append({"text": primary.comparison.hard_issues[0][1], "tone": "problem"})
    elif any(ev.verification_status != "verified" for ev in supply.link_evals):
        issues.append(
            {"text": gettext("یک تأمین‌کننده‌ی جایگزین تأیید نشده است."), "tone": "attention"}
        )
    if margin.scheduled_promo_below_cost:
        issues.append(
            {
                "text": gettext("تخفیف زمان‌بندی‌شده کمتر از قیمت تأمین است."),
                "tone": "attention",
            }
        )
    if _has_code_risk(margin):
        issues.append(
            {
                "text": gettext("با یک کد تخفیف فعال، فروش این پلن ممکن است ضرر بدهد."),
                "tone": "attention",
            }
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
    usdt_rate: int | None,
    now: Any,
    active_codes: list[Any],
) -> dict[str, Any]:
    supply = supplier_watch.evaluate_plan_supply(plan, links, now=now)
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
        or _has_code_risk(margin)
    )
    primary_ev = supply.primary_eval
    driving_ev = supply.margin_driving_eval or primary_ev
    state = supplier_watch.plan_state(supply)
    return {
        "plan": plan,
        "product": plan.product,
        "plan_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
        "supply": supply,
        "state_label": str(state.label),
        "state_tone": state.tone,
        "margin": margin,
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate, now=now),
        "primary_supplier_label": primary_ev.supplier.label if primary_ev else "—",
        "primary_wallet_warning": bool(primary_ev and primary_ev.reading.has_wallet_warning),
        "driving_quote_display": _quote_display(driving_ev.item) if driving_ev else "",
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        "issues": _plan_issues(supply, margin),
        "ready_backup_count": len(supply.ready_backups),
        "backup_total": max(0, len(supply.link_evals) - 1),
        "needs_attention": needs_attention,
    }


def _alert_title(alert: SupplierAlert, plan: Plan | None) -> str:
    """The alert's title for this page.

    A Latin name and the Persian digit after it change places on screen, so each name gets its
    own direction. The mark between them belongs to the Telegram message; the panel joins the
    same names with a comma. Stored alerts are read the same way, whenever they were written.
    """
    title = alert.title
    if plan is not None:
        product, name = plan.product.name, plan.title
        named = formatting.panel_join((f"\u2068{product}\u2069", f"\u2068{name}\u2069"))
        # Titles were once written with a dash, and those alerts are still in the list.
        for joined in (f"{product} · {name}", f"{product} — {name}"):
            if joined in title:
                return title.replace(joined, named)
    supplier = alert.supplier.label
    # Only at the end, where a title puts it: a short name could also stand inside a word.
    if title.endswith(f": {supplier}"):
        return f"{title.removesuffix(supplier)}\u2068{supplier}\u2069"
    return title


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
    usdt_rate = _saved_rate(settings_row)
    all_links = list(
        PlanSupplierLink.objects.select_related(
            "plan", "plan__product", "supplier_item", "supplier_item__supplier"
        )
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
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
                "offers_url": with_return_to(
                    f"{offers_url}?{urlencode({'plan': plan.pk})}", list_url
                ),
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
    return _render_overview(admin_instance, request, address=request.GET)


def _render_overview(
    admin_instance: Any,
    request: HttpRequest,
    *,
    address: QueryDict,
    typed_settings: dict[str, str] | None = None,
    settings_errors: dict[str, str] | None = None,
) -> HttpResponse:
    """The plans page for an address. A refused settings form is answered with the same page,
    its section open on what was typed."""
    now = timezone.now()
    settings_row = supplier_watch.get_watch_settings()
    usdt_rate = _saved_rate(settings_row)
    rows = linked_plan_rows(settings_row, now)
    attention_rows = [row for row in rows if row["needs_attention"]]
    below_cost_rows = [
        row
        for row in rows
        if row["margin"].margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE
    ]
    missing_count = plan_matching.plans_without_supplier().count()
    counts = {"attention": len(attention_rows), "missing": missing_count, "all": len(rows)}

    filter_key = address.get("filter", "").strip()
    if filter_key not in WATCH_FILTER_KEYS:
        # The page opens on the first list that has something in it.
        filter_key = next((key for key, _label in WATCH_TABS if counts[key]), "all")
    tab_key = "attention" if filter_key in WATCH_PROBLEM_KEYS else filter_key
    query = supplier_feed.clamp_search_query(address.get("q", ""))
    status = address.get("status", "all").strip()
    if status not in Product.Status.values or tab_key != "missing":
        status = "all"

    params: list[tuple[str, str]] = [("filter", filter_key)]
    if query:
        params.append(("q", query))
    if status != "all":
        params.append(("status", status))
    page_number = address.get("page", "")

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
            "misfits": [
                row
                for row in rows
                if any(
                    supplier_watch.link_state(ev).needs_another_offer
                    for ev in row["supply"].link_evals
                )
            ],
            "waiting": [
                row
                for row in rows
                if any(
                    supplier_watch.link_state(ev).can_be_confirmed
                    for ev in row["supply"].link_evals
                )
            ],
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

    alerts = SupplierAlert.objects.select_related("plan", "plan__product", "supplier").defer(
        "supplier__items", "supplier__avatar_data"
    )
    unread = alerts.filter(acknowledged_at__isnull=True)
    unread_alerts = unread.count()
    alerts_choice = address.get("alerts", "")
    # Without a choice in the address, what is still unread is what matters.
    unread_only = alerts_choice == "unread" or (alerts_choice != "all" and unread_alerts > 0)
    alerts_page = Paginator(unread if unread_only else alerts, ALERTS_PER_PAGE).get_page(
        address.get("alerts_page")
    )
    alerts_url = _list_url(
        [*here, *([("alerts", alerts_choice)] if alerts_choice in {"all", "unread"} else [])]
    )
    # An alert dealt with on the second page of them leads back to that page.
    alerts_list_url = (
        f"{alerts_url}&alerts_page={alerts_page.number}" if alerts_page.number > 1 else alerts_url
    )

    kept = [("q", query)] if query else []
    clear_url = _list_url([("filter", tab_key)])
    chips: list[dict[str, str]] = []
    if query:
        chips.append(
            {
                "label": gettext("جستجو: %(value)s") % {"value": query},
                "href": _list_url([pair for pair in params if pair[0] != "q"]),
            }
        )
    if status != "all":
        chips.append(
            {
                "label": gettext("وضعیت محصول: %(value)s")
                % {"value": Product.Status(status).label},
                "href": _list_url([pair for pair in params if pair[0] != "status"]),
            }
        )
    if filter_key in WATCH_PROBLEM_KEYS - {"attention"}:
        chips.append(
            {
                "label": gettext("نوع مشکل: %(value)s")
                % {"value": dict(WATCH_PROBLEM_OPTIONS)[filter_key]},
                "href": _list_url([("filter", tab_key), *kept]),
            }
        )
    context = {
        **admin_instance.admin_site.each_context(request),
        "title": _("تأمین و سود پلن‌ها"),
        "opts": Product._meta,
        "settings_row": settings_row,
        "telegram_configured": supplier_watch._telegram_configured(),
        "watch_settings_url": reverse("admin:catalog_product_supplier_watch_settings"),
        "settings_fields": [
            {
                "name": name,
                "id": _WATCH_SETTING_IDS[name],
                "label": label,
                "value": (typed_settings or {}).get(name, getattr(settings_row, name)),
                "error": (settings_errors or {}).get(name, ""),
                # The first refused box takes the focus.
                "focus": name == next(iter(settings_errors or {}), ""),
            }
            for name, label, _low, _high in WATCH_SETTING_FIELDS
        ],
        "settings_refused": bool(settings_errors),
        **supplier_offers_admin.rate_context(usdt_rate, next_url=list_url, request=request),
        "total_linked_plans": len(rows),
        "attention_count": len(attention_rows),
        "below_cost_count": len(below_cost_rows),
        "missing_count": missing_count,
        "matched_count": matched_count,
        "narrowed": bool(chips),
        "chips": chips,
        "clear_url": clear_url,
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
        "pager": panel_lists._pager(
            page_obj.paginator, page_obj.number, lambda n: f"{_list_url(params)}&page={n}"
        ),
        "plan_rows": plan_rows,
        "unsupplied_groups": unsupplied_groups,
        "unread_alerts": unread_alerts,
        "unread_only": unread_only,
        "alerts_open": unread_alerts > 0 or alerts_choice in {"all", "unread"},
        "alerts_pager": panel_lists._pager(
            alerts_page.paginator,
            alerts_page.number,
            lambda n: f"{alerts_url}&alerts_page={n}#watch-alerts-heading",
        ),
        "alerts_list_url": alerts_list_url,
        "alerts_all_url": _list_url([*here, ("alerts", "all")]),
        "alerts_unread_url": _list_url([*here, ("alerts", "unread")]),
        "recent_alerts": [
            _decorate_alert(alert, list_url=f"{alerts_list_url}#watch-alerts-list")
            for alert in alerts_page
        ],
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
        **supplier_admin.refresh_program(request),
    }
    return supplier_admin._private(
        render(
            request,
            "admin/catalog/supplier_watch_overview.html",
            context,
            status=400 if settings_errors else 200,
        )
    )


def supplier_watch_settings_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    supplier_admin._require_owner(request)
    fallback = reverse("admin:catalog_product_supplier_watch")
    if request.method != "POST":
        # A refused form leaves this address in the bar; opened again it is the page it came from.
        return supplier_admin._private(redirect(fallback))
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback=fallback)
    settings_row = supplier_watch.get_watch_settings()
    enabled = settings_row.watch_enabled
    values = {name: getattr(settings_row, name) for name, *_bounds in WATCH_SETTING_FIELDS}
    action = request.POST.get("watch_action", "save").strip()
    if action == "pause":
        enabled = False
        notice = gettext(
            "بررسی خودکار خاموش شد. به‌روزرسانی‌های زمان‌بندی‌شده‌ی در صف لغو می‌شود، ولی هشدارهای ثبت‌شده همچنان فرستاده می‌شود."
        )
    elif action == "resume":
        enabled = True
        notice = gettext("بررسی خودکار روشن شد.")
    else:
        # The switch has its own button: a page left open must not turn it back.
        notice = gettext("تنظیمات بررسی خودکار ذخیره شد.")
        values, errors = _read_watch_settings(request.POST)
        if errors:
            address = QueryDict(urlsplit(next_url).query)
            return _render_overview(
                admin_instance,
                request,
                address=address,
                typed_settings={
                    name: request.POST.get(name, "") for name, *_bounds in WATCH_SETTING_FIELDS
                },
                settings_errors=errors,
            )
    try:
        supplier_watch.save_watch_settings(
            watch_enabled=enabled,
            watch_interval_minutes=values["watch_interval_minutes"],
            hike_threshold_percent=values["price_alert_threshold_percent"],
            drop_threshold_percent=values["price_drop_alert_threshold_percent"],
        )
    except supplier_watch.WatchServiceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, notice)
    return supplier_admin._private(redirect(next_url))


# What the pill of a link already says in full, so the card does not say it again under it.
_TOLD_BY_STATE: dict[str, frozenset[str]] = {
    "unverified": frozenset({"unverified"}),
    "drifted": frozenset({"offer_drifted", "promise_drifted"}),
    "old_list": frozenset({"catalog_stale"}),
    # Not confirmed yet either, but that is not what stands in the way.
    "mismatch": frozenset({"unverified"}),
    "removed": frozenset({"offer_inactive", "unverified"}),
}


def _link_card(
    ev: supplier_watch.LinkUsability,
    position: int,
    total: int,
    *,
    usdt_rate: int | None,
    just_linked_id: int | None,
    active_job: SupplierRefreshJob | None,
    changed_fields: Sequence[str] = (),
    plan_url: str = "",
) -> dict[str, Any]:
    item = ev.item
    # The offer's and the supplier's pages lead back to this card.
    here = f"{plan_url}#link-{ev.link.pk}" if plan_url else ""
    estimate = (
        supplier_feed.estimate_toman(str(item.usd_equivalent_price), usdt_rate)
        if item.usd_equivalent_price is not None and usdt_rate is not None
        else None
    )
    state = supplier_watch.link_state(ev)
    told = _TOLD_BY_STATE.get(state.key, frozenset())
    blocker_codes = {code for code, _message in ev.comparison.hard_issues}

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
        "state": state,
        "state_label": state.label,
        "state_tone": state.tone,
        "error_message": (
            supplier_feed.error_message(ev.reading.error_code) if ev.reading.error_code else ""
        ),
        "wallet_error_message": (
            supplier_feed.error_message(ev.reading.wallet_error_code)
            if ev.reading.has_wallet_warning and ev.reading.wallet_error_code
            else ""
        ),
        # Why the comparison cannot be confirmed, in the exact words of each mismatch.
        "blockers": [message for _code, message in ev.comparison.hard_issues],
        "cautions": [message for _code, message in ev.comparison.warnings],
        # Everything else that keeps the plan from being bought here.
        "issues": [
            supplier_watch.USABILITY_REASON_LABELS.get(code, code)
            for code in ev.reasons
            if code not in told and code not in blocker_codes
        ],
        "changed_fields": list(changed_fields),
        "price_display": _quote_display(item),
        "estimate_display": _toman(estimate),
        "offer_url": supplier_offers_admin.offer_url(item.pk, return_to=here),
        "supplier_url": with_return_to(
            reverse(
                "admin:catalog_product_supplier_detail", kwargs={"supplier_key": ev.supplier.key}
            ),
            here,
        ),
        "description": supplier_feed.readable_description(item.description),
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
        # A refresh already asked for: its state stands where the button was.
        "refresh_state": (
            str(supplier_admin.JOB_STATUS_LABELS.get(active_job.status, "")) if active_job else ""
        ),
        # The refresh stands beside each sentence that needs it, else on the supplier's own card.
        "offers_refresh": True,
    }


def _refresh_step(card: dict[str, Any]) -> dict[str, Any]:
    """The refresh of one supplier's list as a step, or its state once it was asked for."""
    card["offers_refresh"] = False
    if card["refresh_state"]:
        return {"waiting": card["refresh_state"]}
    return {
        "label": gettext("به‌روزرسانی تأمین‌کننده"),
        "action": card["refresh_url"],
        "sends_next": True,
    }


def _link_decision(card: dict[str, Any], *, offers_url: str) -> dict[str, Any] | None:
    """What the operator has to settle about the comparison of one link."""
    state = card["state"]
    name = {"role": card["role_label"], "supplier": f"\u2068{card['supplier'].label}\u2069"}
    if state.needs_another_offer:
        # Confirming is refused here, so the step leads to another offer.
        return {
            "text": f"{name['role']} ({name['supplier']}): {card['blockers'][0]}",
            "tone": state.tone,
            "label": gettext("انتخاب پیشنهاد دیگر"),
            "href": offers_url,
            "leaves_page": True,
        }
    if not state.can_be_confirmed:
        return None
    if state.key == "unverified":
        text = gettext("%(role)s (%(supplier)s) هنوز با پلن مقایسه و تأیید نشده است.")
    elif card["eval"].verification_status == "offer_drifted":
        text = gettext("مشخصات پیشنهاد %(role)s (%(supplier)s) بعد از تأیید شما تغییر کرده است.")
    else:
        text = gettext("شرایط پلن بعد از تأیید %(role)s (%(supplier)s) تغییر کرده است.")
    return {
        "text": text % name,
        "tone": state.tone,
        "label": gettext("مقایسه و تأیید"),
        "href": f"#link-{card['link'].pk}",
    }


def _blocked_primary_decision(
    cards: Sequence[dict[str, Any]], *, offers_url: str
) -> dict[str, Any] | None:
    """The step for a confirmed main supplier that cannot deliver now."""
    primary = cards[0]
    state = primary["state"]
    if state.key not in {"blocked", "old_list"}:
        return None
    # The step says the reason, so the card under it keeps only its pill.
    reasons = [
        str(supplier_watch.USABILITY_REASON_LABELS.get(code, code))
        for code in primary["eval"].reasons
    ]
    if primary["error_message"]:
        reasons.append(str(primary["error_message"]))
    primary["issues"], primary["error_message"] = [], ""
    who = f"{primary['role_label']} (\u2068{primary['supplier'].label}\u2069)"
    step: dict[str, Any] = {"text": f"{who}: {' '.join(reasons)}", "tone": state.tone}
    backup = next((card for card in cards[1:] if card["eval"].usable), None)
    if state.key == "old_list" and primary["refresh_url"]:
        return step | _refresh_step(primary)
    if backup is not None:
        return step | {
            "label": gettext("انتخاب %(supplier)s به‌عنوان اصلی")
            % {"supplier": f"\u2068{backup['supplier'].label}\u2069"},
            "action": backup["primary_url"],
        }
    return step | {
        "label": gettext("انتخاب پیشنهاد دیگر"),
        "href": offers_url,
        "leaves_page": True,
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
                    "این پلن هنوز تأمین‌کننده ندارد و سود آن با قیمت امروز حساب نمی‌شود. یک پیشنهاد هم‌خوان پیدا کنید و به پلن متصل کنید."
                ),
                "tone": "attention",
                "label": gettext("انتخاب تأمین‌کننده"),
                "href": offers_url,
                "leaves_page": True,
            }
        ]
    decisions = [
        step
        for step in (
            *(_link_decision(card, offers_url=offers_url) for card in cards),
            _blocked_primary_decision(cards, offers_url=offers_url),
        )
        if step is not None
    ]
    if usdt_rate is None:
        decisions.append(
            {
                "text": gettext("نرخ تتر ثبت نشده است و قیمت تأمین به تومان حساب نمی‌شود."),
                "tone": "attention",
                "label": gettext("ثبت نرخ تتر"),
                "href": "#supplier-usdt-rate",
            }
        )
    price_step = {"label": gettext("بازبینی قیمت"), "href": "#watch-approval-heading"}
    if margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE:
        decisions.append(
            {
                "text": gettext("قیمت فعلی %(amount)s کمتر از قیمت تأمین است.")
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
            decisions.append(
                {
                    "text": gettext("قیمت تأمین از %(old)s به %(new)s رسیده است.")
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
                    "تخفیف زمان‌بندی‌شده‌ی این پلن کمتر از قیمت تأمین است. قیمت تخفیفی را پیش از شروع آن اصلاح کنید."
                ),
                "tone": "attention",
                **price_step,
            }
        )
    if _has_code_risk(margin):
        decisions.append(
            {
                "text": gettext("با یک کد تخفیف فعال، فروش این پلن ممکن است ضرر بدهد."),
                "tone": "attention",
                "label": gettext("مشاهده‌ی اثر کدها"),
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
    alerts = (
        SupplierAlert.objects.filter(plan=plan)
        .select_related("supplier")
        .defer("supplier__items", "supplier__avatar_data")
        .order_by("-created_at")[:HISTORY_ENTRIES]
    )
    events: list[dict[str, Any]] = [
        {
            "at": entry.action_time,
            "who": panel_name(entry.user),
            "lines": _audit_lines(entry),
        }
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
    plan: Plan,
    estimate: int | None,
    submitted: dict[str, str] | None,
    *,
    counted_cost: int | None,
) -> dict[str, Any]:
    """What the price form shows: what was just sent, else today's cost and the current prices.

    ``counted_cost`` is the one the approval weighs a price against. It can be higher than
    ``estimate``, the cost of the supplier the form is based on.
    """
    promo = str(int(plan.promo_price)) if plan.promo_price is not None else ""
    if submitted is None:
        return {
            "cost": str(estimate if estimate is not None else int(plan.cost_price)),
            "sale": str(int(plan.sale_price)),
            "promo_action": "keep",
            "promo": promo,
            "shown_promo": promo,
            "confirm_loss": False,
            "cost_is_below_estimate": (
                estimate is not None and counted_cost is not None and estimate < counted_cost
            ),
        }
    try:
        typed_cost = supplier_watch.parse_toman_amount(submitted["new_cost_price"])
    except supplier_watch.ApprovalValidationError:
        typed_cost = None
    return {
        "cost": submitted["new_cost_price"],
        "sale": submitted["new_sale_price"],
        "promo_action": submitted["promo_action"],
        "promo": submitted["new_promo_price"],
        "shown_promo": promo,
        "confirm_loss": submitted["confirm_loss"] == "on",
        # A price under the estimate is no loss to somebody who buys for less than it.
        "cost_is_below_estimate": (
            typed_cost is not None and counted_cost is not None and typed_cost < counted_cost
        ),
    }


def _price_wait(
    cards: Sequence[dict[str, Any]],
    strict: supplier_watch.PlanSupplySummary,
    settings_row: SupplierSettings,
    *,
    has_form: bool,
) -> dict[str, Any] | None:
    """Why no price can be saved from a supplier that is ready in every other way.

    Its list passes for up to date on every page, but a price is money: that needs a list
    younger than the approval's own limit, which this says together with the refresh. Where a
    backup's form stands under it, only the main supplier's wait is worth a word: it is why
    the form counts with the backup.
    """
    waiting = next(
        (
            card
            for card, ev in zip(cards, strict.link_evals, strict=True)
            if ev.reasons == ("catalog_stale",)
        ),
        None,
    )
    if waiting is None or (strict.primary_eval is not None and strict.primary_eval.usable):
        return None
    if has_form and not waiting["is_primary"]:
        return None
    limit = supplier_watch.watch_stale_after(settings_row.watch_interval_minutes)
    minutes = formatting.to_panel_digits(int(limit.total_seconds() // 60))
    text = (
        gettext(
            "فهرست تأمین‌کننده‌ی اصلی بیش از %(minutes)s دقیقه پیش گرفته شده است، پس قیمت تأمین "
            "زیر از تأمین‌کننده‌ی جایگزین است."
        )
        if has_form
        else gettext(
            "برای ثبت قیمت، فهرست تأمین‌کننده باید کمتر از %(minutes)s دقیقه پیش گرفته شده باشد."
        )
    )
    wait: dict[str, Any] = {
        "text": text % {"minutes": minutes},
        "fetched_at": waiting["eval"].reading.fetched_at,
        "supplier": waiting["supplier"],
    }
    if waiting["refresh_url"]:
        wait |= _refresh_step(waiting)
    return wait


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
    usdt_rate = _saved_rate(settings_row)
    links = list(
        PlanSupplierLink.objects.select_related(
            "supplier_item", "supplier_item__supplier", "verified_by"
        )
        .defer("supplier_item__supplier__items", "supplier_item__supplier__avatar_data")
        .filter(plan_id=plan.pk)
        .order_by("priority", "id")
    )
    for link in links:
        link.plan = plan
    supply = supplier_watch.evaluate_plan_supply(plan, links, now=now)
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        supply.margin_driving_eval,
        usdt_rate_toman=usdt_rate,
        at=now,
        active_codes=_live_discount_codes(now),
    )

    # A price is approved from a supplier that can deliver now: the main one, else a backup.
    # The approval has a stricter limit on the age of a list than the pages, so it is asked here.
    strict = supplier_watch.evaluate_plan_supply(
        plan, links, watch_interval_minutes=settings_row.watch_interval_minutes, now=now
    )
    eligible_links: list[supplier_watch.LinkUsability] = []
    if strict.primary_eval is not None and strict.primary_eval.usable:
        eligible_links = [strict.primary_eval]
    elif strict.ready_backups:
        eligible_links = list(strict.ready_backups)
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
    counted = supplier_watch.highest_counted_cost(
        chosen_eval, strict, supply, usdt_rate_toman=usdt_rate
    )

    base_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk})
    # One step back is enough: an address inside an address inside an address grows unreadable.
    return_to = with_return_to(read_return_to(request), "")
    plan_url = with_return_to(base_url, return_to)
    back_url = return_to or reverse("admin:catalog_product_supplier_watch")
    offers_url = with_return_to(
        f"{reverse('admin:catalog_product_supplier_offers')}?{urlencode({'plan': plan.pk})}",
        plan_url,
    )
    product_change = reverse("admin:catalog_product_change", args=[plan.product_id])
    active_jobs = supplier_admin._active_jobs_by_supplier() if links else {}
    drifted = [ev.link for ev in supply.link_evals if ev.verification_status == "promise_drifted"]
    changes = promise_changes(drifted)
    link_cards = [
        _link_card(
            ev,
            position,
            len(supply.link_evals),
            usdt_rate=usdt_rate,
            just_linked_id=just_linked_id,
            active_job=active_jobs.get(ev.supplier.pk),
            changed_fields=changes.get(ev.link.pk, ()),
            plan_url=plan_url,
        )
        for position, ev in enumerate(supply.link_evals)
    ]
    decisions = _plan_decisions(
        plan,
        supply,
        margin,
        link_cards,
        usdt_rate=usdt_rate,
        settings_row=settings_row,
        offers_url=offers_url,
    )
    price_wait = _price_wait(link_cards, strict, settings_row, has_form=approval_token is not None)
    state = supplier_watch.plan_state(supply)
    return {
        **admin_instance.admin_site.each_context(request),
        # The last crumb: the ones before it already say «تأمین و سود پلن‌ها».
        "title": supplier_offers_admin.plan_name(plan),
        "opts": Product._meta,
        "plan": plan,
        "product": plan.product,
        "back_url": back_url,
        "back_label": gettext("بازگشت به %(place)s") % {"place": place_name(back_url)},
        "return_to": return_to,
        "return_param": RETURN_PARAM,
        "plan_url": plan_url,
        "product_url": with_return_to(product_change, plan_url),
        "delivery_url": f"{with_return_to(product_change, plan_url)}#section-delivery",
        "plan_edit_url": with_return_to(
            reverse("admin:catalog_plan_change", args=[plan.pk]), plan_url
        ),
        "plan_history_url": reverse("admin:catalog_plan_history", args=[plan.pk]),
        "offers_url": offers_url,
        **supplier_offers_admin.rate_context(usdt_rate, next_url=plan_url, request=request),
        "supply": supply,
        "supply_label": state.label,
        "supply_tone": state.tone,
        "margin": margin,
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate, now=now),
        "promo_price_display": (
            formatting.panel_toman(plan.promo_price) if plan.promo_price is not None else ""
        ),
        "stock_display": (
            gettext("نامحدود")
            if plan.stock_quantity is None
            else gettext("%(count)s عدد")
            % {"count": formatting.to_panel_digits(plan.stock_quantity)}
        ),
        "decisions": decisions,
        "price_wait": price_wait,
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
        "price_form": _price_form(
            plan,
            approval_estimate,
            submitted_form,
            counted_cost=counted[1] if counted is not None else None,
        ),
        # A loss is confirmed only where one is possible: today, or in what was just sent.
        "asks_loss": submitted_form is not None
        or margin.margin_state == PlanWatchState.MarginState.BELOW_COST_PRE_CODE,
        "code_risk": _has_code_risk(margin),
        "history": _plan_history(plan),
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
        **supplier_admin.refresh_program(request),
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
    selected_link_id = supplier_offers_admin.digits_id(request.GET.get("ref_link"))
    just_linked_id = supplier_offers_admin.digits_id(request.GET.get("linked"))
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
        # A refused price leaves this address in the bar; opened again it is the plan's page.
        return supplier_admin._private(
            redirect("admin:catalog_product_supplier_watch_plan", plan_id=plan_id)
        )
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
    selected_link_id = supplier_offers_admin.digits_id(request.POST.get("ref_link_id"))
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
                gettext("قیمت را بدون اعشار و بزرگ‌تر از صفر وارد کنید."),
            )
        shown_promo = request.POST.get("promo_shown", "")
        if promo_action == "keep" and shown_promo and raw_promo.strip() not in {"", shown_promo}:
            # Saying «saved» here would leave the old discount on the site without a word.
            raise supplier_watch.ApprovalValidationError(
                "promo_not_chosen",
                gettext(
                    "برای ثبت قیمت تخفیفی جدید، گزینه‌ی «تغییر قیمت تخفیفی» را انتخاب کنید. "
                    "هیچ قیمتی ثبت نشد."
                ),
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
            render(request, "admin/catalog/supplier_watch_plan.html", context, status=400)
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
    link_id: int | None = None,
) -> HttpResponse:
    """Answer where the operator is: the offer they are linking, else the plan's page.

    ``link_id`` is the supplier the action was about. The plan's page opens at its card, or at
    the head of the suppliers when the action removed it.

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
                item.pk,
                list_url=next_url,
                plan=plan,
                linked=linked,
                return_to="" if next_url else read_return_to(request),
            )
    if error:
        messages.error(request, error)
    else:
        messages.success(request, notice)
    if not next_url and plan_id is not None:
        next_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_id})
        if linked is not None:
            next_url = f"{next_url}?{urlencode({'linked': linked})}#link-{linked}"
        elif (
            link_id is not None
            and PlanSupplierLink.objects.filter(pk=link_id, plan_id=plan_id).exists()
        ):
            next_url = f"{next_url}#link-{link_id}"
        else:
            next_url = f"{next_url}#plan-suppliers"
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
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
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
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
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
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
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
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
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
        messages.success(request, gettext("هشدار دوباره به تلگرام فرستاده می‌شود."))
    return supplier_admin._private(redirect(next_url))
