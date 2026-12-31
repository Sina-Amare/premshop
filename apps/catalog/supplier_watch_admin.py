"""Owner-only Unfold panel views for supplier Watch Overview and Plan Review."""

from __future__ import annotations

import json
from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, IntegerField, Max, Q, Subquery, Value, When
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed, QueryDict
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog import (
    form_layout,
    plan_matching,
    pricing,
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
from apps.catalog.terms_fields import HandOfferForm, LinkTermsForm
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


def _supply_of(
    plan: Plan, links: Sequence[PlanSupplierLink], *, usdt_rate: int | None, now: Any
) -> supplier_watch.PlanSupplySummary:
    """A plan's supply as the shop has settled it, with its accepted loss."""
    return supplier_watch.evaluate_plan_supply(
        plan,
        links,
        usdt_rate_toman=usdt_rate,
        state=getattr(plan, "watch_state", None),
        now=now,
    )


def _supplier_in_use(
    supply: supplier_watch.PlanSupplySummary,
) -> supplier_watch.LinkUsability | None:
    """The supplier the plan is sold from now. Nobody while the sale is stopped or undecided."""
    return supply.current_eval if supply.is_decided and not supply.is_stopped else None


def summarize_plan_links_light(
    plan: Plan, links: Sequence[PlanSupplierLink], *, now: Any | None = None
) -> dict[str, Any]:
    """Who supplies a plan and in what state, for a cell of the product and the plan lists."""
    usdt_rate = supplier_watch.usdt_rate_of(watch_settings_from_obj(plan)) if links else None
    supply = _supply_of(plan, links, usdt_rate=usdt_rate, now=now or timezone.now())
    state = supplier_watch.plan_state(supply)
    shown = supply.current_eval or supply.primary_eval
    return {
        "has_links": bool(links),
        # The one the cost beside it comes from, else the main one.
        "supplier_label": shown.supplier.label if shown else "",
        "backup_count": max(0, len(supply.link_evals) - 1),
        "status_label": str(state.label),
        "status_tone": state.tone,
        "plan_watch_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
    }


def _toman(value: Any) -> str:
    return formatting.panel_toman(value) if value is not None else ""


def _share_of_price(amount: int, price: Any) -> str:
    """Profit or loss as a share of what the customer pays now, or nothing to show."""
    if int(price) <= 0:
        return ""
    share = round(abs(amount) * 100 / int(price))
    return formatting.panel_percent(share)


def _known_cost(plan: Plan, supply: supplier_watch.PlanSupplySummary) -> int | None:
    """What one unit costs now. The operator's own figure as long as no supplier gives one, and
    nothing where the supplier in use has a price that cannot be counted in toman."""
    # With a least profit, the price of one that has none is not taken (`_follow`).
    is_own = plan.min_profit is not None and supply.has_none
    if supply.current_eval is not None and not is_own:
        return supply.cost
    return int(plan.cost_price)


def plan_money(
    plan: Plan,
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
    *,
    usdt_rate: int | None,
) -> dict[str, Any]:
    """Cost and profit as every page shows them, and why there is none where there is none."""
    profit, ev = margin.margin_toman, supply.current_eval
    return {
        # The plan's last cost beside a quote it was not counted from would read as its price.
        "cost_display": (
            formatting.panel_toman(margin.estimated_cost)
            if margin.estimated_cost is not None
            else gettext("حساب نشده")
        ),
        "cost_supplier": ev.supplier.label if ev is not None else "",
        "cost_quote": _quote_display(ev.item) if ev is not None else "",
        "margin_display": _toman(abs(profit)) if profit is not None else "",
        "margin_is_loss": profit is not None and profit < 0,
        "margin_percent_display": (
            _share_of_price(profit, margin.pre_code_price) if profit is not None else ""
        ),
        "margin_note": _no_cost_reason(supply, usdt_rate),
    }


def _isolated(name: str) -> str:
    """A supplier's name inside our sentence: a Latin one would turn the order of words around."""
    return f"\u2068{name}\u2069"


def _dollars_display(item: SupplierItem) -> str:
    """What the offer asks, beside its cost in toman: nothing where it asks that very cost."""
    return "" if item.price_currency == supplier_feed.TOMAN else _quote_display(item)


def _lacks_rate(item: SupplierItem) -> bool:
    return (
        item.usd_equivalent_price is None
        and item.price_currency != supplier_feed.TOMAN
        and item.price_currency not in supplier_feed.USD_EQUIVALENT_CURRENCIES
    )


def _waits_for_rate(ev: supplier_watch.LinkUsability) -> bool:
    """An offer that could serve its plan, in a currency whose rate the operator has not typed."""
    return ev.usable and _lacks_rate(ev.item)


def _why_not_used(ev: supplier_watch.LinkUsability) -> str:
    """Why a plan is not sold from this supplier now, as a sentence that names it."""
    codes = set(ev.reasons)
    if codes & supplier_watch.MISMATCH_CODES:
        text = gettext("پیشنهاد %(supplier)s به این پلن نمی‌خورد.")
    elif "offer_inactive" in codes:
        text = gettext("%(supplier)s این پیشنهاد را از فهرستش حذف کرده است.")
    elif codes & supplier_watch.DIFFERENCE_CODES:
        text = gettext("پیشنهاد %(supplier)s با پلن فرق دارد و منتظر تأیید شماست.")
    elif "all_reserved" in codes:
        text = gettext("همه‌ی موجودی %(supplier)s برای سفارش‌های همین پلن کنار گذاشته شده است.")
    elif codes & supplier_watch.OUT_CODES:
        text = gettext("%(supplier)s موجودی ندارد.")
    elif "catalog_never_fetched" in codes:
        text = gettext("فهرست %(supplier)s هنوز دریافت نشده است.")
    elif codes:
        text = gettext("موجودی %(supplier)s مشخص نیست.")
    elif ev.reading.is_silent:
        text = gettext("%(supplier)s بیش از شش ساعت است جواب نمی‌دهد.")
    elif _lacks_rate(ev.item):
        text = gettext(
            "قیمت %(supplier)s به تومان حساب نمی‌شود، چون نرخ %(currency)s ثبت نشده است."
        )
    elif not ev.item.price_amount:
        text = gettext("قیمت %(supplier)s در فهرست خودش صفر است.")
    else:
        text = gettext("قیمت %(supplier)s از قیمتی که مشتری می‌پردازد بیشتر است.")
    return text % {
        "supplier": _isolated(ev.supplier.label),
        "currency": _isolated(ev.item.price_currency),
    }


def _renamed(plan: Plan, ev: supplier_watch.LinkUsability) -> str:
    """Says of an offer that it may have become another product, or nothing."""
    if not supplier_watch.may_be_another_product(ev.link, plan):
        return ""
    text = gettext("متن پیشنهاد %(supplier)s عوض شده و نام محصول شما در عنوانش نیست.")
    return text % {"supplier": _isolated(ev.supplier.label)}


def _no_cost_reason(supply: supplier_watch.PlanSupplySummary, usdt_rate: int | None) -> str:
    """Why the supplier in use gives no cost in toman, or nothing where it does."""
    ev = supply.current_eval
    if ev is None or supply.cost is not None:
        return ""
    if _lacks_rate(ev.item):
        return gettext("نرخ %(currency)s ثبت نشده است.") % {
            "currency": _isolated(ev.item.price_currency)
        }
    if usdt_rate is None:
        return gettext("نرخ تتر ثبت نشده است.")
    return gettext("قیمت این پیشنهاد در فهرست تأمین‌کننده صفر است.")


def _profit_words(profit: int) -> str:
    text = gettext("%(amount)s ضرر") if profit < 0 else gettext("%(amount)s سود")
    return text % {"amount": formatting.panel_toman(abs(profit))}


def outcome(plan_id: int, *, price_was: Decimal | None = None) -> tuple[str, str]:
    """How a plan is supplied now, as one line for the operator, with its tone ("done",
    "attention", "problem"). For the answer to an action: it reads what the action has saved.

    It names the supplier, so only the owner may be shown it (ADR-0014).
    """
    plan = Plan.objects.select_related("product", "watch_state").get(pk=plan_id)
    links = list(supplier_watch.plan_links([plan_id]))
    now = timezone.now()
    usdt_rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
    supply = _supply_of(plan, links, usdt_rate=usdt_rate, now=now)
    text, tone = _outcome_of(plan, supply, usdt_rate=usdt_rate, now=now)
    if plan.min_profit is not None:
        # What was just done may have raised it, and undoing that does not bring it down again.
        price = pricing.effective_price(plan, at=now)
        now_at = gettext("قیمت سایت %(price)s است.") % {"price": formatting.panel_toman(price)}
        if price_was is not None:
            now_at = gettext("قیمت سایت از %(old)s به %(new)s رسید.") % {
                "old": formatting.panel_toman(price_was),
                "new": formatting.panel_toman(price),
            }
        text = f"{text} {now_at}"
        if pricing.is_dearer_for_now(plan, price):
            text = f"{text} {passing_price_words()}"
    held = _held_back(plan) if links else ""
    if held:
        return f"{text} {held}", "problem" if tone == "problem" else "attention"
    return text, tone


def passing_price_words() -> str:
    return gettext("این قیمت موقتی است و با برگشتن پلن به تأمین‌کننده‌ی قبلی پایین می‌آید.")


def _held_back(plan: Plan) -> str:
    """What of the operator's own keeps a plan from being sold, whatever its suppliers have."""
    if not plan.is_available:
        return gettext("این پلن فروخته نمی‌شود، چون گزینه‌ی «در حال فروش» آن خاموش است.")
    if plan.stock_quantity == 0:
        return gettext("این پلن فروخته نمی‌شود، چون موجودی فروشگاه آن صفر است.")
    return ""


def _waiting_words(ev: supplier_watch.LinkUsability) -> str:
    """Why a plan is not sold though this supplier has it, and what the operator can do."""
    text = gettext("فروش این پلن متوقف است. «%(supplier)s» موجودی دارد، ولی منتظر تأیید شماست.")
    why = " ".join(message for _code, message in ev.comparison.differences)
    return f"{text % {'supplier': _isolated(ev.supplier.label)}} {why}"


def _outcome_of(
    plan: Plan, supply: supplier_watch.PlanSupplySummary, *, usdt_rate: int | None, now: Any
) -> tuple[str, str]:
    ev = supply.current_eval
    price = int(pricing.effective_price(plan, at=now))
    if supply.primary_eval is None:
        is_sold = plan.product.status == Product.Status.ACTIVE and not _held_back(plan)
        if not is_sold:
            text = gettext(
                "این پلن تأمین‌کننده ندارد. قیمت تأمین و موجودی آن را خودتان وارد می‌کنید."
            )
            return text, "attention"
        profit = price - int(plan.cost_price)
        text = gettext(
            "این پلن الان بدون تأمین‌کننده فروخته می‌شود و هر فروش %(profit)s دارد. قیمت تأمین و"
            " موجودی آن را خودتان وارد می‌کنید."
        )
        return text % {"profit": _profit_words(profit)}, "problem" if profit < 0 else "attention"
    if waiting := supply.waiting_eval:
        return _waiting_words(waiting), "problem"
    if supply.supply_state == supplier_watch.OUT_OF_STOCK:
        text = gettext("فروش این پلن متوقف است، چون الان هیچ تأمین‌کننده‌ای آن را ندارد.")
        if not _held_back(plan):
            back = gettext("با موجود شدن یکی از آن‌ها، فروش دوباره شروع می‌شود.")
            text = f"{text} {back}"
        return text, "problem"
    money = {
        "supplier": _isolated(ev.supplier.label) if ev is not None else "",
        "cost": _toman(supply.cost),
        "price": formatting.panel_toman(price),
        "profit": _profit_words(price - supply.cost) if supply.cost is not None else "",
    }
    if supply.supply_state == supplier_watch.STOPPED_FOR_LOSS:
        text = gettext(
            "%(supplier)s هر عدد را %(cost)s می‌دهد، ولی مشتری %(price)s می‌پردازد. "
            "برای جلوگیری از ضرر، فروش متوقف شد."
        )
        if supply.cost is None:
            money["cost"] = _toman(plan.cost_price)
            text = gettext(
                "آخرین قیمت تأمین این پلن %(cost)s است، ولی مشتری %(price)s "
                "می‌پردازد. برای جلوگیری از ضرر، فروش متوقف شد."
            )
            text = f"{_no_cost_reason(supply, usdt_rate)} {text}"
        return f"{text % money} {_to_sell_again(plan, price)}", "problem"
    if supply.supply_state == supplier_watch.UNDECIDED or ev is None:
        waiting = _undecided_eval(supply)
        why = _why_not_used(waiting)
        tone = "attention"
        is_stopped = plan.supplier_stock == 0
        if ev is not None:
            then = gettext("فعلاً موجودی پلن در سایت عوض نمی‌شود.")
            if is_stopped:
                then = gettext("فعلاً فروش پلن متوقف است.")
        elif supplier_watch.link_state(waiting).can_be_confirmed:
            then = gettext("تأییدش کنید تا قیمت تأمین و موجودی پلن از این پیشنهاد به‌روز شود.")
            if is_stopped:
                then = gettext("تأییدش کنید تا این پلن دوباره فروخته شود.")
        else:
            then, tone = gettext("برای این پلن پیشنهاد دیگری انتخاب کنید."), "problem"
        return f"{why} {then}", tone
    lines = []
    if supply.supply_state == supplier_watch.FROM_A_BACKUP:
        lines.append(_why_not_used(supply.preferred[0]))
    if ev.reading.is_silent:
        lines.append(_why_not_used(ev))
    if supply.cost is None:
        lines.append(_no_cost_reason(supply, usdt_rate))
        text = gettext("این پلن را از %(supplier)s می‌خرید، ولی سودش معلوم نیست.")
    elif supply.supply_state == supplier_watch.FROM_A_BACKUP:
        text = gettext(
            "فعلاً هر عدد را %(cost)s از %(supplier)s می‌خرید و هر فروش %(profit)s دارد."
        )
    else:
        text = gettext("هر عدد را %(cost)s از %(supplier)s می‌خرید و هر فروش %(profit)s دارد.")
    is_plain = not lines and supply.cost is not None and supply.cost <= price
    lines.append(text % money)
    if ev.item.is_by_hand:
        lines.append(gettext("قیمت و موجودی این تأمین‌کننده را خودتان نوشته‌اید."))
    return " ".join(lines), "done" if is_plain else "attention"


def _to_sell_again(plan: Plan, price: Decimal | int) -> str:
    """What starts a sale again that a loss has stopped. While a discount runs, a higher sale
    price would change nothing."""
    if price < plan.sale_price:
        return gettext(
            "تخفیف را اصلاح یا حذف کنید، یا اگر عمداً با ضرر می‌فروشید، در بخش «قیمت "
            "فروش پلن» تأییدش کنید."
        )
    return gettext(
        "قیمت فروش را بیشتر کنید، یا اگر عمداً با ضرر می‌فروشید، در بخش «قیمت فروش "
        "پلن» تأییدش کنید."
    )


def _undecided_eval(supply: supplier_watch.PlanSupplySummary) -> supplier_watch.LinkUsability:
    """The link that keeps a plan undecided: the one that fits and gives no count, else the one
    the operator can settle, else the first."""
    evals = supply.link_evals
    waiting = (ev for ev in evals if supplier_watch.link_state(ev).can_be_confirmed)
    return supply.current_eval or next(waiting, evals[0])


def build_plan_sourcing_panel(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    settings_row: SupplierSettings,
    now: Any | None = None,
) -> dict[str, Any]:
    """The suppliers of a plan in their order, with its cost and profit, for the product form and
    the plan form (O(1) on prefetched rows)."""
    ref = now or timezone.now()
    usdt_rate = supplier_watch.usdt_rate_of(settings_row)
    plan_watch_url = reverse(
        "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
    )
    supply = _supply_of(plan, links, usdt_rate=usdt_rate, now=ref)
    margin = supplier_watch.evaluate_plan_margin(
        plan, cost=_known_cost(plan, supply), at=ref, active_codes=[]
    )
    in_use = _supplier_in_use(supply)
    link_entries = []
    for place, ev in enumerate(supply.link_evals):
        state = supply.state_of(ev)
        link_entries.append(
            {
                "role_label": _role_label(
                    place, len(supply.link_evals), by_price=plan.buys_cheapest
                ),
                "is_in_use": ev is in_use,
                "supplier_label": ev.supplier.label,
                "offer_name": ev.item.name,
                "price_display": _dollars_display(ev.item),
                "cost_display": _toman(supply.costs[ev.link.pk]),
                "status_label": str(state.label),
                "status_tone": state.tone,
                "anchor_url": f"{plan_watch_url}#link-{ev.link.pk}",
                "remove_url": _link_action("remove", ev.link.pk),
                **_places(plan, supply.link_evals, place),
            }
        )
    state = supplier_watch.plan_state(supply)
    return {
        "plan": plan,
        "plan_watch_url": plan_watch_url,
        "has_links": bool(link_entries),
        "supply_label": str(state.label),
        "supply_tone": state.tone,
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate),
        "links": link_entries,
    }


