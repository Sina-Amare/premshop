"""The steps beside the product form: what is done, what is missing, and where to fill it.

A product is finished across some ten thousand pixels of form. The steps follow the order
the work happens in, and each missing thing links to the field that fixes it. They hold no
rule of their own: a saved product is read through ``Product.publish_findings``, and a
refused save through the errors the form itself gave.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from django.core.exceptions import ValidationError
from django.db import models
from django.http import HttpRequest
from django.urls import reverse
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from apps.catalog.models import (
    Plan,
    Product,
    ProductQuestion,
    ProductSection,
    ProductSpec,
)
from apps.core.formatting import to_panel_digits
from apps.core.panel_links import page_address, with_return_to

# The step a field of the product itself belongs to. Everything else is a page text.
FIELD_STEPS: dict[str, str] = {
    "name": "basics",
    "slug": "basics",
    "category": "basics",
    "additional_categories": "basics",
    "status": "publish",
    "plans": "plans",
    "delivery_type": "delivery",
    "warranty": "delivery",
    "renewable": "delivery",
    "delivery_hours": "delivery",
    "delivery_note": "delivery",
    "important_note": "delivery",
    "delivery_template": "delivery",
    "image": "media",
    "official_price_image": "media",
    "brand_colour": "media",
    "aliases": "search",
    "seo_title": "search",
    "seo_description": "search",
}


# Steps whose line still says something once they are done: how many plans, no picture yet,
# and the status. «نام و دسته‌بندی» under a finished step is only another line to read.
SPOKEN = {"plans", "media", "publish"}


@dataclass(frozen=True)
class Gap:
    """One missing or refused thing and the element that fixes it."""

    message: str
    anchor: str


@dataclass(frozen=True)
class PlanSupply:
    """One plan in the supplier step."""

    title: str
    linked: bool
    label: str
    tone: str
    url: str


@dataclass
class Step:
    key: str
    title: str
    anchor: str
    # What the step holds, said while nothing is known to be missing.
    note: str
    done: bool = False
    gaps: list[Gap] = field(default_factory=list)
    plans: list[PlanSupply] = field(default_factory=list)
    parts: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class Guide:
    heading: str
    lead: str
    steps: list[Step]
    # Counted apart from the supplier step, which publishing does not wait for.
    gap_count: int
    tone: str


def choose_supplier_url(plan: Plan, back: str) -> str:
    """The offers page asking for this plan's supplier, leading back to `back`."""
    offers = reverse("admin:catalog_product_supplier_offers")
    return with_return_to(f"{offers}?plan={plan.pk}", back)


def manage_supply_url(plan: Plan, back: str) -> str:
    return with_return_to(
        reverse("admin:catalog_product_supplier_watch_plan", kwargs={"plan_id": plan.pk}), back
    )


def _row_forms(formsets: Iterable[Any]) -> dict[tuple[type[models.Model], Any], Any]:
    """The form of each stored row."""
    return {
        (type(form.instance), form.instance.pk): form
        for formset in formsets
        for form in formset.forms
        if form.instance.pk is not None
    }


def _row_step(row: models.Model | type[models.Model]) -> str:
    model = row if isinstance(row, type) else type(row)
    return "plans" if issubclass(model, Plan) else "texts"


GROUPS: dict[type[models.Model], str] = {
    Plan: "plans-group",
    ProductSpec: "specs-group",
    ProductSection: "sections-group",
    ProductQuestion: "questions-group",
}


def _has_box(form: Any, name: str) -> bool:
    """Whether the field can be filled here. Someone who may only look gets its value as text,
    which has no id to go to."""
    return name in form.fields and name not in (form._meta.exclude or ())


def stored_gaps(product: Product, form: Any, formsets: list[Any]) -> list[tuple[str, Gap]]:
    """What publishing still needs from the stored product, by step. A gap with no box of its
    own has no anchor, and leads to its section."""
    rows = _row_forms(formsets)
    gaps = []
    for row, name, message in product.publish_findings():
        if row is product:
            anchor = f"id_{name}" if _has_box(form, name) else ""
            gaps.append((FIELD_STEPS.get(name, "texts"), Gap(message, anchor)))
            continue
        row_form = rows.get((type(row), row.pk))
        if row_form is not None and _has_box(row_form, name):
            anchor = f"id_{row_form.prefix}-{name}"
        else:
            anchor = GROUPS.get(type(row), "")
        gaps.append((_row_step(row), Gap(message, anchor)))
    return gaps


# Django's own messages, which say what is wrong and not where: «این قسمت را پر کنید.» under
# the field is clear, and twice in a list of steps it is not.
NAMELESS = {
    "required",
    "invalid",
    "invalid_choice",
    "max_length",
    "min_length",
    "max_value",
    "min_value",
    "max_digits",
    "max_decimal_places",
    "max_whole_digits",
    # This panel's own, which are read under the field for the same reason.
    "gregorian",
    "no_such_day",
    "invalid_date",
    "past",
    "not_positive",
    "changed",
    "choose_again",
}

# Where a message about the whole form leads on a product, which has this section.
WHOLE_FORM = "section-basics"


