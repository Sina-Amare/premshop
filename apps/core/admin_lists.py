"""What every list of the panel shares: one bar for the search and the filters above the rows,
the filters that are on as chips, the count once, and a page that keeps its filters.

The page itself is templates/admin/change_list.html, which every changelist gets. Its parts
are read from the changelist by the tags in apps/core/templatetags/panel_lists.py.
"""

from __future__ import annotations

from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlencode

from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.options import IncorrectLookupParameters
from django.contrib.admin.views.main import ORDER_VAR
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Model
from django.db.models.constants import LOOKUP_SEP
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.utils.safestring import SafeString
from django.utils.translation import gettext
from unfold.admin import ModelAdmin, checkbox
from unfold.views import ChangeList

from apps.core.templatetags.fa import panel_name


class PanelChangeList(ChangeList):
    """Django's changelist, which stays on its filters when a page number runs past the end."""

    page_num: int

    def __init__(self, request: HttpRequest, *args: Any, **kwargs: Any) -> None:
        super().__init__(request, *args, **kwargs)
        self.may_change: bool = self.model_admin.has_change_permission(request)

    def get_filters(self, request: HttpRequest) -> Any:
        """What the filters above the list have not taken from the address must ask about a
        field of the record, not about a number the list works out for its rows."""
        filters = super().get_filters(request)
        try:
            for lookup in filters[2]:
                if (name := lookup.split(LOOKUP_SEP, 1)[0]) != "pk":
                    self.opts.get_field(name)
        except FieldDoesNotExist as error:
            raise IncorrectLookupParameters(error) from error
        return filters

    def get_results(self, request: HttpRequest) -> None:
        """A bookmark, or a page whose last rows were just published, names a page that is
        gone. Django answered with the whole list and no word about the lost filter; the last
        page of the same list is what was meant."""
        try:
            super().get_results(request)
        except IncorrectLookupParameters:
            pages = self.model_admin.get_paginator(request, self.queryset, self.list_per_page)
            nearest = max(1, min(self.page_num, pages.num_pages))
            if nearest == self.page_num:
                raise
            self.page_num = nearest
            super().get_results(request)

    @property
    def can_reorder(self) -> bool:
        """Whether the rows may be dragged. Saving writes the order of the rows on the page, so
        a search, another sorting or a second page would write the order of a part."""
        return bool(
            getattr(self.model_admin, "ordering_field", None)
            and self.may_change
            and not self.is_popup
            and not self.query
            and ORDER_VAR not in self.params
            and not self.multi_page
            and len(self.result_list) > 1
        )

    @property
    def note(self) -> str:
        words = getattr(self.model_admin, "list_note_for", None)
        return words(self) if words else ""


class ListPageMixin(ModelAdmin):
    """A list whose search and filters stand above it, each with its name."""

    # The filters shown without a press; the rest wait under «فیلترهای بیشتر».
    main_filters: ClassVar[tuple[str, ...]] = ()
    list_per_page = 50
    list_fullwidth = True
    # What the list counts, where that is not its own name: a log of emails counts emails.
    counted_noun: Any = ""
    # One line above the list. What it asks for needs the right to change something, so an
    # account that may only look does not see it, unless it states a fact.
    list_note: Any = ""
    list_note_is_fact = False

    @admin.display(description=ModelAdmin.action_checkbox.short_description)
    def action_checkbox(self, obj: Model) -> SafeString:
        """The tick of a row says which row: each of them was read «انتخاب مورد»."""
        name = {"aria-label": gettext("انتخاب %(name)s") % {"name": panel_name(obj)}}
        return checkbox.render(ACTION_CHECKBOX_NAME, str(obj.pk), name)

    def list_note_for(self, changelist: PanelChangeList) -> str:
        if getattr(self, "ordering_field", None) and not changelist.can_reorder:
            # The note tells how to drag the rows, and on this view of the list none can be.
            searched = changelist.may_change and changelist.query
            return gettext("برای تغییر ترتیب، جستجو را پاک کنید.") if searched else ""
        return str(self.list_note) if changelist.may_change or self.list_note_is_fact else ""

    def get_changelist(self, request: HttpRequest, **kwargs: Any) -> type[ChangeList]:
        return PanelChangeList

    def changelist_view(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        """A select left on «همه» arrives as an empty value, which Django would look up:
        no product has the status «». The address the operator keeps has none of them."""
        params = parse_qsl(request.GET.urlencode(), keep_blank_values=True)
        kept = [(key, value) for key, value in params if value.strip()]
        if request.method == "GET" and len(kept) != len(params):
            return HttpResponseRedirect(f"{request.path}?{urlencode(kept)}")
        # The browser tab names the section; Django's own title is «انتخاب سفارش برای مشاهده».
        named = {"title": self.opts.verbose_name_plural, **(extra_context or {})}
        return super().changelist_view(request, named)


def yes_no_filter(title: Any, yes: Any, no: Any) -> type[admin.BooleanFieldListFilter]:
    """A filter on a yes or no field that says what each answer means: «بله» and «خیر» did
    not say what was being asked."""

    class WordedFilter(admin.BooleanFieldListFilter):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.title = str(title)

        def choices(self, changelist: Any) -> Any:
            words = {"1": yes, "0": no}
            for choice in super().choices(changelist):
                query = dict(parse_qsl(str(choice["query_string"]).lstrip("?")))
                word = words.get(query.get(self.lookup_kwarg, ""))
                yield {**choice, "display": str(word) if word else choice["display"]}

    return WordedFilter
