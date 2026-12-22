"""Links that remember where the operator came from.

A task often spans two pages: an offer is linked on the supply list, then its product
is finished on the product form. The second page carries the first one's address in
``return_to``, so finishing it leads back to the same filters, page and row.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.http import HttpRequest
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

RETURN_PARAM = "return_to"
MAX_RETURN_LENGTH = 2_000


def safe_panel_path(raw: str | None, *, fallback: str = "") -> str:
    """A path inside this panel, or the fallback: never another host, scheme or app."""
    candidate = (raw or "").strip()
    if not candidate or len(candidate) > MAX_RETURN_LENGTH or not candidate.isprintable():
        return fallback
    if not url_has_allowed_host_and_scheme(candidate, allowed_hosts=None):
        return fallback
    path = urlsplit(candidate).path
    # A dot segment would leave the panel once the browser resolves it.
    if not path.startswith(reverse("admin:index")) or "/." in path or "%" in path:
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