def _link_action(name: str, link_id: int) -> str:
    return reverse(f"admin:catalog_product_supplier_watch_link_{name}", kwargs={"link_id": link_id})


def _places(
    plan: Plan, evals: Sequence[supplier_watch.LinkUsability], place: int
) -> dict[str, str]:
    """Where a press on «up» and «down» goes. Into the first place and out of it leads «choose as
    the main one», as on the plan's page: the first supplier is never moved by a step."""
    urls: dict[str, str] = {}
    if plan.buys_cheapest:
        return urls  # The price decides, not the place.
    if place > 0:
        name = "primary" if place == 1 else "move"
        urls["up_url"] = _link_action(name, evals[place].link.pk)
    if place < len(evals) - 1:
        below = evals[place + 1].link.pk
        urls["down_url"] = (
            _link_action("primary", below)
            if place == 0
            else _link_action("move", evals[place].link.pk)
        )
    return urls


def _role_label(place: int, total: int, *, by_price: bool = False) -> str:
    if by_price:
        return gettext("تأمین‌کننده")
    if place == 0:
        return gettext("اصلی")
    if total == 2:
        return gettext("جایگزین")
    return gettext("جایگزین %(num)s") % {"num": formatting.to_panel_digits(place)}


def render_plan_supply_inline_html(
    plan: Plan | None, *, back: str = "", links: Sequence[PlanSupplierLink] | None = None
) -> SafeString:
    """The owner's summary of a plan's suppliers, on the product form and the plan form.

    `back` is the address of that form: every link leads to a page that returns there. A form
    has read its plans' `links` already, another page brings them."""
    if plan is None or plan.pk is None:
        return render_to_string(
            "admin/catalog/product/_plan_supply_inline.html",
            {"unsaved": True},
        )
    settings_row = watch_settings_from_obj(plan)
    links = list(plan.supplier_links.all() if links is None else links)
    summary = build_plan_sourcing_panel(plan, links, settings_row=settings_row)
    offers = reverse("admin:catalog_product_supplier_offers")
    summary["find_url"] = with_return_to(f"{summary['plan_watch_url']}?find=1", back)
    summary["hand_url"] = f"{with_return_to(f'{summary["plan_watch_url"]}?hand=1', back)}#plan-hand"
    summary["plan_watch_url"] = with_return_to(summary["plan_watch_url"], back)
    summary["choose_url"] = with_return_to(f"{offers}?plan={plan.pk}", back)
    for link in summary["links"]:
        link["anchor_url"] = with_return_to(link["anchor_url"], back)
    return render_to_string(
        "admin/catalog/product/_plan_supply_inline.html",
        {"unsaved": False, "summary": summary},
    )


