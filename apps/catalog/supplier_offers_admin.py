"""The offers list and one offer's panel, where an offer is linked to a shop plan.

Every filter is an ordinary address, so the list works without JavaScript and a link
back to it keeps its search, page and row. `static/js/supply-offers.js` fetches the same
addresses with the ``X-Panel-Fragment`` header and swaps the parts that changed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import plan_matching, supplier_admin, supplier_feed, supplier_watch
from apps.catalog.models import Plan, PlanSupplierLink, SupplierItem, SupplierSnapshot
from apps.core import formatting
from apps.core.admin_return import place_name
from apps.core.panel_links import RETURN_PARAM, read_return_to, safe_panel_path, with_return_to

PAGE_SIZE = 60
FRAGMENT_HEADER = "X-Panel-Fragment"

LINK_FILTER_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("all", _("همه‌ی پیشنهادها")),
    ("unlinked", _("وصل‌نشده به پلن")),
    ("linked", _("وصل به پلن")),
)
# The filters behind «فیلترهای بیشتر», in the order they are shown.
EXTRA_FILTERS = ("stock", "warranty", "type", "linked", "currency", "min_usd", "max_usd", "fresh")

# In a row the word «گارانتی» is part of the value, since no heading stands above it.
WARRANTY_SHORT_LABELS: dict[str, Any] = {
    "days_28_plus": _("گارانتی ۲۸ روز و بیشتر"),
    "full_term": _("گارانتی تمام دوره"),
    "days_8_27": _("گارانتی ۸ تا ۲۷ روز"),
    "short": _("گارانتی کمتر از ۸ روز"),
    "conditional": _("گارانتی مشروط"),
    "none": _("بدون گارانتی"),
    "unknown": _("گارانتی نامشخص"),
}

VERIFICATION_LABELS: dict[str, tuple[Any, str]] = {
    "verified": (_("تأییدشده"), "done"),
    "unverified": (_("در انتظار تأیید"), "attention"),
    "offer_drifted": (_("مشخصات پیشنهاد تغییر کرده"), "attention"),
    "promise_drifted": (_("شرایط پلن تغییر کرده"), "attention"),
}


@dataclass
class OfferFilters:
    """What the address asks for, cleaned, and how each part is written back to it."""

    values: dict[str, str]
    defaults: dict[str, str]
    suppliers: list[str] = field(default_factory=list)
    min_usd: Decimal | None = None
    max_usd: Decimal | None = None
    errors: dict[str, str] = field(default_factory=dict)
    plan: Plan | None = None
    # The product form or the list this plan's supplier is being chosen for.
    return_to: str = ""

    def params(self, *, without: str = "", supplier: str = "") -> list[tuple[str, str]]:
        """The address's query, leaving one filter or one supplier out."""
        pairs = [("plan", str(self.plan.pk))] if self.plan is not None else []
        if self.return_to:
            pairs.append((RETURN_PARAM, self.return_to))
        pairs += [("supplier", key) for key in self.suppliers if key != supplier]
        for key, value in self.values.items():
            if key == without:
                # A plan brings its own search, so clearing it has to be written down.
                if key == "q" and self.plan is not None:
                    pairs.append(("q", ""))
                continue
            if value != self.defaults.get(key, "") or (key == "q" and self.plan is not None):
                pairs.append((key, value))
        return pairs

    @property
    def active_extras(self) -> int:
        return sum(self.values.get(k, "") != self.defaults.get(k, "") for k in EXTRA_FILTERS)

    @property
    def narrowed(self) -> bool:
        return bool(self.suppliers) or any(
            value != self.defaults.get(key, "")
            for key, value in self.values.items()
            if key != "sort"
        )


def wants_fragment(request: HttpRequest) -> bool:
    return request.headers.get(FRAGMENT_HEADER, "") == "1"


def fragment(request: HttpRequest, template: str, context: dict[str, Any]) -> HttpResponse:
    response = render(request, template, context)
    # The script swaps only what says it is a fragment: a login page never lands in a row.
    response[FRAGMENT_HEADER] = "1"
    return supplier_admin._private(response)


def digits_id(raw: str | None) -> int | None:
    value = (raw or "").strip()
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else None


