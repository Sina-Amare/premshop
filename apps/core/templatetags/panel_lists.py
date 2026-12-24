"""The parts of a panel list that are read from its changelist: the bar of search and filters,
the filters that are on, the count, the column heads and the pages
(templates/admin/change_list.html)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django import template
from django.contrib.admin.views.main import (
    ALL_VAR,
    ERROR_FLAG,
    ORDER_VAR,
    PAGE_VAR,
    SEARCH_VAR,
    ChangeList,
)
from django.core.paginator import Page, Paginator
from django.utils.text import capfirst
from django.utils.translation import gettext
from unfold.templatetags.unfold_list import result_headers

from apps.core.formatting import panel_is_english, panel_noun
from apps.core.templatetags.fa import panel_count

register = template.Library()


@register.simple_tag
def sort_address(cl: ChangeList, header: dict[str, Any]) -> str:
    """The list sorted by this column alone, and turned round on the next press.

    Django keeps every column pressed before as a further sort, so a few presses left
    arrows on several columns and an order nobody asked for.
    """
    return cl.get_query_string({ORDER_VAR: _order_of(header)})


def _order_of(header: dict[str, Any]) -> str:
    return parse_qs(urlsplit(header["url_primary"]).query)[ORDER_VAR][0].split(".")[0]


# --- The search and the filters ---------------------------------------------------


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
    choices: list[FilterChoice] = field(default_factory=list)
    is_sort: bool = False

    @property
    def chosen(self) -> FilterChoice | None:
        return next((choice for choice in self.choices if choice.chosen and choice.value), None)


@dataclass(frozen=True)
class Chip:
    """A filter that is on, and the list without it."""

    label: str
    href: str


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
            if own and own[0] != name:
                # «خالی» asks through a parameter of its own, and a select has one name.
                continue
            choices.append(
                FilterChoice(
                    value=query[own[0]] if own else "",
                    label=str(choice["display"]) if own else gettext("همه"),
                    chosen=bool(choice["selected"]),
                )
            )
        if name:
            fields.append(ListFilterField(name, capfirst(str(spec.title)), choices))
    return fields


def sort_field(changelist: Any) -> ListFilterField | None:
    """The column heads as a select: a phone shows rows without their heads, and the heads are
    where a list is sorted. A list whose rows are dragged has an order of its own."""
    if getattr(changelist.model_admin, "ordering_field", None):
        return None
    now = changelist.params.get(ORDER_VAR, "").split(".")[0]
    ways = []
    for header in result_headers(changelist):
        if header["sortable"]:
            column = _order_of(header).lstrip("-")
            for order, way in ((column, gettext("صعودی")), (f"-{column}", gettext("نزولی"))):
                label = gettext("%(column)s، %(way)s") % {"column": header["text"], "way": way}
                ways.append(FilterChoice(order, label, order == now))
    if not ways:
        return None
    ways.insert(0, FilterChoice("", gettext("پیش‌فرض"), not now))
    return ListFilterField(ORDER_VAR, gettext("مرتب‌سازی"), ways, is_sort=True)


@register.simple_tag
def list_tools(changelist: Any, request: Any) -> dict[str, Any]:
    """What the bar above the list shows: the filters an operator uses most, the others,
    and what the address carries besides them."""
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
    sort = sort_field(changelist)
    shown = {item.name for item in fields} | {SEARCH_VAR, PAGE_VAR, ERROR_FLAG}
    if sort:
        shown.add(ORDER_VAR)
    return {
        "main": main,
        "more": more,
        "more_chosen": sum(item.chosen is not None for item in more),
        "chosen": sum(item.chosen is not None for item in [*fields, *([sort] if sort else [])]),
        "sort": sort,
        "kept": [(key, value) for key, value in request.GET.items() if key not in shown],
    }


@register.simple_tag
def list_chips(changelist: Any) -> list[Chip]:
    """The search and the filters that are on, each with the way to take it off."""
    chips = []
    # A log is searched by a fingerprint, which says nothing to a reader; its page says it in words.
    if changelist.query and not getattr(changelist.model_admin, "searches_fingerprints", False):
        chips.append(
            Chip(
                gettext("جستجو: %(words)s") % {"words": changelist.query},
                list_unsearched(changelist),
            )
        )
    for item in filter_fields(changelist):
        if item.chosen:
            chips.append(
                Chip(
                    f"{item.label}: {item.chosen.label}",
                    changelist.get_query_string({item.name: None}),
                )
            )
    return chips


@register.simple_tag
def list_unsearched(changelist: Any) -> str:
    """The same list without its search; the filters stay."""
    return str(changelist.get_query_string({SEARCH_VAR: None}))


@register.simple_tag
def list_cleared(changelist: Any) -> str:
    """The same list with no search and no filter on it: its tab and its order stay."""
    on = [SEARCH_VAR, *(item.name for item in filter_fields(changelist))]
    return str(changelist.get_query_string(dict.fromkeys(on)))


# --- The count and the pages --------------------------------------------------------


@register.simple_tag
def list_count(changelist: Any) -> str:
    """«۲۲۳ محصول», and «۱۲ از ۲۲۳ محصول» while a search or a filter is on.

    English names the list first («Plans and prices: 12 of 439»), so any name fits any number.
    """
    found, whole = changelist.result_count, changelist.full_result_count
    whole = found if whole is None else whole
    names = {"name": capfirst(counted_name(changelist, 0)), "count": panel_count(found)}
    if whole == found:
        return gettext("%(count)s %(name)s") % names
    return gettext("%(count)s از %(whole)s %(name)s") % {**names, "whole": panel_count(whole)}


@register.simple_tag
def counted_name(changelist: Any, count: int) -> str:
    """The list's noun as it stands after a number: with no plural in Persian. A log counts what it
    records, not itself."""
    opts = changelist.opts
    if noun := getattr(changelist.model_admin, "counted_noun", ""):
        return str(noun)
    if not panel_is_english():
        return str(opts.verbose_name)
    return panel_noun(opts.verbose_name if count == 1 else opts.verbose_name_plural)


def _pager(paginator: Paginator[Any], now: int, address: Callable[[int], str]) -> dict[str, Any]:
    """The pages around this one, and the ones before and after it. Empty for one page."""
    last = paginator.num_pages
    if last < 2:
        return {}
    numbers = paginator.get_elided_page_range(now, on_each_side=1, on_ends=1)
    return {
        "now": now,
        "numbers": [
            {"gap": True} if number == paginator.ELLIPSIS else {"n": number, "url": address(number)}  # type: ignore[arg-type]
            for number in numbers
        ],
        "previous": address(now - 1) if now > 1 else "",
        "next": address(now + 1) if now < last else "",
    }


@register.simple_tag
def list_pager(changelist: Any) -> dict[str, Any]:
    if changelist.show_all:
        paged = changelist.get_query_string({ALL_VAR: None})
        return {"paged": paged} if changelist.multi_page else {}
    pager = _pager(
        changelist.paginator,
        changelist.page_num,
        lambda number: str(changelist.get_query_string({PAGE_VAR: number})),
    )
    if pager and changelist.can_show_all:
        pager["all"] = changelist.get_query_string({ALL_VAR: 1})
    return pager


@register.simple_tag(takes_context=True)
def page_pager(context: Any, page: Page[Any]) -> dict[str, Any]:
    """The same pages for a list that is a page of its own, under the parameter `page`."""

    def address(number: int) -> str:
        params = context["request"].GET.copy()
        # A refresh that has ended is told once, not again on every page.
        params.pop("batch", None)
        params["page"] = str(number)
        return f"?{params.urlencode()}"

    return _pager(page.paginator, page.number, address)