# The page's lists, each with its own address: what waits for the operator first.
WATCH_TABS: tuple[tuple[str, Any], ...] = (
    ("attention", _("نیازمند بررسی")),
    ("missing", _("بدون تأمین‌کننده")),
    ("all", _("تأمین‌کننده دارد")),
)
# Narrower views of «نیازمند بررسی», the keys of `_plan_problems`. Home links to one of them by
# its address.
WATCH_PROBLEM_OPTIONS: tuple[tuple[str, Any], ...] = (
    ("attention", _("همه‌ی مشکل‌ها")),
    ("stopped", _("توقف فروش به‌خاطر موجودی یا ضرر")),
    ("waiting", _("در انتظار تأیید")),
    ("misfits", _("نیاز به پیشنهاد دیگر")),
    ("supply", _("موجودی یا قیمت نامشخص")),
)
# Offered only to an address that asks for it: old links, and the alerts sent with them.
BELOW_COST_OPTION = ("below_cost", supplier_watch.FOR_LOSS.label)
WATCH_PROBLEM_KEYS = {key for key, _label in (*WATCH_PROBLEM_OPTIONS, BELOW_COST_OPTION)}
WATCH_FILTER_KEYS = {key for key, _label in WATCH_TABS} | WATCH_PROBLEM_KEYS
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
            errors[name] = gettext("برای «%(field)s» عددی از %(low)s تا %(high)s وارد کنید.") % {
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


def _accepted_cost(plan: Plan, supply: supplier_watch.PlanSupplySummary) -> Any:
    """The cost up to which the operator agreed to sell at a loss, while today's is under it."""
    accepted = getattr(getattr(plan, "watch_state", None), "accepted_cost", None)
    return accepted if accepted is not None and (supply.cost or 0) <= accepted else None


def _plan_problems(
    plan: Plan,
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
) -> set[str]:
    """What of a linked plan waits for the operator, by the keys of `WATCH_PROBLEM_OPTIONS`.

    A plan sold from a backup waits for nobody, nor does an offer whose text has changed, as
    long as it still names the product. Nor does one its operator has switched off, and a sale
    stops only where there is one.
    """
    if not plan.is_available:
        return set()
    on_site = plan.product.status == Product.Status.ACTIVE
    states = [supplier_watch.link_state(ev) for ev in supply.link_evals]
    ev = supply.current_eval
    found = {
        "stopped": on_site and supply.is_stopped,
        "below_cost": on_site and supply.supply_state == supplier_watch.STOPPED_FOR_LOSS,
        "waiting": any(state.key == "unverified" for state in states)
        or any(_renamed(plan, one) for one in supply.link_evals),
        "misfits": any(state.needs_another_offer for state in states),
        "supply": any(_waits_for_rate(one) for one in supply.link_evals)
        or ev is not None
        and not supply.is_stopped
        and (not supply.is_decided or ev.reading.is_silent or supply.cost is None),
        "discount": not supply.is_stopped
        and _accepted_cost(plan, supply) is None
        and (margin.scheduled_promo_below_cost or _has_code_risk(margin)),
    }
    return {key for key, is_so in found.items() if is_so}


def _plan_issues(
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
    problems: set[str],
) -> list[dict[str, str]]:
    """What the state of a linked plan does not say yet."""
    issues: list[dict[str, str]] = []
    first = supply.preferred[0]
    if supply.supply_state == supplier_watch.FROM_A_BACKUP:
        issues.append({"text": _why_not_used(first), "tone": "quiet"})
    for ev in supply.preferred[1:]:
        state = supply.state_of(ev)
        if state.key == "unverified" or state.needs_another_offer or _waits_for_rate(ev):
            issues.append({"text": _why_not_used(ev), "tone": state.tone})
    for ev in supply.link_evals:
        if renamed := _renamed(supply.plan, ev):
            issues.append({"text": renamed, "tone": "attention"})
    if supply.supply_state == supplier_watch.UNDECIDED:
        unclear = _undecided_eval(supply)
        if unclear is not first and unclear.fits:
            issues.append({"text": _why_not_used(unclear), "tone": "attention"})
    if "discount" in problems:
        text = (
            gettext("تخفیف هنوز شروع نشده، ولی قیمت تخفیفی از قیمت تأمین کمتر است.")
            if margin.scheduled_promo_below_cost
            else gettext("با یکی از کدهای تخفیف فعال، ممکن است این پلن با ضرر فروخته شود.")
        )
        issues.append({"text": text, "tone": "attention"})
    return issues


def _quote_display(item: SupplierItem) -> str:
    """The supplier's own price, without the zeros its four stored decimals add."""
    return supplier_feed.format_currency_amount(
        supplier_feed._trim_decimal_str(item.price_amount), item.price_currency
    )


def _count_of(number: int) -> str:
    return gettext("%(count)s عدد") % {"count": formatting.to_panel_digits(f"{number:,}")}


def _stock_facts(plan: Plan, supply: supplier_watch.PlanSupplySummary) -> dict[str, Any]:
    """What the supplier in use has left for new orders, beside the operator's own count."""
    ev = supply.current_eval
    stock = supply.stock if supply.is_decided else plan.supplier_stock
    if stock is None and ev is None:
        own = plan.stock_quantity
        return {
            "stock_is_own": True,
            "stock_display": gettext("نامحدود") if own is None else _count_of(own),
            "own_stock_display": "",
            "reserved_display": "",
        }
    # A supplier that gives no count still says whether it has any.
    reading = ev.reading.state if ev is not None else "unknown"
    # Beside the supplier's own count the difference would look like a mistake.
    held = (ev.reading.available or 0) - stock if ev is not None and ev.usable and stock else 0
    return {
        "stock_is_own": False,
        "stock_display": (
            _count_of(stock)
            if stock is not None
            else str(supplier_feed.STOCK_LABELS.get(reading, supplier_feed.STOCK_LABELS["unknown"]))
        ),
        "own_stock_display": "" if plan.stock_quantity is None else _count_of(plan.stock_quantity),
        "reserved_display": _count_of(held) if held > 0 and supply.is_decided else "",
    }


def _format_plan_row(
    plan: Plan,
    links: Sequence[PlanSupplierLink],
    *,
    usdt_rate: int | None,
    now: Any,
    active_codes: list[Any],
) -> dict[str, Any]:
    supply = _supply_of(plan, links, usdt_rate=usdt_rate, now=now)
    margin = supplier_watch.evaluate_plan_margin(
        plan, cost=_known_cost(plan, supply), at=now, active_codes=active_codes
    )
    problems = _plan_problems(plan, supply, margin)
    shown = supply.current_eval or supply.preferred[0]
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
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate),
        **_stock_facts(plan, supply),
        "supplier_label": shown.supplier.label,
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        "issues": _plan_issues(supply, margin, problems),
        "ready_backup_count": len(supply.ready_backups),
        "backup_total": len(supply.link_evals) - 1,
        "problems": problems,
        "needs_attention": bool(problems),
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
    plans = list(
        Plan.objects.filter(pk__in=PlanSupplierLink.objects.values("plan"))
        .select_related("product", "watch_state")
        .order_by("product__name", "sort_order", "pk")
    )
    if not plans:
        return []
    plan_ids = [plan.pk for plan in plans]
    links: dict[int, list[PlanSupplierLink]] = {}
    for link in supplier_watch.plan_links(plan_ids):
        links.setdefault(link.plan_id, []).append(link)
    active_codes = _live_discount_codes(now)
    return [
        _format_plan_row(
            plan,
            links[plan.pk],
            usdt_rate=supplier_watch.usdt_rate_of(settings_row),
            now=now,
            active_codes=active_codes,
        )
        for plan in plans
        # A link removed while this page was read leaves its plan to the next one.
        if plan.pk in links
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
    for plan in rows.only(
        "id", "title", "sale_price", "is_available", "supplier_url", "product_id"
    ):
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
    rows = linked_plan_rows(settings_row, now)
    attention_rows = [row for row in rows if row["needs_attention"]]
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
        if filter_key == "all":
            chosen = sorted(rows, key=lambda row: not row["needs_attention"])
        elif filter_key == "attention":
            chosen = attention_rows
        else:
            chosen = [row for row in rows if filter_key in row["problems"]]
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
    counted = unread.order_by().aggregate(count=Count("pk"), newest=Max("pk"))
    unread_alerts, newest_alert = counted["count"], counted["newest"]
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
    problem_options = [*WATCH_PROBLEM_OPTIONS]
    if filter_key == BELOW_COST_OPTION[0]:
        problem_options.append(BELOW_COST_OPTION)
    if filter_key in WATCH_PROBLEM_KEYS - {"attention"}:
        chips.append(
            {
                "label": gettext("نوع مشکل: %(value)s")
                % {"value": dict(problem_options)[filter_key]},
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
        **supplier_offers_admin.rate_context(settings_row, next_url=list_url, request=request),
        "total_linked_plans": len(rows),
        "attention_count": len(attention_rows),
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
        "problem_options": problem_options,
        "status_options": [("all", _("همه‌ی وضعیت‌ها")), *Product.Status.choices],
        "status": status,
        "q": query,
        "pager": panel_lists._pager(
            page_obj.paginator, page_obj.number, lambda n: f"{_list_url(params)}&page={n}"
        ),
        "plan_rows": plan_rows,
        "unsupplied_groups": unsupplied_groups,
        "unread_alerts": unread_alerts,
        "newest_alert": newest_alert,
        "alerts_ack_url": reverse("admin:catalog_product_supplier_watch_alerts_ack"),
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
    values, errors = _read_watch_settings(request.POST)
    if errors:
        return _render_overview(
            admin_instance,
            request,
            address=QueryDict(urlsplit(next_url).query),
            typed_settings={
                name: request.POST.get(name, "") for name, *_bounds in WATCH_SETTING_FIELDS
            },
            settings_errors=errors,
        )
    try:
        supplier_watch.save_watch_settings(
            watch_interval_minutes=values["watch_interval_minutes"],
            hike_threshold_percent=values["price_alert_threshold_percent"],
            drop_threshold_percent=values["price_drop_alert_threshold_percent"],
        )
    except supplier_watch.WatchServiceError as exc:
        messages.error(request, exc.message)
    else:
        messages.success(request, gettext("تنظیمات بررسی خودکار ذخیره شد."))
    return supplier_admin._private(redirect(next_url))


def _link_card(
    supply: supplier_watch.PlanSupplySummary,
    position: int,
    *,
    just_linked_id: int | None,
    active_job: SupplierRefreshJob | None,
    plan_url: str = "",
    refused_terms: LinkTermsForm | None = None,
    refused_hand: HandOfferForm | None = None,
) -> dict[str, Any]:
    ev, total = supply.link_evals[position], len(supply.link_evals)
    item, reading = ev.item, ev.reading
    # The offer's and the supplier's pages lead back to this card.
    here = f"{plan_url}#link-{ev.link.pk}" if plan_url else ""
    state = supply.state_of(ev)

    def action(name: str) -> str:
        return reverse(
            f"admin:catalog_product_supplier_watch_link_{name}", kwargs={"link_id": ev.link.pk}
        )

    by_price = supply.plan.buys_cheapest
    if item.left_its_list:
        # The list leaves its last stock on an offer it no longer holds.
        stock = ""
    elif reading.available is not None:
        stock = _count_of(reading.available)
    else:
        stock = str(supplier_feed.STOCK_LABELS.get(item.stock_status, ""))
    return {
        "eval": ev,
        "link": ev.link,
        "item": item,
        "supplier": ev.supplier,
        "can_be_primary": position > 0 and not by_price,
        "is_in_use": ev is _supplier_in_use(supply),
        "is_just_linked": ev.link.pk == just_linked_id,
        "can_move_up": position > 1 and not by_price,
        "can_move_down": 0 < position < total - 1 and not by_price,
        "role_label": _role_label(position, total, by_price=by_price),
        "state": state,
        "state_label": state.label,
        "state_tone": state.tone,
        "error_message": supplier_feed.snapshot_error(ev.supplier) if reading.error_code else "",
        # What keeps the offer from this plan: for good, or until the operator says it is fine.
        "blockers": [message for _code, message in ev.comparison.hard_issues],
        "differences": (
            [message for _code, message in ev.comparison.differences]
            if state.key == "unverified"
            else []
        ),
        "cautions": [message for _code, message in ev.comparison.warnings],
        "price_display": _dollars_display(item),
        "cost_display": _toman(supply.costs[ev.link.pk]),
        "stock_display": stock,
        "offer_url": (
            item.purchase_url or supplier_offers_admin.offer_url(item.pk, return_to=here)
        ),
        "hand_form": (refused_hand or HandOfferForm(ev.link)) if item.is_by_hand else None,
        "hand_url": action("hand"),
        "supplier_url": with_return_to(
            reverse(
                "admin:catalog_product_supplier_detail", kwargs={"supplier_key": ev.supplier.key}
            ),
            here,
        ),
        "description": supplier_feed.readable_description(item.description),
        "warranty_text": item.warranty_summary,
        "terms_form": refused_terms or LinkTermsForm(ev.link, supply.plan),
        "terms_refused": refused_terms is not None,
        "terms_note": form_layout.own_terms_words(Plan(**ev.link.terms), gettext("مثل پلن")),
        # A refused form keeps its own, or its next save would pass over what changed since.
        "terms_mark": (
            refused_terms.data.get("terms_mark", "")
            if refused_terms is not None
            else supplier_watch.terms_mark(ev.link)
        ),
        "terms_url": action("terms"),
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
    }


def _plan_decisions(
    plan: Plan,
    supply: supplier_watch.PlanSupplySummary,
    margin: supplier_watch.PlanMarginSummary,
    cards: Sequence[dict[str, Any]],
    *,
    usdt_rate: int | None,
    offers_url: str,
) -> list[dict[str, Any]]:
    """What the operator has to do for this plan now, each with the step that settles it."""
    choose = {"href": offers_url, "leaves_page": True}
    if not cards:
        return [
            {
                "text": gettext(
                    "قیمت تأمین و موجودی این پلن را فعلاً خودتان وارد می‌کنید. با "
                    "انتخاب تأمین‌کننده، هر دو خودکار به‌روز می‌شود."
                ),
                "tone": "attention",
                "label": gettext("انتخاب تأمین‌کننده"),
                **choose,
            }
        ]
    another = {"label": gettext("انتخاب پیشنهاد دیگر"), **choose}
    rate = {"label": gettext("ثبت نرخ"), "href": "#supplier-usdt-rate"}
    problems = _plan_problems(plan, supply, margin)
    decisions: list[dict[str, Any]] = []
    step: dict[str, Any]
    for card in cards:
        state = card["state"]
        compare = {"label": gettext("مقایسه و تأیید"), "href": f"#link-{card['link'].pk}"}
        if renamed := _renamed(plan, card["eval"]):
            decisions.append({"text": renamed, "tone": "attention", **compare})
        if state.key == "unverified":
            step = compare
        elif state.needs_another_offer:
            # Confirming is refused here, so the step leads to another offer.
            step = another
        elif _waits_for_rate(card["eval"]) and card["eval"] is not supply.current_eval:
            step = rate
        else:
            continue
        decisions.append({"text": _why_not_used(card["eval"]), "tone": state.tone, **step})
    price_step = {"label": gettext("تغییر قیمت فروش"), "href": "#watch-approval-heading"}
    if supply.supply_state == supplier_watch.STOPPED_FOR_LOSS:
        over = -margin.margin_toman if margin.margin_toman is not None else None
        text = gettext("با قیمت تأمین فعلی، هر فروش %(amount)s ضرر دارد.")
        if over is None:
            over = int(plan.cost_price - margin.pre_code_price)
            text = gettext("با آخرین قیمت تأمین، هر فروش %(amount)s ضرر دارد.")
        text = text % {"amount": formatting.panel_toman(over)}
        step = (
            {**price_step, "label": gettext("اصلاح تخفیف")} if margin.promo_active else price_step
        )
        text = f"{text} {_to_sell_again(plan, margin.pre_code_price)}"
        decisions.append({"text": text, "tone": "problem", **step})
    elif supply.supply_state == supplier_watch.OUT_OF_STOCK and not decisions:
        decisions.append(
            {
                "text": gettext(
                    "اگر نمی‌خواهید منتظر بمانید، تأمین‌کننده‌ی دیگری به این پلن متصل کنید."
                ),
                "tone": "problem",
                "label": gettext("انتخاب تأمین‌کننده‌ی دیگر"),
                **choose,
            }
        )
    if "supply" in problems:
        unclear = _undecided_eval(supply)
        card = next(card for card in cards if card["eval"] is unclear)
        if not supply.is_decided or card["eval"].reading.is_silent:
            text = _why_not_used(card["eval"])
            if supply.is_decided:
                text = f"{text} {gettext('این قیمت و موجودی از آخرین به‌روزرسانی مانده است.')}"
            step = _refresh_step(card) if card["refresh_url"] else another
            decisions.append({"text": text, "tone": "attention", **step})
    if no_cost := _no_cost_reason(supply, usdt_rate):
        step = rate
        if supply.current_eval is not None and supply.current_eval.item.price_amount == 0:
            step = another
        text = f"{no_cost} {gettext('برای همین، سود این پلن معلوم نیست.')}"
        decisions.append({"text": text, "tone": "attention", **step})
    if "discount" in problems and margin.scheduled_promo_below_cost:
        decisions.append(
            {
                "text": gettext(
                    "تخفیف این پلن هنوز شروع نشده، ولی قیمت تخفیفی‌اش از قیمت تأمین "
                    "کمتر است. پیش از شروع تخفیف، قیمتش را اصلاح کنید."
                ),
                "tone": "attention",
                **price_step,
            }
        )
    if "discount" in problems and _has_code_risk(margin):
        decisions.append(
            {
                "text": gettext("با یکی از کدهای تخفیف فعال، ممکن است این پلن با ضرر فروخته شود."),
                "tone": "attention",
                "label": gettext("مشاهده‌ی قیمت با کدها"),
                "href": "#watch-discounts",
            }
        )
    return decisions


def _refresh_step(card: dict[str, Any]) -> dict[str, Any]:
    """The refresh of one supplier's list as a step, or its state once it was asked for."""
    if card["refresh_state"]:
        return {"waiting": card["refresh_state"]}
    return {"label": gettext("به‌روزرسانی تأمین‌کننده"), "action": card["refresh_url"]}


def _plan_lead(
    plan: Plan, supply: supplier_watch.PlanSupplySummary, margin: supplier_watch.PlanMarginSummary
) -> str:
    """What happens to the plan from here on by itself: the pill, the figures and the list of
    things to do say what is the case and leave this to one sentence."""
    if held := _held_back(plan):
        return held
    if not supply.link_evals:
        return ""
    ev, first = supply.current_eval, supply.preferred[0]
    if waiting := supply.waiting_eval:
        return gettext(
            "فروش متوقف است. «%(supplier)s» موجودی دارد، ولی تا تأییدش نکنید از او نمی‌خرید."
        ) % {"supplier": _isolated(waiting.supplier.label)}
    if supply.supply_state == supplier_watch.OUT_OF_STOCK:
        return gettext("فروش متوقف است. با موجود شدن یکی از تأمین‌کننده‌ها، دوباره شروع می‌شود.")
    if supply.supply_state == supplier_watch.STOPPED_FOR_LOSS:
        return gettext("با پایین آمدن قیمت تأمین، فروش دوباره شروع می‌شود.")
    if supply.supply_state == supplier_watch.UNDECIDED and plan.supplier_stock == 0:
        return gettext(
            "فروش متوقف است، چون موجودی تأمین‌کننده‌ها معلوم نیست. اگر موجودی داشته "
            "باشند، فروش دوباره شروع می‌شود."
        )
    if ev is None:
        return gettext(
            "این پلن هنوز پیشنهاد آماده‌ای ندارد و قیمت تأمین و موجودی‌اش خودکار به‌روز نمی‌شود."
        )
    if supply.supply_state == supplier_watch.UNDECIDED:
        return gettext("فعلاً موجودی پلن در سایت همان قبلی است، چون موجودی تأمین‌کننده معلوم نیست.")
    if margin.margin_toman is not None and margin.margin_toman < 0:
        accepted = _accepted_cost(plan, supply)
        return gettext(
            "این ضرر را خودتان تأیید کرده‌اید. اگر قیمت تأمین از %(cost)s بیشتر شود، فروش متوقف می‌شود."
        ) % {"cost": _toman(accepted)}
    names = {"supplier": _isolated(ev.supplier.label)}
    if supply.supply_state == supplier_watch.FROM_A_BACKUP:
        text = gettext(
            "فعلاً این پلن را از %(supplier)s می‌خرید. با رفع مشکل تأمین‌کننده‌ی "
            "اصلی، پلن به او برمی‌گردد."
        )
        if plan.buys_cheapest:
            text = gettext(
                "فعلاً این پلن را از %(supplier)s می‌خرید. با رفع این مشکل، دوباره از "
                "ارزان‌ترین می‌خرید."
            )
        now = text % names
        # A difference or a wrong offer stands among the things to do, with its step.
        state = supplier_watch.link_state(first)
        is_told = state.key == "unverified" or state.needs_another_offer or _waits_for_rate(first)
        return now if is_told else f"{_why_not_used(first)} {now}"
    if ev.reading.is_silent or supply.cost is None:
        return ""
    if supply.ready_backups:
        names["backup"] = _isolated(supply.ready_backups[0].supplier.label)
        return gettext("اگر موجودی %(supplier)s تمام شود، %(backup)s جای او را می‌گیرد.") % names
    return (
        gettext(
            "این پلن جایگزین آماده‌ای ندارد. اگر موجودی %(supplier)s تمام شود، فروش "
            "متوقف می‌شود."
        )
        % names
    )


HISTORY_ENTRIES = 10
# How an entry of the price form begins, now and before the cost followed the supplier.
PRICE_ENTRIES = ("قیمت فروش از ", supplier_watch.APPROVED_OFFER, supplier_watch.LINK_TERMS)


def _audit_lines(entry: LogEntry) -> list[str]:
    """The price form keeps full sentences, any other change keeps field names."""
    try:
        parts = json.loads(entry.change_message)
        fields = parts[0]["changed"]["fields"]
    except ValueError, TypeError, KeyError, IndexError:
        fields = []
    if fields and str(fields[0]).startswith(PRICE_ENTRIES):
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


def _agreed_price(sent: str) -> Decimal | None:
    """The price whose loss the operator agreed to, as the tick beside it sends it."""
    return Decimal(sent) if sent.isdecimal() else None


def _price_form(plan: Plan, submitted: dict[str, str] | None, now: Any) -> dict[str, Any]:
    """What the price form shows: the prices just sent, else those of the plan, and what each
    sale loses at them. The loss is worked out as `save_sale_price` does it."""
    promo = "" if plan.promo_price is None else str(int(plan.promo_price))
    least = "" if plan.min_profit is None else str(int(plan.min_profit))
    form: dict[str, Any] = submitted or {
        "new_sale_price": str(int(plan.sale_price)),
        "new_min_profit": least,
        "promo_action": "keep",
        "new_promo_price": promo,
        "confirm_loss": "",
    }
    sale, discount = plan.sale_price, plan.promo_price
    if submitted is not None:
        try:
            sale = supplier_watch.parse_toman_amount(submitted["new_sale_price"]) or sale
            if submitted["promo_action"] == "update":
                discount = supplier_watch.parse_toman_amount(submitted["new_promo_price"])
        except supplier_watch.ApprovalValidationError:
            # Not a number: the message says so, and the loss is the plan's own.
            sale, discount = plan.sale_price, plan.promo_price
        else:
            if submitted["promo_action"] == "clear":
                discount = None
    # A discount that is over is in no price; one still to come will be.
    if plan.promo_ends_at is not None and plan.promo_ends_at <= now:
        discount = None
    lowest = sale if discount is None else min(sale, discount)
    agreed = _agreed_price(form["confirm_loss"])
    cost, has_least = plan.cost_price, bool(form["new_min_profit"].strip())
    if plan.min_profit is not None and not has_least:
        cost = supplier_watch.cost_without_least_profit(plan, sale=sale, promo=discount)
    return {
        "sale": form["new_sale_price"],
        "min_profit": form["new_min_profit"],
        "promo_action": form["promo_action"],
        "promo": form["new_promo_price"],
        "shown_promo": promo,
        "lowest": str(int(lowest)),
        "confirm_loss": agreed is not None and lowest >= agreed,
        # The cost a price is weighed against, also while the supplier's cannot be counted.
        "cost_display": formatting.panel_toman(cost),
        "lowest_display": formatting.panel_toman(lowest),
        "loss_display": (
            formatting.panel_toman(cost - lowest) if lowest < cost and not has_least else ""
        ),
    }


def _build_plan_review_context(
    admin_instance: Any,
    request: HttpRequest,
    plan: Plan,
    *,
    just_linked_id: int | None = None,
    approval_error: str = "",
    submitted_form: dict[str, str] | None = None,
    refused_terms: tuple[int, dict[str, Any]] | None = None,
    refused_hand: tuple[int | None, HandOfferForm] | None = None,
) -> dict[str, Any]:
    now = timezone.now()
    settings_row = supplier_watch.get_watch_settings()
    usdt_rate = supplier_watch.usdt_rate_of(settings_row)
    links = list(supplier_watch.plan_links([plan.pk]))
    supply = _supply_of(plan, links, usdt_rate=usdt_rate, now=now)
    margin = supplier_watch.evaluate_plan_margin(
        plan,
        cost=_known_cost(plan, supply),
        at=now,
        active_codes=_live_discount_codes(now),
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
    # Inside the window over the product's form the search opens in the window too.
    find_url = with_return_to(f"{base_url}?find=1", return_to)
    choose_url = find_url if supplier_offers_admin.wants_fragment(request) else offers_url
    product_change = reverse("admin:catalog_product_change", args=[plan.product_id])
    active_jobs = supplier_admin._active_jobs_by_supplier() if links else {}
    link_cards = [
        _link_card(
            supply,
            position,
            just_linked_id=just_linked_id,
            active_job=active_jobs.get(ev.supplier.pk),
            plan_url=plan_url,
            refused_terms=(
                LinkTermsForm(ev.link, plan, refused_terms[1])
                if refused_terms is not None and refused_terms[0] == ev.link.pk
                else None
            ),
            refused_hand=(
                refused_hand[1]
                if refused_hand is not None and refused_hand[0] == ev.link.pk
                else None
            ),
        )
        for position, ev in enumerate(supply.link_evals)
    ]
    state = supplier_watch.plan_state(supply)
    new_hand = refused_hand[1] if refused_hand is not None and refused_hand[0] is None else None
    if new_hand is None and (request.GET.get("hand") == "1" or not links):
        new_hand = HandOfferForm(None, url=plan.supplier_url)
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
        "plan_edit_url": with_return_to(
            reverse("admin:catalog_plan_change", args=[plan.pk]), plan_url
        ),
        "plan_history_url": reverse("admin:catalog_plan_history", args=[plan.pk]),
        "offers_url": offers_url,
        "choose_url": choose_url,
        "hand_url": f"{with_return_to(f'{base_url}?hand=1', return_to)}#plan-hand",
        "new_hand": new_hand,
        "new_hand_url": reverse(
            "admin:catalog_product_supplier_watch_plan_hand", kwargs={"plan_id": plan.pk}
        ),
        "order_url": reverse(
            "admin:catalog_product_supplier_watch_plan_order", kwargs={"plan_id": plan.pk}
        ),
        # With one supplier there is nothing to choose between.
        "can_choose_order": len(links) > 1 or plan.buys_cheapest,
        **supplier_offers_admin.rate_context(settings_row, next_url=plan_url, request=request),
        "supply_label": state.label,
        "supply_tone": state.tone,
        "lead": _plan_lead(plan, supply, margin),
        "margin": margin,
        "pre_code_display": formatting.panel_toman(margin.pre_code_price),
        "sale_price_display": formatting.panel_toman(plan.sale_price),
        **plan_money(plan, supply, margin, usdt_rate=usdt_rate),
        **_stock_facts(plan, supply),
        "promo_price_display": (
            formatting.panel_toman(plan.promo_price) if plan.promo_price is not None else ""
        ),
        "decisions": _plan_decisions(
            plan, supply, margin, link_cards, usdt_rate=usdt_rate, offers_url=choose_url
        ),
        "link_cards": link_cards,
        "price_token": supplier_watch.build_price_token(plan, at=now),
        "approve_url": reverse(
            "admin:catalog_product_supplier_watch_plan_approve", kwargs={"plan_id": plan.pk}
        ),
        "approval_error": approval_error,
        "is_refused": bool(approval_error or refused_terms or refused_hand),
        "price_form": _price_form(plan, submitted_form, now),
        "code_risk": _has_code_risk(margin),
        "history": _plan_history(plan),
        "supplier_i18n": supplier_admin._rate_i18n_payload(),
        **supplier_admin.refresh_program(request),
    }


FOUND_AT_ONCE = 12


def _find_context(request: HttpRequest, plan: Plan, rate: int | None) -> dict[str, Any]:
    """The offers closest to a plan, for the search inside its window."""
    usual = plan_matching.default_offer_query(plan.product)
    q = supplier_feed.clamp_search_query(request.GET.get("q", usual))
    offers, _counts = supplier_feed.query_supplier_items(
        q=q,
        sort="match",
        whole_words=q == usual,
        closeness=plan_matching.closeness_to(plan),
    )
    rows = list(offers[: FOUND_AT_ONCE + 1])
    linked = set(plan.supplier_links.values_list("supplier_item_id", flat=True))
    now = timezone.now()
    finds = [
        {
            **supplier_offers_admin.decorate_offer(row, rate=rate, now=now, with_description=True),
            "is_linked_here": row.pk in linked,
        }
        for row in rows[:FOUND_AT_ONCE]
    ]
    return {"finds": finds, "finds_more": len(rows) > FOUND_AT_ONCE, "find_q": q}


def _show_plan(
    request: HttpRequest, plan: Plan, context: dict[str, Any], *, status: int = 200
) -> HttpResponse:
    """The plan's page, or the same as the window over the product's form when its script asks.

    Every action on a plan answers with its page, so each works in that window too."""
    if not supplier_offers_admin.wants_fragment(request):
        return supplier_admin._private(
            render(request, "admin/catalog/supplier_watch_plan.html", context, status=status)
        )
    context |= {
        "in_window": True,
        "plan_base_url": reverse(
            "admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}
        ),
        "all_offers_url": context["offers_url"],
        "supply_box": render_plan_supply_inline_html(
            plan, back=context["return_to"], links=list(supplier_watch.plan_links([plan.pk]))
        ),
    }
    if request.GET.get("find") == "1" or not context["link_cards"]:
        rate = supplier_watch.usdt_rate_of(supplier_watch.get_watch_settings())
        context |= _find_context(request, plan, rate)
    response = supplier_offers_admin.fragment(request, "admin/catalog/_plan_window.html", context)
    response.status_code = status
    return response


def _plan_or_404(plan_id: int) -> Plan:
    plan = Plan.objects.select_related("product", "watch_state").filter(pk=plan_id).first()
    if plan is None:
        raise Http404
    return plan


def supplier_watch_plan_view(
    admin_instance: Any, request: HttpRequest, *, plan_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    plan = _plan_or_404(plan_id)
    context = _build_plan_review_context(
        admin_instance,
        request,
        plan,
        just_linked_id=supplier_offers_admin.digits_id(request.GET.get("linked")),
    )
    return _show_plan(request, plan, context)


def supplier_watch_plan_approve_view(
    admin_instance: Any, request: HttpRequest, *, plan_id: int
) -> HttpResponse:
    """Save what the price form sends: the sale price and what becomes of the discount."""
    supplier_admin._require_owner(request)
    if request.method != "POST":
        # A refused price leaves this address in the bar; opened again it is the plan's page.
        return supplier_admin._private(
            redirect("admin:catalog_product_supplier_watch_plan", plan_id=plan_id)
        )
    _plan_or_404(plan_id)
    submitted = {
        "new_sale_price": request.POST.get("new_sale_price", ""),
        "new_min_profit": request.POST.get("new_min_profit", ""),
        "promo_action": request.POST.get("promo_action", "keep").strip(),
        "new_promo_price": request.POST.get("new_promo_price", ""),
        "confirm_loss": request.POST.get("confirm_loss", ""),
    }
    promo_action, raw_promo = submitted["promo_action"], submitted["new_promo_price"]
    try:
        shown_promo = request.POST.get("promo_shown", "")
        if promo_action == "keep" and shown_promo and raw_promo.strip() not in {"", shown_promo}:
            # Saying «saved» here would leave the old discount on the site without a word.
            raise supplier_watch.ApprovalValidationError(
                "promo_not_chosen",
                gettext(
                    "قیمتی ذخیره نشد. قیمت تخفیفی جدید نوشته‌اید، ولی گزینه‌ی «تغییر "
                    "قیمت تخفیفی» را انتخاب نکرده‌اید."
                ),
            )
        plan = supplier_watch.save_sale_price(
            plan_id=plan_id,
            token=request.POST.get("price_token", "").strip(),
            user=request.user,
            # Without a blank allowed this always gives an amount.
            new_sale_price=supplier_watch.parse_toman_amount(submitted["new_sale_price"])
            or Decimal(0),
            min_profit=supplier_watch.parse_toman_amount(
                submitted["new_min_profit"], allow_blank=True
            ),
            promo_action=promo_action,
            new_promo_price=(
                supplier_watch.parse_toman_amount(raw_promo) if promo_action == "update" else None
            ),
            confirm_loss=_agreed_price(submitted["confirm_loss"]),
        )
    except supplier_watch.WatchServiceError as exc:
        plan = _plan_or_404(plan_id)
        if exc.code == "plan_changed":
            token = request.POST["price_token"].strip()
            submitted = supplier_watch.with_newer_prices(submitted, token, plan)
        context = _build_plan_review_context(
            admin_instance,
            request,
            plan,
            approval_error=exc.message,
            submitted_form=submitted,
        )
        return _show_plan(request, plan, context, status=400)

    notice = gettext("قیمت فروش پلن «%(plan)s» ذخیره شد.") % {
        "plan": supplier_offers_admin.plan_name(plan)
    }
    text, tone = outcome(plan_id)
    messages.add_message(request, _MESSAGE_LEVELS[tone], f"{notice} {text}")
    plan_url = reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan_id})
    return supplier_admin._private(redirect(with_return_to(plan_url, read_return_to(request))))


# An action that worked and left its plan with something to look at is not all green.
_MESSAGE_LEVELS = {
    "done": messages.SUCCESS,
    "attention": messages.WARNING,
    "problem": messages.WARNING,
}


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
    raised: supplier_watch.Raises | None = None,
) -> HttpResponse:
    """Answer where the operator is: the offer they are linking, else the plan's page.

    ``link_id`` is the supplier the action was about. The plan's page opens at its card, or at
    the head of the suppliers when the action removed it.

    A form on an offer sends ``offer_page``. The script gets that offer's panel back in the
    same row; without it the offer's own page opens, which leads back to the filtered list.
    """
    tone = "done"
    if not error and plan_id is not None:
        # What the action has made of the plan stands behind what was done.
        was = raised[plan_id][0] if raised and plan_id in raised else None
        text, tone = outcome(plan_id, price_was=was)
        notice = f"{notice} {text}"
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback="")
    if request.POST.get("from_form") == "1":
        # A button in the product's own form: back to it, not to the plan's page.
        next_url = read_return_to(request)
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
                tone=tone,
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
        messages.add_message(request, _MESSAGE_LEVELS[tone], notice)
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
            error=gettext("این پلن یا پیشنهاد را پیدا نکردیم. دوباره انتخاب کنید."),
        )
    try:
        with supplier_watch.noted_raises(request.user, plan_id) as raised:
            link = supplier_watch.add_plan_link(
                plan_id, item_id, user=request.user, chosen_name=request.POST.get("offer_name")
            )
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
        raised=raised,
    )