def plan_name(plan: Plan) -> str:
    """The plan in a sentence. Its Latin name is isolated, so the quotes around it stay put."""
    return gettext("%(product)s، %(plan)s") % {
        "product": f"\u2068{plan.product.name}\u2069",
        "plan": plan.title,
    }


def _url(base: str, params: list[tuple[str, str]]) -> str:
    return f"{base}?{urlencode(params)}" if params else base


def _read_price_bound(raw: str) -> tuple[Decimal | None, str, str]:
    """The bound, what the field shows, and what is wrong with it."""
    cleaned = supplier_feed.sanitize_query_text(raw, max_len=32)
    try:
        bound = supplier_feed.parse_usd_bound(cleaned)
    except ValidationError as exc:
        return None, cleaned, " ".join(exc.messages)
    return bound, supplier_feed._trim_decimal_str(bound) if bound is not None else "", ""


def _currency_options() -> list[tuple[str, Any]]:
    codes = sorted(
        {
            str(code).strip().upper()
            for code in SupplierItem.objects.filter(is_active=True)
            .exclude(price_currency="")
            .order_by("price_currency")
            .values_list("price_currency", flat=True)
            .distinct()
        }
    )
    options: list[tuple[str, Any]] = [("all", _("همه‌ی واحدهای پول"))]
    if any(code in supplier_feed.USD_EQUIVALENT_CURRENCIES for code in codes):
        options.append(("usd_group", _("دلار و تتر (USD / USDT)")))
    return [*options, *((code, code) for code in codes)]


def _type_options(supplier_key: str = "") -> list[tuple[str, Any]]:
    items = SupplierItem.objects.filter(is_active=True).exclude(product_type="")
    if supplier_key:
        items = items.filter(supplier__key=supplier_key)
    types = sorted(
        {
            str(value)
            for value in items.order_by("product_type")
            .values_list("product_type", flat=True)
            .distinct()
        }
    )
    return [
        ("all", _("همه‌ی نوع‌ها")),
        *((key, str(supplier_feed.PRODUCT_TYPE_LABELS.get(key, key))) for key in types),
    ]


def _warranty_options() -> list[tuple[str, Any]]:
    return [
        ("all", _("همه‌ی وضعیت‌های گارانتی")),
        *(
            (key, _("۲۸ روز و بیشتر (شامل مشروط‌ها)") if key == "days_28_plus" else label)
            for key, label in supplier_feed.WARRANTY_BUCKETS
        ),
    ]


def read_offer_filters(
    request: HttpRequest,
    *,
    default_sort: str,
    known_suppliers: set[str] | None = None,
    currencies: list[tuple[str, Any]] | None = None,
) -> OfferFilters:
    """The list's filters. A supplier's own page has no supplier or currency filter."""
    values = supplier_admin._read_filters(request, default_sort=default_sort)
    defaults = {**supplier_admin._FILTER_DEFAULTS, "sort": default_sort, "linked": "all"}
    linked = request.GET.get("linked", "all").strip()
    values["linked"] = linked if linked in dict(LINK_FILTER_OPTIONS) else "all"
    filters = OfferFilters(values=values, defaults=defaults)
    if known_suppliers is None:
        return filters

    filters.suppliers = [
        key for key in dict.fromkeys(request.GET.getlist("supplier")) if key in known_suppliers
    ]
    known_currencies = {key for key, _label in currencies or []}
    currency = request.GET.get("currency", "all").strip()
    if currency not in known_currencies:
        currency = currency.upper() if currency.upper() in known_currencies else "all"
    values["currency"] = currency
    filters.min_usd, values["min_usd"], low_error = _read_price_bound(
        request.GET.get("min_usd", "")
    )
    filters.max_usd, values["max_usd"], high_error = _read_price_bound(
        request.GET.get("max_usd", "")
    )
    if low_error:
        filters.errors["min_usd"] = low_error
    if high_error:
        filters.errors["max_usd"] = high_error
    values["fresh"] = "1" if request.GET.get("fresh", "").strip() == "1" else ""
    defaults.update({"currency": "all", "min_usd": "", "max_usd": "", "fresh": ""})

    plan_id = digits_id(request.GET.get("plan"))
    if plan_id is not None:
        filters.plan = Plan.objects.select_related("product").filter(pk=plan_id).first()
    if filters.plan is not None:
        filters.return_to = read_return_to(request)
        defaults["q"] = ""
        if "q" not in request.GET:
            values["q"] = plan_matching.default_offer_query(filters.plan.product)
    if not values["q"] and "sort" not in request.GET:
        # The cheapest of everything is a page of test items at one cent; what sells says more.
        values["sort"] = defaults["sort"] = "sold"
    return filters


