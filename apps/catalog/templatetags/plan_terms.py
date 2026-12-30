"""What the product page promises for the chosen plan, and for each other one once it is chosen."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django import template
from django.utils.html import format_html, format_html_join

from apps.catalog.models import Plan, Product

register = template.Library()


@dataclass(frozen=True)
class Version:
    """One answer of a block of the page, and the attributes that tie it to its plans."""

    terms: Product
    attrs: str = ""


def _said(terms: Product, name: str) -> Any:
    value = getattr(terms, name)
    return value() if callable(value) else value


@register.simple_tag(takes_context=True)
def term_versions(context: Any, *fields: str) -> list[Version]:
    """The answers that `fields` have on this page, each to be printed once.

    One answer for every plan is printed plainly. Where the plans differ, all are in the page and
    only the chosen plan's is in sight; static/js/buybox.js shows another as it is chosen."""
    product: Product = context["product"]
    plans: list[Plan] = context["plans"]
    chosen = context["purchase"]["chosen"]
    shown = chosen.plan if chosen else next(iter(plans), None)
    answers: dict[tuple[Any, ...], tuple[Product, list[Plan]]] = {}
    for plan in plans:
        terms = plan.terms
        answer = tuple(_said(terms, field) for field in fields)
        answers.setdefault(answer, (terms, []))[1].append(plan)
    if not answers:
        return [Version(product)]
    if len(answers) == 1:
        return [Version(terms) for terms, _plans in answers.values()]
    return [
        Version(
            terms,
            format_html(
                ' data-plan-terms="{}"{}',
                " ".join(str(plan.pk) for plan in its_plans),
                "" if shown in its_plans else format_html(" hidden"),
            ),
        )
        for terms, its_plans in answers.values()
    ]


@register.simple_tag(takes_context=True)
def plan_term(context: Any, name: str) -> str:
    """One term in words."""
    versions = term_versions(context, name)
    if len(versions) == 1:
        return format_html("{}", _said(versions[0].terms, name))
    return format_html_join(
        "", "<span{}>{}</span>", ((each.attrs, _said(each.terms, name)) for each in versions)
    )