def supplier_watch_link_verify_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    raised: supplier_watch.Raises = {}
    try:
        with supplier_watch.noted_raises(request.user, plan_id) as raised:
            supplier_watch.verify_plan_link(
                link_id,
                user=request.user,
                note=request.POST.get("verification_note", ""),
                expected_offer_fingerprint=request.POST.get(
                    "expected_offer_fingerprint", ""
                ).strip(),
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
                "پیشنهاد یا پلن در همین فاصله عوض شد و تأییدتان ثبت نشد. مقایسه‌ی "
                "جدید را ببینید و دوباره تأیید کنید."
            )
    else:
        notice = gettext("پیشنهاد برای این پلن تأیید شد.")
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
        raised=raised,
    )


def supplier_watch_link_terms_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    """Save what the customer is promised while the plan is bought from this supplier."""
    supplier_admin._require_owner(request)
    link = supplier_watch.offer_links().filter(pk=link_id).first()
    if request.method != "POST" or link is None:
        # A refused form leaves this address in the bar; opened again it is the plan's page.
        if link is None:
            raise Http404
        return supplier_admin._private(
            redirect("admin:catalog_product_supplier_watch_plan", plan_id=link.plan_id)
        )
    plan = _plan_or_404(link.plan_id)
    form = LinkTermsForm(link, plan, request.POST)
    if not form.is_valid():
        context = _build_plan_review_context(
            admin_instance, request, plan, refused_terms=(link.pk, request.POST)
        )
        return _show_plan(request, plan, context, status=400)
    notice = error = ""
    try:
        with supplier_watch.noted_raises(request.user, plan.pk) as raised:
            link = supplier_watch.set_link_terms(
                link_id, form.terms(), seen=request.POST.get("terms_mark", ""), user=request.user
            )
    except supplier_watch.WatchServiceError as exc:
        raised, error = {}, exc.message
    else:
        state = PlanWatchState.objects.get(plan=plan)
        # With none in use the last one's terms stay on the plan (`supplier_watch._follow`).
        plan = _plan_or_404(plan.pk)
        used = state.current_link_id in (None, link_id) and plan.supplier_terms == link.terms
        pattern = (
            gettext("شرایط «%(supplier)s» ذخیره شد و مشتری از همین حالا آن را می‌بیند.")
            if used
            else gettext(
                "شرایط «%(supplier)s» ذخیره شد. وقتی این پلن را از او بخرید، مشتری آن را می‌بیند."
            )
        )
        notice = pattern % {"supplier": f"\u2068{link.supplier_item.supplier.label}\u2069"}
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan.pk,
        item_id=link.supplier_item_id,
        notice=notice,
        error=error,
        link_id=link_id,
        raised=raised,
    )


