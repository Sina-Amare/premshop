"""The search and filter form above a catalogue list (templates/admin/catalog/change_list.html)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

from django import template
from django.contrib.admin.views.main import ERROR_FLAG, PAGE_VAR, SEARCH_VAR
from django.utils.translation import gettext

register = template.Library()


@dataclass(frozen=True)
class FilterChoice:
    value: str
    label: str
    chosen: bool


@dataclass
class ListFilterField:
    """One of the list's filters, as a labelled select."""

    name: str
    label: str
    chosen: bool
    choices: list[FilterChoice] = field(default_factory=list)


def filter_fields(changelist: Any) -> list[ListFilterField]:
    """The changelist's own filters as form fields.

    Django describes a choice only by the query string its link leads to. The value is read
    back from there, so any filter with one parameter can stand in the form.
    """
    fields = []
    for spec in changelist.filter_specs:
        name, choices = "", []
        for choice in spec.choices(changelist):
            query = dict(parse_qsl(str(choice["query_string"]).lstrip("?")))
            own = [key for key in spec.expected_parameters() if key in query]
            name = name or (own[0] if own else "")
            choices.append(
                FilterChoice(
                    value=query[own[0]] if own else "",
                    label=str(choice["display"]) if own else gettext("همه"),
                    chosen=bool(choice["selected"]),
                )
            )
        if name:
            chosen = any(choice.chosen and choice.value for choice in choices)
            fields.append(ListFilterField(name, str(spec.title), chosen, choices))
    return fields


@register.simple_tag
def list_tools(changelist: Any, request: Any) -> dict[str, Any]:
    """What the form above the list shows: the filters an operator uses most, the others,
    and what the address carries besides them (the order of the rows)."""
    fields = filter_fields(changelist)
    chosen_first = getattr(changelist.model_admin, "main_filters", ())
    main = sorted(
        (item for item in fields if item.name in chosen_first),
        key=lambda item: chosen_first.index(item.name),
    )
    more = [item for item in fields if item.name not in chosen_first]
    # A lone filter needs no drawer of its own.
    if len(more) == 1 or not main:
        main, more = [*main, *more], []
    shown = {item.name for item in fields} | {SEARCH_VAR, PAGE_VAR, ERROR_FLAG}
    return {
        "main": main,
        "more": more,
        "more_chosen": sum(item.chosen for item in more),
        "narrowed": bool(changelist.query) or any(item.chosen for item in fields),
        "kept": [(key, value) for key, value in request.GET.items() if key not in shown],
    }