def _refusals(form: Any, name: str, row: str = "") -> list[str]:
    """The messages under one field, each naming the field, and the row it is in, where its
    words do not: «نیاز به تلگرام را مشخص کنید.» on a product of six plans names none."""
    field = form.fields.get(name)
    label = str(field.label or "") if field is not None else ""
    where = gettext("%(row)s، %(field)s") % {"row": row, "field": label} if row else label
    found = []
    for error in form.errors[name].as_data():
        for message in error.messages:
            if label and error.code in NAMELESS:
                found.append(f"{where}: {message}")
            elif row and row not in message:
                found.append(f"{row}: {message}")
            else:
                found.append(str(message))
    return found


def _box_of(form: Any, name: str) -> str:
    """The id of the box a field is typed in, which for a moment is that of its date."""
    return str(form[name].id_for_label or f"id_{form.add_prefix(name)}")


def _ask_for_files_again(form: Any) -> None:
    """A browser empties every file box of a page that comes back, and the next save would go
    without the files. One that was itself refused already says why."""
    for name in form.fields:
        if name not in form.errors and form.files.get(form.add_prefix(name)):
            again = ValidationError(_("فایل را دوباره انتخاب کنید."), "choose_again")
            form.add_error(name, again)


def refused_gaps(form: Any, formsets: list[Any]) -> list[tuple[str, Gap]]:
    """Every message a refused product form put under a field or a row, by step.

    The line under «وضعیت» is left out when it only sums up the others.
    """
    # Read before the files are asked for: they are not why the form was refused.
    only_status = not (
        form.errors.keys() - {"status"} or any(rows.total_error_count() for rows in formsets)
    )
    for sent in [form, *(row for formset in formsets for row in formset.forms)]:
        _ask_for_files_again(sent)
    gaps: list[tuple[str, Gap]] = []
    for name in form.errors:
        if name == "status":
            continue
        # A message about the whole form stands above its fields.
        step = "basics" if name == "__all__" else FIELD_STEPS.get(name, "texts")
        anchor = WHOLE_FORM if name == "__all__" else _box_of(form, name)
        gaps += [(step, Gap(message, anchor)) for message in _refusals(form, name)]
    for formset in formsets:
        step = _row_step(formset.model)
        group = f"{formset.prefix}-group"
        gaps += [(step, Gap(str(message), group)) for message in formset.non_form_errors()]
        gaps += [
            (step, Gap(message, group if name == "__all__" else _box_of(row, name)))
            for row in formset.forms
            # A row marked for deletion goes with the save, whatever is wrong in it.
            if not getattr(row, "cleaned_data", {}).get("DELETE")
            for name in row.errors
            for message in _refusals(row, name, _row_name(row))
        ]
    if only_status:
        gaps += [("publish", Gap(str(m), "id_status")) for m in form.errors.get("status", ())]
    return gaps


def refusals(form: Any, formsets: list[Any]) -> list[Gap]:
    """The same for a form that has no steps beside it, listed under «فرم ذخیره نشد»: the page
    comes back at its top, where nothing showed which of three screens of fields was wrong. A
    message about the whole form is already written there in full."""
    return [gap for _step, gap in refused_gaps(form, formsets) if gap.anchor != WHOLE_FORM]


def _row_name(form: Any) -> str:
    """A plan by its title, as typed or as stored. A new row may have none yet."""
    typed = form.data.get(f"{form.prefix}-title", "") if form.is_bound else ""
    return str(typed or getattr(form.instance, "title", "") or "").strip()


def _count(number: int, words: str) -> str:
    return words % {"count": to_panel_digits(number)}


def _steps(product: Product | None, rows: dict[type[models.Model], int]) -> list[Step]:
    """The steps in working order, each with what it holds or asks for."""
    plans = rows.get(Plan, 0)
    texts = [
        (str(_("توضیحات")), "section-description"),
        (str(_("شرایط")), "section-terms"),
        *(
            (str(label), GROUPS[model])
            for model, label in (
                (ProductSpec, _("مشخصات")),
                (ProductSection, _("بخش‌ها")),
                (ProductQuestion, _("سؤال‌ها")),
            )
            if model in rows
        ),
    ]
    steps = [
        Step("basics", gettext("مشخصات اصلی"), "section-basics", gettext("نام و دسته‌بندی")),
        Step(
            "plans",
            gettext("پلن‌ها و قیمت"),
            "plans-group",
            _count(plans, gettext("%(count)s پلن")) if plans else gettext("مدت، قیمت و موجودی"),
        ),
        Step("delivery", gettext("تحویل و گارانتی"), "section-delivery", gettext("نوع و مهلت")),
        Step(
            "texts",
            gettext("متن‌های صفحه"),
            "section-description",
            gettext("توضیح و نکات استفاده"),
            parts=texts,
        ),
        Step(
            "media",
            gettext("تصویر و رنگ"),
            "section-media",
            gettext("بدون تصویر") if product and not product.image else gettext("لوگوی محصول"),
        ),
        Step(
            "search",
            gettext("جستجو"),
            "section-aliases",
            gettext("نام فارسی در «نام‌های جستجو»"),
            parts=[
                (str(_("نام‌های جستجو")), "section-aliases"),
                (str(_("نتایج جستجو")), "section-seo"),
            ],
        ),
        Step("publish", gettext("انتشار"), "id_status", gettext("وضعیت محصول")),
    ]
    if Plan not in rows:
        steps = [step for step in steps if step.key != "plans"]
    return steps