def supplier_watch_hand_view(
    admin_instance: Any,
    request: HttpRequest,
    *,
    plan_id: int | None = None,
    link_id: int | None = None,
) -> HttpResponse:
    """Save a supplier the owner keeps by hand: a new one of a plan, or the one of a link."""
    supplier_admin._require_owner(request)
    link = supplier_watch.offer_links().filter(pk=link_id).first() if link_id else None
    if link is not None:
        plan_id = link.plan_id
    if plan_id is None or (link is not None and not link.supplier_item.is_by_hand):
        raise Http404
    plan = _plan_or_404(plan_id)
    if request.method != "POST":
        # A refused form leaves this address in the bar; opened again it is the plan's page.
        return supplier_admin._private(
            redirect("admin:catalog_product_supplier_watch_plan", plan_id=plan.pk)
        )
    form = HandOfferForm(link, request.POST)
    if form.is_valid():
        try:
            with supplier_watch.noted_raises(request.user, plan.pk) as raised:
                saved = (
                    supplier_watch.add_hand_link(plan.pk, form.offer(), user=request.user)
                    if link is None
                    else supplier_watch.set_hand_offer(link.pk, form.offer(), user=request.user)
                )
        except supplier_watch.WatchServiceError as exc:
            form.add_error("url", exc.message)
        else:
            text = (
                gettext("«%(supplier)s» به تأمین‌کننده‌های این پلن اضافه شد.")
                if link is None
                else gettext("قیمت و موجودی «%(supplier)s» ذخیره شد.")
            )
            return _after_link_action(
                admin_instance,
                request,
                plan_id=plan.pk,
                item_id=saved.supplier_item_id,
                notice=text % {"supplier": f"\u2068{saved.supplier_item.supplier.label}\u2069"},
                linked=saved.pk if link is None else None,
                link_id=saved.pk,
                raised=raised,
            )
    context = _build_plan_review_context(
        admin_instance, request, plan, refused_hand=(link.pk if link else None, form)
    )
    return _show_plan(request, plan, context, status=400)


