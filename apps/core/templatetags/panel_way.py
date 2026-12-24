"""Links between a form and the pages around it that keep the operator's way back."""

from __future__ import annotations

from typing import Any

from django import template
from django.contrib.admin.templatetags.admin_urls import add_preserved_filters, admin_urlquote
from django.http import HttpRequest
from django.urls import reverse
from django.utils.translation import gettext

from apps.core.panel_links import read_return_to, with_return_to
from apps.core.templatetags.fa import panel_name

register = template.Library()


@register.simple_tag(takes_context=True)
def keep_way(context: Any, url: str) -> str:
    """The address with the list's filters and the page's own ``return_to``.

    Django's tag keeps the filters alone, so a product opened from the offers and then
    from its own history forgot the offers.
    """
    address = str(add_preserved_filters(context, url))
    request = context.get("request")
    if isinstance(request, HttpRequest) and (back := read_return_to(request)):
        address = with_return_to(address, back)
    return address


@register.simple_tag(takes_context=True)
def list_address(context: Any, url: str) -> str:
    """The breadcrumb's link to a list, with the filters this page was opened from.

    The breadcrumb is drawn without the page's context, so they are read from the address.
    """
    request = context.get("request")
    filters = request.GET.get("_changelist_filters", "") if request else ""
    return f"{url}?{filters}" if filters and "?" not in str(url) else str(url)


@register.simple_tag(takes_context=True)
def way_back(context: Any) -> dict[str, str]:
    """Where a page opened from another one leads back to, and that place in words."""
    opts = context.get("opts")
    request = context.get("request")
    if context.get("is_popup"):
        return {}
    if context.get("adminform"):
        if context.get("return_url"):
            return {"url": context["return_url"], "label": context["return_label"]}
    elif (found := context.get("object")) is None:
        return {}
    else:
        opts = found._meta
        match = getattr(request, "resolver_match", None)
        if match and str(match.url_name).endswith(("_history", "_delete")):
            change = f"admin:{opts.app_label}_{opts.model_name}_change"
            address = keep_way(context, reverse(change, args=[admin_urlquote(found.pk)]))
            return {"url": address, "label": _back_to(f"\u2068{panel_name(found)}\u2069")}
    if opts is None:
        return {}
    url = reverse(f"admin:{opts.app_label}_{opts.model_name}_changelist")
    listed = getattr(request, "panel_sidebar_item", None)
    place = listed["title"] if listed else opts.verbose_name_plural
    return {"url": str(add_preserved_filters(context, url)), "label": _back_to(place)}


def _back_to(place: object) -> str:
    return gettext("بازگشت به %(place)s") % {"place": place}
