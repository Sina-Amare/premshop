"""How the catalogue's forms are laid out: sections in working order, rarely used ones folded.

A fieldset names its section with a ``section-…`` class, which is also the anchor the steps
link to, and asks to be folded with ``folded``. A folded section says on its closed line what
it holds, so nothing has to be opened to learn that it is empty.

Nothing here may import ``unfold.admin``: the template tags read this module, and Django
loads those while that one is still importing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from django.utils.text import Truncator
from django.utils.translation import gettext

from apps.catalog import supplier_watch
from apps.catalog.admin_lists import unsupplied
from apps.catalog.models import Plan, SupplierItem, SupplierSnapshot
from apps.core.formatting import (
    panel_jalali,
    panel_join,
    panel_moment,
    panel_toman,
    to_panel_digits,
)

SECTION_PREFIX = "section-"


@dataclass(frozen=True)
class FormBlock:
    """One section of a form: a fieldset, or the rows of an inline."""

    anchor: str
    fieldset: Any = None
    inline: Any = None
    # The heading's id, its own also where the section has no anchor: four sections of the plan
    # form were all announced by the name of the first.
    title_id: str = ""


@dataclass(frozen=True)
class Fold:
    """Whether a section can be closed, whether it arrives open, and its closed line."""

    foldable: bool
    is_open: bool
    note: str


def section_of(fieldset: Any) -> str:
    tokens = str(fieldset.classes or "").split()
    return next((token for token in tokens if token.startswith(SECTION_PREFIX)), "")


def form_blocks(context: dict[str, Any], order: tuple[str, ...]) -> list[FormBlock]:
    """The form's sections in `order`; whatever it does not name keeps its place at the end."""
    blocks = [
        FormBlock(
            anchor=section_of(fieldset),
            fieldset=fieldset,
            title_id=f"{section_of(fieldset) or f'section-{place}'}-title",
        )
        for place, fieldset in enumerate(context["adminform"], start=1)
    ]
    blocks += [
        FormBlock(anchor=f"{inline.formset.prefix}-group", inline=inline)
        for inline in context["inline_admin_formsets"]
    ]
    places = {anchor: place for place, anchor in enumerate(order)}
    return sorted(blocks, key=lambda block: places.get(block.anchor, len(places)))


def _filled(form: Any, name: str) -> str:
    """What the form holds for `name`: the submitted text after a refused save."""
    value = form[name].value() if name in form.fields else getattr(form.instance, name, "")
    return str(value or "").strip()


def _promo_note(form: Any) -> str:
    plan: Plan = form.instance
    if plan.promo_price is None:
        return gettext("بدون تخفیف")
    note = panel_toman(plan.promo_price)
    if plan.promo_ends_at:
        until = gettext("تا %(when)s") % {"when": panel_moment(plan.promo_ends_at)}
        return panel_join((note, until))
    return panel_join((note, gettext("بدون پایان")))


def _activation_note(form: Any) -> str:
    plan: Plan = form.instance
    if plan.input_type == Plan.InputType.UNREVIEWED:
        return gettext("هنوز مشخص نشده است")
    note = plan.get_input_type_display()
    return panel_join((note, gettext("تلگرام لازم است"))) if plan.telegram_required else note


def _own_terms_note(form: Any) -> str:
    plan: Plan = form.instance
    note = own_terms_words(plan, gettext("مثل محصول"))
    return (
        panel_join((note, gettext("شرایط تأمین‌کننده جایش را گرفته")))
        if plan.supplier_terms
        else note
    )


def own_terms_words(plan: Plan, same: str) -> str:
    """The terms a plan has of its own, in one line; ``same`` when it has none."""
    own = plan.own_terms
    if not own:
        return same
    warranty = plan.get_warranty_display()  # Empty for a number the form just refused.
    said = {
        "delivery_type": plan.get_delivery_type_display(),
        "delivery_hours": gettext("تحویل تا %(hours)s ساعت")
        % {"hours": to_panel_digits(plan.delivery_hours or "")},
        "warranty": warranty and gettext("گارانتی: %(warranty)s") % {"warranty": warranty},
        "renewable": gettext("قابل تمدید") if plan.renewable else gettext("بدون تمدید"),
    }
    return panel_join(
        said.get(name) or str(cast(Any, Plan._meta.get_field(name)).verbose_name) for name in own
    )


