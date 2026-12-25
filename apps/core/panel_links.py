"""The panel's address in a message, and links that remember where the operator came from.

A task often spans two pages: an offer is linked on the supply list, then its product
is finished on the product form. The second page carries the first one's address in
``return_to``, so finishing it leads back to the same filters, page and row.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.http import HttpRequest
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

RETURN_PARAM = "return_to"
MAX_RETURN_LENGTH = 2_000


def panel_url(name: str, *args: object) -> str:
    """A panel page's whole address, for a message that leaves the site."""
    return (settings.PANEL_URL or settings.SITE_URL) + reverse(name, args=args)


def safe_panel_path(raw: str | None, *, fallback: str = "") -> str:
    """A path inside this panel, or the fallback: never another host, scheme or app."""
    candidate = (raw or "").strip()
    if not candidate or len(candidate) > MAX_RETURN_LENGTH or not candidate.isprintable():
        return fallback
    if not url_has_allowed_host_and_scheme(candidate, allowed_hosts=None):
        return fallback
    path = urlsplit(candidate).path
    # A dot segment would leave the panel once the browser resolves it, and a browser reads a
    # backslash in the path as a slash («/admin/\..\account/»). In a search text it is only text.
    if not path.startswith(reverse("admin:index")) or "/." in path or "%" in path or "\\" in path:
        return fallback
    return candidate


def with_return_to(url: str, return_to: str) -> str:
    """The address with a checked ``return_to``, replacing one it already had."""
    parts = urlsplit(url)
    params = [
        pair for pair in parse_qsl(parts.query, keep_blank_values=True) if pair[0] != RETURN_PARAM
    ]
    target = safe_panel_path(return_to)
    if target:
        params.append((RETURN_PARAM, target))
    return urlunsplit(parts._replace(query=urlencode(params)))


def read_return_to(request: HttpRequest) -> str:
    """The checked ``return_to`` of this request, or an empty string."""
    return safe_panel_path(request.POST.get(RETURN_PARAM) or request.GET.get(RETURN_PARAM))


def page_address(request: HttpRequest, *, anchor: str = "") -> str:
    """This page's own address, for a page that has to lead back to it.

    Its filters stay. Its own way back stays too, but only one step of it: two pages
    that link to each other would otherwise wrap each address in the next one until it
    was too long to read back.
    """
    params = [
        pair
        for pair in parse_qsl(request.GET.urlencode(), keep_blank_values=True)
        if pair[0] != RETURN_PARAM
    ]
    address = f"{request.path}?{urlencode(params)}" if params else request.path
    way_back = with_return_to(read_return_to(request), "")
    return with_return_to(address, way_back) + (f"#{anchor}" if anchor else "")