def _supply_step(request: HttpRequest, product: Product | None, plans: list[Plan]) -> Step:
    """Whether each plan has a supplier, and the way to choose one. Owner only."""
    from apps.catalog import supplier_watch_admin

    step = Step(
        "supply",
        gettext("تأمین‌کننده‌ی پلن‌ها"),
        "plans-group",
        gettext("پس از ذخیره‌ی پلن انتخاب می‌شود"),
    )
    if product is None or not plans:
        return step
    back = page_address(request, anchor="plans-group")
    for plan in plans:
        summary = supplier_watch_admin.summarize_plan_links_light(
            plan, list(plan.supplier_links.all())
        )
        linked = bool(summary["has_links"])
        step.plans.append(
            PlanSupply(
                title=plan.title,
                linked=linked,
                label=str(summary["status_label"]) if linked else gettext("انتخاب تأمین‌کننده"),
                tone=str(summary["status_tone"]) if linked else "",
                url=(manage_supply_url if linked else choose_supplier_url)(plan, back),
            )
        )
    missing = sum(not entry.linked for entry in step.plans)
    # A tick beside «نیاز به تأیید» would say two things at once.
    step.done = all(
        entry.linked and entry.tone not in {"problem", "attention"} for entry in step.plans
    )
    step.note = _count(missing, gettext("%(count)s پلن بدون تأمین‌کننده")) if missing else ""
    return step


def _heading(
    product: Product | None, *, refused: bool, live: bool, count: int
) -> tuple[str, str, str]:
    """What the steps are for right now: the heading, one line under it, and its tone."""
    if refused:
        # The notice above the form has just asked for these to be put right.
        return gettext("ذخیره نشد"), "", "problem"
    if product is None:
        return (
            gettext("مراحل افزودن محصول"),
            gettext("می‌توانید به‌صورت «پیش‌نویس» ذخیره کنید و بعداً ادامه بدهید."),
            "",
        )
    if product.status == Product.Status.UNAVAILABLE:
        if product.page_problems():
            return gettext("مشتری صفحه‌ی این محصول را نمی‌بیند"), "", "attention"
        return (
            gettext("ناموجود"),
            gettext("مشتری صفحه‌ی محصول را می‌بیند، ولی نمی‌تواند بخرد."),
            "",
        )
    if live:
        if count:
            return (
                gettext("پیش از انتشار دوباره"),
                gettext(
                    "محصول الان روی سایت است، ولی این موارد ناقص است. اگر محصول را "
                    "از سایت بردارید، برای انتشار دوباره باید کاملشان کنید."
                ),
                "attention",
            )
        return gettext("منتشرشده"), gettext("همه‌ی موارد لازم کامل است."), "done"
    if count:
        return gettext("مانده تا انتشار"), "", "attention"
    return (
        gettext("آماده‌ی انتشار"),
        gettext("وضعیت را «منتشرشده» کنید و ذخیره را بزنید."),
        "done",
    )


def build_guide(
    request: HttpRequest, product: Product | None, form: Any, formsets: list[Any]
) -> Guide:
    """The steps for this request: a new form, a stored product, or a refused save."""
    refused = bool(form.is_bound)
    rows = {formset.model: formset.initial_form_count() for formset in formsets}
    if refused:
        gaps = refused_gaps(form, formsets)
    elif product is not None:
        gaps = stored_gaps(product, form, formsets)
    else:
        gaps = []
    steps = _steps(product, rows)
    known = {step.key for step in steps}
    for step in steps:
        step.gaps = [
            replace(gap, anchor=gap.anchor or step.anchor)
            for key, gap in gaps
            # Without the inline there is no step to stand in, and the reason still counts.
            if key == step.key or (key not in known and step.key == "basics")
        ]
        step.done = product is not None and not refused and not step.gaps
        if step.done and step.key not in SPOKEN:
            step.note = ""
    publish = steps[-1]
    if not _has_box(form, "status"):
        publish.anchor = "section-basics"
    if product is not None and not refused:
        publish.done = product.status == Product.Status.ACTIVE and not product._state.adding
        publish.note = product.get_status_display()
    if request.user.is_superuser:
        plans = [
            plan_form.instance
            for formset in formsets
            if formset.model is Plan
            for plan_form in formset.forms
            if plan_form.instance.pk is not None
        ]
        after = next((i for i, step in enumerate(steps) if step.key == "plans"), 0)
        steps.insert(after + 1, _supply_step(request, product, plans))
    heading, lead, tone = _heading(
        product,
        refused=refused,
        live=product is not None and product.is_public,
        count=len(gaps),
    )
    return Guide(heading=heading, lead=lead, steps=steps, gap_count=len(gaps), tone=tone)