def _chips(
    filters: OfferFilters,
    base_url: str,
    options: dict[str, list[tuple[str, Any]]],
    names: dict[str, str],
) -> list[dict[str, str]]:
    """The filters in use, each with the address that drops only it."""
    chips = [
        {"label": names[key], "href": _url(base_url, filters.params(supplier=key))}
        for key in filters.suppliers
    ]
    written = {
        "q": lambda value: gettext("جستجو: %(value)s") % {"value": value},
        "min_usd": lambda value: gettext("از %(value)s دلار") % {"value": value},
        "max_usd": lambda value: gettext("تا %(value)s دلار") % {"value": value},
        "fresh": lambda value: gettext("فقط موجود و به‌روز"),
    }
    for key, value in filters.values.items():
        if key == "sort" or value == filters.defaults.get(key, "") or key in filters.errors:
            continue
        label = (
            written[key](value)
            if key in written
            else str(dict(options.get(key, [])).get(value, value))
        )
        chips.append({"label": label, "href": _url(base_url, filters.params(without=key))})
    return chips


def links_by_offer(offer_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """The plans each offer on the page is linked to, in a fixed number of queries."""
    found: dict[int, list[dict[str, Any]]] = {}
    if not offer_ids:
        return found
    links = (
        PlanSupplierLink.objects.filter(supplier_item_id__in=offer_ids)
        .select_related("plan__product", "supplier_item")
        .prefetch_related("plan__product__specs", "plan__product__sections")
        .order_by("plan__product__name", "plan__sort_order", "id")
    )
    for link in links:
        state = verification_state(link)
        label, tone = VERIFICATION_LABELS[state]
        found.setdefault(link.supplier_item_id, []).append(
            {
                "plan_id": link.plan_id,
                "product_name": link.plan.product.name,
                "plan_title": link.plan.title,
                "state_label": str(label),
                "tone": tone,
                "needs_review": state != "verified",
            }
        )
    return found


def verification_state(link: PlanSupplierLink) -> str:
    if link.verified_at is None:
        return "unverified"
    if link.verified_offer_fingerprint != supplier_watch.compute_offer_fingerprint(
        link.supplier_item
    ):
        return "offer_drifted"
    if link.verified_promise_fingerprint != supplier_watch.compute_promise_fingerprint(link.plan):
        return "promise_drifted"
    return "verified"


def offer_url(
    offer_id: int, *, list_url: str = "", plan: Plan | None = None, linked: int | None = None
) -> str:
    base = reverse("admin:catalog_product_supplier_offer", kwargs={"item_id": offer_id})
    params = []
    if plan is not None:
        params.append(("plan", str(plan.pk)))
    if list_url:
        params.append(("next", list_url))
    if linked is not None:
        params.append(("linked", str(linked)))
    return _url(base, params)


def plan_offers_url(plan: Plan) -> str:
    """The offers list opened for one plan, where any of them is linked to it."""
    return _url(reverse("admin:catalog_product_supplier_offers"), [("plan", str(plan.pk))])


def _action_context(
    offer_id: int, links: list[dict[str, Any]], *, list_url: str, plan: Plan | None
) -> dict[str, Any]:
    linked_here = plan is not None and any(link["plan_id"] == plan.pk for link in links)
    if linked_here and plan is not None:
        # The row names one plan: the one being supplied, not the first by name.
        links = sorted(links, key=lambda link: link["plan_id"] != plan.pk)
    return {
        "links": links,
        "first_link": links[0] if links else None,
        "more_links": max(0, len(links) - 1),
        "more_links_display": formatting.to_panel_digits(max(0, len(links) - 1)),
        "linked_here": linked_here,
        "connects_directly": plan is not None and not linked_here,
        "url": offer_url(offer_id, list_url=list_url, plan=plan),
    }


def _section_groups(
    offers: list[dict[str, Any]], section_counts: dict[str, int]
) -> list[dict[str, Any]]:
    """Consecutive offers under their section's name, for a supplier's own page."""
    groups: list[dict[str, Any]] = []
    for offer in offers:
        if not groups or groups[-1]["key"] != offer["section_key"]:
            groups.append(
                {
                    "key": offer["section_key"],
                    "label": offer["section_label"],
                    "count": section_counts.get(offer["section_key"], 0),
                    "offers": [],
                }
            )
        groups[-1]["offers"].append(offer)
    return groups


def build_offer_list(
    request: HttpRequest,
    *,
    base_url: str,
    filters: OfferFilters,
    supplier: SupplierSnapshot | None = None,
    supplier_names: dict[str, str] | None = None,
    currencies: list[tuple[str, Any]] | None = None,
) -> dict[str, Any]:
    """The toolbar's choices and one page of offers, the same on both offer pages."""
    now = timezone.now()
    values = filters.values
    grouped = supplier is not None
    section_counts: dict[str, int] = {}
    if filters.errors:
        offers_qs: Any = SupplierItem.objects.none()
    else:
        offers_qs, section_counts = supplier_feed.query_supplier_items(
            supplier_keys=[supplier.key] if supplier is not None else filters.suppliers or None,
            section=values["section"],
            q=values["q"],
            stock=values["stock"],
            warranty=values["warranty"],
            product_type=values["type"],
            currency=values.get("currency", "all"),
            min_usd=filters.min_usd,
            max_usd=filters.max_usd,
            fresh_only=values.get("fresh") == "1",
            linked=values["linked"],
            sort=values["sort"],
            group_by_section=grouped,
            now=now,
        )
    # The text is read on the offer's own panel, one offer at a time.
    page_obj = Paginator(offers_qs.defer("description", "search_text"), PAGE_SIZE).get_page(
        request.GET.get("page")
    )
    rows = list(page_obj.object_list)
    params = filters.params()
    page_base = _url(base_url, params)
    list_url = (
        _url(base_url, [*params, ("page", str(page_obj.number))])
        if page_obj.number > 1
        else page_base
    )
    rate = supplier_feed.get_shared_usdt_rate()
    links = links_by_offer([row.pk for row in rows])
    offers = []
    for row in rows:
        offer = decorate_offer(row, rate=rate, now=now, with_description=False)
        offer["row_url"] = f"{list_url}#offer-{row.pk}"
        offer["action"] = _action_context(
            row.pk, links.get(row.pk, []), list_url=list_url, plan=filters.plan
        )
        if filters.plan is not None:
            offer.update(plan_margin(filters.plan, offer["estimated_toman"]))
        offers.append(offer)

    section_options = [
        ("all", _("همه"), sum(section_counts.values())),
        *(
            (key, label, section_counts.get(key, 0))
            for key, label in supplier_feed.SECTION_LABELS.items()
            if section_counts.get(key, 0) or values["section"] == key
        ),
    ]
    options: dict[str, list[tuple[str, Any]]] = {
        "stock": list(supplier_admin.STOCK_FILTER_OPTIONS),
        "warranty": _warranty_options(),
        "type": _type_options(supplier.key if supplier is not None else ""),
        "linked": list(LINK_FILTER_OPTIONS),
        "sort": list(
            supplier_admin.SORT_OPTIONS
            if supplier is not None
            else supplier_admin.OFFER_SORT_OPTIONS
        ),
        "currency": currencies or [],
        "section": [(key, label) for key, label, _count in section_options],
    }
    return {
        "base_url": base_url,
        "list_url": list_url,
        "page_base": f"{page_base}{'&' if params else '?'}page=",
        "clear_url": (
            with_return_to(
                _url(base_url, [("plan", str(filters.plan.pk)), ("q", "")]), filters.return_to
            )
            if filters.plan is not None
            else base_url
        ),
        "filters": values,
        "options": options,
        "section_options": section_options,
        "extra_count": filters.active_extras,
        "chips": _chips(filters, base_url, options, supplier_names or {}),
        "errors": filters.errors,
        "narrowed": filters.narrowed,
        "offers": offers,
        "groups": _section_groups(offers, section_counts) if grouped else [],
        "page_obj": page_obj,
        "matched_count": page_obj.paginator.count,
        "shows_supplier": supplier is None,
        "plan": filters.plan,
        "return_to": filters.return_to,
    }


def plan_margin(plan: Plan, cost_toman: int | None) -> dict[str, int]:
    """What the plan's present price leaves over this cost, or nothing without a cost."""
    if cost_toman is None:
        return {}
    margin = int(plan.effective_price) - int(cost_toman)
    return {"margin": margin, "loss": max(0, -margin)}


def missing_cost_note(offer: dict[str, Any]) -> str:
    """Why an offer shows no toman cost and no profit, said once above its plans."""
    if offer["estimated_toman"] is not None:
        return ""
    if not offer["usd_equivalent_price"]:
        return gettext(
            "قیمت این پیشنهاد به دلار یا تتر نیست، پس هزینه‌ی تومانی و سود آن حساب نمی‌شود."
        )
    return gettext("برای دیدن هزینه‌ی تومانی و سود، نرخ تتر را ثبت کنید.")


def decorate_offer(
    item: SupplierItem, *, rate: int | None, now: Any, with_description: bool
) -> dict[str, Any]:
    offer = supplier_admin._decorate_item(
        supplier_feed.serialize_supplier_item(
            item, rate_toman=rate, now=now, with_description=with_description
        )
    )
    offer["warranty_short"] = str(
        WARRANTY_SHORT_LABELS.get(offer["warranty_bucket"], WARRANTY_SHORT_LABELS["unknown"])
    )
    # Facts in the row's second line; the panel under it has the rest. A length is often the
    # supplier's own Latin words, isolated so that «1 use» does not read «use 1».
    length = offer["duration_label"]
    offer["facts"] = [
        fact
        for fact in (
            offer["section_label"],
            offer["product_type_label"],
            f"\u2068{length}\u2069" if length else "",
        )
        if fact
    ]
    offer["is_listed"] = item.is_active
    return offer


def plan_bar(plan: Plan | None, *, list_url: str = "") -> dict[str, Any] | None:
    """The plan being given a supplier, and the next one that has none.

    The list's own address says which page asked for the supplier, so the bar leads back
    there from the list and from one offer alike.
    """
    if plan is None:
        return None
    asked_from = safe_panel_path(dict(parse_qsl(urlsplit(list_url).query)).get(RETURN_PARAM))
    product_url = reverse("admin:catalog_product_change", args=[plan.product_id])
    following = plan_matching.next_plan_without_supplier(plan)
    links = list(
        plan.supplier_links.select_related("supplier_item__supplier").order_by("priority", "id")
    )
    return {
        "plan": plan,
        "product": plan.product,
        "suppliers": [link.supplier_item.supplier.label for link in links],
        "next_plan": following,
        "next_url": with_return_to(plan_offers_url(following), asked_from) if following else "",
        "remaining": plan_matching.plans_without_supplier().exclude(pk=plan.pk).count(),
        "done_url": asked_from or reverse("admin:catalog_product_supplier_offers"),
        "done_label": (
            gettext("بازگشت به %(place)s") % {"place": place_name(asked_from)}
            if asked_from
            else gettext("پایان انتخاب")
        ),
        "review_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
        # Not beside «بازگشت به محصول»: that is the same page.
        "product_url": (
            ""
            if urlsplit(asked_from).path == product_url
            else with_return_to(product_url, list_url)
        ),
    }


def supplier_offers_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    """Every supplier's offers in one list, each ready to be linked to a plan."""
    supplier_admin._require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    supplier_feed.reconcile_legacy_rate_if_needed()
    supplier_feed.reconcile_legacy_snapshots_if_needed()

    now = timezone.now()
    suppliers = list(
        SupplierSnapshot.objects.only(
            "id", "key", "display_name", "handle", "fetched_at", "last_error_code", "sort_order"
        ).order_by("sort_order", "id")
    )
    names = {supplier.key: supplier.label for supplier in suppliers}
    currencies = _currency_options()
    filters = read_offer_filters(
        request,
        default_sort="cheapest_available",
        known_suppliers=set(names),
        currencies=currencies,
    )
    base_url = reverse("admin:catalog_product_supplier_offers")
    listing = build_offer_list(
        request,
        base_url=base_url,
        filters=filters,
        supplier_names=names,
        currencies=currencies,
    )
    listing["plan_bar"] = plan_bar(filters.plan, list_url=listing["list_url"])
    if wants_fragment(request):
        return fragment(request, "admin/catalog/_offer_list_fragment.html", listing)

    listing["selected_count"] = len(filters.suppliers)
    listing["supplier_choices"] = [
        {
            "key": supplier.key,
            "label": supplier.label,
            "search_blob": supplier_feed.fold_for_match(
                f"{supplier.label} {supplier.key} {supplier.handle}"
            ),
            "selected": supplier.key in filters.suppliers,
        }
        for supplier in suppliers
    ]
    active_jobs = supplier_admin._active_jobs_by_supplier()
    status_url, batch_summary = supplier_admin._status_url_and_batch(request)
    running = bool(active_jobs) or bool(
        batch_summary and batch_summary["queued"] + batch_summary["running"] > 0
    )
    rate = supplier_feed.get_shared_usdt_rate()
    fresh_count = sum(
        supplier_feed.supplier_freshness_state(supplier, now=now) == "fresh"
        for supplier in suppliers
    )
    context = {
        **admin_instance.admin_site.each_context(request),
        "opts": admin_instance.opts,
        "title": _("پیشنهادها و اتصال به پلن"),
        **listing,
        "total_items": SupplierItem.objects.filter(is_active=True).count(),
        "supplier_count": len(suppliers),
        "stale_count": len(suppliers) - fresh_count,
        "refresh_all_url": reverse("admin:catalog_product_supplier_refresh_all"),
        "configured_count": len(supplier_feed.list_configured_keys()),
        "has_active_jobs": running,
        "status_url": status_url,
        "batch_summary": batch_summary,
        **rate_context(rate, next_url=listing["list_url"]),
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
    }
    return supplier_admin._private(render(request, "admin/catalog/supplier_offers.html", context))


def rate_context(rate: int | None, *, next_url: str) -> dict[str, Any]:
    """What the small rate control needs on every supply page."""
    return {
        "saved_rate": rate,
        "rate_url": reverse("admin:catalog_product_supplier_rate"),
        "rate_next": next_url,
        "rate_input_value": (
            formatting.panel_toman(rate, with_unit=False) if rate is not None else ""
        ),
    }


def _link_cards(
    item: SupplierItem,
    *,
    cost_toman: int | None,
    list_url: str,
    here_url: str,
    plan: Plan | None,
    just_linked: int | None,
) -> list[dict[str, Any]]:
    """Every plan of this offer. The one being worked on comes first and is the only one
    with its comparison open: four open tables are a page nobody reads."""
    links = sorted(
        PlanSupplierLink.objects.filter(supplier_item=item)
        .select_related("plan__product")
        .prefetch_related("plan__product__specs", "plan__product__sections"),
        key=lambda link: (
            link.pk != just_linked,
            plan is None or link.plan_id != plan.pk,
            -link.pk,
        ),
    )
    row_url = f"{list_url}#offer-{item.pk}" if list_url else here_url
    cards: list[dict[str, Any]] = []
    for link in links:
        link.supplier_item = item
        state = verification_state(link)
        label, tone = VERIFICATION_LABELS[state]
        comparison = supplier_watch.compare_plan_and_offer(link.plan, item)
        product_url = reverse("admin:catalog_product_change", args=[link.plan.product_id])
        review_url = reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": link.plan_id}
        )
        cards.append(
            {
                "link": link,
                "plan": link.plan,
                "product": link.plan.product,
                "is_primary": link.priority == 1,
                "is_first": not cards,
                "verified": state == "verified",
                "price": link.plan.effective_price,
                **plan_margin(link.plan, cost_toman),
                "state_label": str(label),
                "tone": tone,
                "rows": comparison.rows,
                "problems": [message for _code, message in comparison.hard_issues],
                "warnings": [message for _code, message in comparison.warnings],
                "offer_fingerprint": supplier_watch.compute_offer_fingerprint(item),
                "promise_fingerprint": supplier_watch.compute_promise_fingerprint(link.plan),
                "product_url": with_return_to(product_url, row_url),
                "review_url": with_return_to(review_url, row_url),
                # Another offer for the same plan, unless its list is already on screen.
                "others_url": (
                    ""
                    if plan is not None and plan.pk == link.plan_id
                    else plan_offers_url(link.plan)
                ),
                "primary_url": reverse(
                    "admin:catalog_product_supplier_watch_link_primary", kwargs={"link_id": link.pk}
                ),
                "verify_url": reverse(
                    "admin:catalog_product_supplier_watch_link_verify", kwargs={"link_id": link.pk}
                ),
                "remove_url": reverse(
                    "admin:catalog_product_supplier_watch_link_remove", kwargs={"link_id": link.pk}
                ),
            }
        )
    return cards