def supplier_watch_plan_order_view(
    admin_instance: Any, request: HttpRequest, *, plan_id: int
) -> HttpResponse:
    """Buy a plan from the cheapest of its suppliers, or in the owner's own order."""
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    by_price = request.POST.get("order") == "price"
    plan = _plan_or_404(plan_id)
    with supplier_watch.noted_raises(request.user, plan.pk) as raised:
        supplier_watch.set_buys_cheapest(plan.pk, by_price)
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan.pk,
        item_id=None,
        notice=(
            gettext("از این به بعد، این پلن را از ارزان‌ترین تأمین‌کننده‌ی موجود می‌خرید.")
            if by_price
            else gettext("از این به بعد، این پلن را به ترتیب همین فهرست می‌خرید.")
        ),
        raised=raised,
    )


def supplier_watch_link_primary_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    raised: supplier_watch.Raises = {}
    try:
        with supplier_watch.noted_raises(request.user, plan_id) as raised:
            supplier_watch.set_primary_link(link_id)
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("تأمین‌کننده‌ی اصلی این پلن عوض شد.")
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
        raised=raised,
    )


def supplier_watch_link_move_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    raised: supplier_watch.Raises = {}
    try:
        with supplier_watch.noted_raises(request.user, plan_id) as raised:
            supplier_watch.move_plan_link(link_id, request.POST.get("direction", "").strip())
    except supplier_watch.WatchServiceError as exc:
        error = exc.message
    else:
        notice = gettext("ترتیب تأمین‌کننده‌ها عوض شد.")
    return _after_link_action(
        admin_instance,
        request,
        plan_id=plan_id,
        item_id=item_id,
        notice=notice,
        error=error,
        link_id=link_id,
        raised=raised,
    )


def supplier_watch_link_remove_view(
    admin_instance: Any, request: HttpRequest, *, link_id: int
) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    plan_id, item_id = _link_target(link_id)
    notice = error = ""
    raised: supplier_watch.Raises = {}
    try:
        with supplier_watch.noted_raises(request.user, plan_id) as raised:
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
        raised=raised,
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
    messages.success(request, gettext("این هشدار بررسی شد."))
    return supplier_admin._private(redirect(next_url))


def supplier_watch_alerts_ack_view(admin_instance: Any, request: HttpRequest) -> HttpResponse:
    supplier_admin._require_owner(request)
    if request.method != "POST":
        return supplier_admin._private(HttpResponseNotAllowed(["POST"]))
    fallback = reverse("admin:catalog_product_supplier_watch")
    next_url = supplier_admin._safe_return_url(request.POST.get("next", ""), fallback=fallback)
    up_to = request.POST.get("up_to", "")
    # As long as the longest key there can be, so the database is never asked for more.
    if up_to.isdecimal() and len(up_to) < 19 and supplier_watch.acknowledge_alerts(int(up_to)):
        messages.success(request, gettext("همه‌ی هشدارها بررسی‌شده ثبت شد."))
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