def _terms_note(form: Any) -> str:
    product: Any = form.instance
    parts = [
        (
            gettext("شرایط خاص بازگشت وجه دارد")
            if _filled(form, "refund_note")
            else gettext("بدون شرایط خاص بازگشت وجه")
        )
    ]
    if product.facts_checked_on:
        parts.append(
            gettext("آخرین بررسی %(date)s") % {"date": panel_jalali(product.facts_checked_on)}
        )
    return panel_join(parts)


def _aliases_note(form: Any) -> str:
    aliases = [line.strip() for line in _filled(form, "aliases").splitlines() if line.strip()]
    if not aliases:
        return gettext("هنوز نامی ننوشته‌اید")
    return Truncator(panel_join(aliases)).chars(70)


def _seo_note(form: Any) -> str:
    written = _filled(form, "seo_title")
    if not written and not _filled(form, "seo_description"):
        return gettext("خودکار، از نام و معرفی")
    return Truncator(written or gettext("توضیح اختصاصی دارد")).chars(70)


FOLD_NOTES: dict[str, Callable[[Any], str]] = {
    "section-promo": _promo_note,
    "section-activation": _activation_note,
    "section-own-terms": _own_terms_note,
    "section-terms": _terms_note,
    "section-aliases": _aliases_note,
    "section-seo": _seo_note,
}


def _needs_an_answer(section: str, form: Any) -> bool:
    """Activation details have no default anyone may rely on: they are asked at once."""
    return section == "section-activation" and form.instance.input_type == Plan.InputType.UNREVIEWED


def fold(fieldset: Any) -> Fold:
    form = fieldset.form
    if "folded" not in str(fieldset.classes or "").split():
        return Fold(foldable=False, is_open=True, note="")
    section = section_of(fieldset)
    names = [
        name
        for line in fieldset.fields
        for name in (line if isinstance(line, list | tuple) else [line])
    ]
    refused = any(name in form.errors for name in names) if form.is_bound else False
    note = FOLD_NOTES.get(section)
    return Fold(
        foldable=True,
        is_open=refused or _needs_an_answer(section, form),
        note=note(form) if note else "",
    )


def offer_in_use(plan: Plan) -> tuple[SupplierItem | None, int | None]:
    """The offer a plan is supplied from, and its cost where it can be counted in toman."""
    from apps.catalog import supplier_watch_admin

    state = getattr(plan, "watch_state", None)
    if state is not None and state.supply_state == supplier_watch.STOPPED_FOR_LOSS:
        # The cost that stopped a sale can be that of one that has run out since.
        supply = supplier_watch.supply_now(plan)
        ev = supply.current_eval if supply is not None else None
        return (ev.item, supply.cost) if supply is not None and ev is not None else (None, None)
    link = getattr(state, "current_link", None)
    if link is None:
        return None, None
    rate = supplier_watch.usdt_rate_of(supplier_watch_admin.watch_settings_from_obj(plan))
    return link.supplier_item, supplier_watch.offer_cost(link.supplier_item, rate)


def cost_source(plan: Plan) -> SupplierSnapshot | None:
    """The supplier whose price is the cost of a plan. None where the operator types the cost: no
    supplier is in use, or its price cannot be counted in toman for want of a rate."""
    offer, cost = offer_in_use(plan)
    return offer.supplier if offer is not None and cost is not None else None


def plan_facts(plan: Plan) -> list[str]:
    """The line beside a plan's name: what it sells for and whether it can be bought."""
    facts = [panel_toman(plan.effective_price)]
    if not plan.is_available:
        facts.append(gettext("فروش متوقف است"))
    elif plan.stock_quantity == 0:
        facts.append(gettext("موجودی تمام شده است"))
    elif stopped := unsupplied(plan):
        facts.append(stopped[1])
    elif plan.stock_left is None:
        facts.append(gettext("موجودی نامحدود"))
    else:
        facts.append(
            gettext("%(available)s تا مانده") % {"available": to_panel_digits(plan.stock_left)}
        )
    return facts