def render_offer(
    request: HttpRequest,
    item: SupplierItem,
    *,
    admin_instance: Any,
    list_url: str = "",
    plan: Plan | None = None,
    just_linked: int | None = None,
    notice: str = "",
    error: str = "",
) -> HttpResponse:
    """One offer with its plans: a row's panel for the script, or a page of its own."""
    now = timezone.now()
    here_url = offer_url(item.pk, list_url=list_url, plan=plan)
    rate = supplier_feed.get_shared_usdt_rate()
    offer = decorate_offer(item, rate=rate, now=now, with_description=True)
    cards = _link_cards(
        item,
        cost_toman=offer["estimated_toman"],
        list_url=list_url,
        here_url=here_url,
        plan=plan,
        just_linked=just_linked,
    )
    action = _action_context(
        item.pk, links_by_offer([item.pk]).get(item.pk, []), list_url=list_url, plan=plan
    )
    query = supplier_feed.clamp_search_query(request.GET.get("plan_q", ""))
    asked = request.GET.get("add") == "1" or bool(query)
    # With a plan in hand the answer is one button; the search stays one press away.
    offers_plan = item.is_active and action["connects_directly"] and not asked
    choosing = item.is_active and (asked or (not cards and not offers_plan))
    base = reverse("admin:catalog_product_supplier_offers")
    context: dict[str, Any] = {
        "offer": offer,
        "item": item,
        "cards": cards,
        "choosing": choosing,
        "offers_plan": offers_plan,
        "plan_q": query,
        "choices": (
            plan_matching.product_choices(
                item, query=query, linked_plan_ids={card["plan"].pk for card in cards}
            )
            if choosing
            else []
        ),
        "plan_bar": plan_bar(plan, list_url=list_url),
        "cost_note": missing_cost_note(offer) if cards or offers_plan else "",
        "here_url": here_url,
        "add_url": f"{here_url}{'&' if '?' in here_url else '?'}add=1",
        "list_url": list_url or base,
        "add_product_url": with_return_to(
            reverse("admin:catalog_product_add"),
            f"{list_url}#offer-{item.pk}" if list_url else here_url,
        ),
        "link_create_url": reverse("admin:catalog_product_supplier_watch_link_create"),
        "action": action,
        "notice": notice,
        "error": error,
    }
    if wants_fragment(request):
        return fragment(request, "admin/catalog/_offer_panel.html", context)
    return supplier_admin._private(
        render(
            request,
            "admin/catalog/supplier_offer.html",
            {
                **admin_instance.admin_site.each_context(request),
                "opts": admin_instance.opts,
                "title": _("پیشنهاد تأمین‌کننده"),
                "subtitle": item.name,
                **context,
                "supplier_i18n": supplier_admin._rate_i18n_payload(),
            },
        )
    )


def offer_queryset() -> Any:
    return SupplierItem.objects.select_related("supplier").defer(
        *supplier_feed._DEFERRED_SUPPLIER_COLS_FOR_ITEMS
    )


def supplier_offer_view(admin_instance: Any, request: HttpRequest, *, item_id: int) -> HttpResponse:
    """One offer: its text, the plans it supplies, and the search that adds another."""
    supplier_admin._require_owner(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    item = offer_queryset().filter(pk=item_id).first()
    if item is None:
        raise Http404
    plan_id = digits_id(request.GET.get("plan"))
    return render_offer(
        request,
        item,
        admin_instance=admin_instance,
        list_url=supplier_admin._safe_return_url(request.GET.get("next", ""), fallback=""),
        plan=(
            Plan.objects.select_related("product").filter(pk=plan_id).first()
            if plan_id is not None
            else None
        ),
        just_linked=digits_id(request.GET.get("linked")),
    )
