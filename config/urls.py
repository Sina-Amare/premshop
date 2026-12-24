import mimetypes
import os
import posixpath
import re
from collections.abc import Callable, Iterator
from functools import wraps
from pathlib import Path
from typing import Any

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBase,
    HttpResponseNotModified,
    StreamingHttpResponse,
)
from django.shortcuts import redirect
from django.templatetags.static import static as static_url
from django.urls import include, path
from django.utils._os import safe_join
from django.utils.http import http_date
from django.views.static import serve as static_serve
from django.views.static import was_modified_since

from apps.catalog.panel_guide import panel_guide_view
from apps.core import views as core_views
from config import seo


def debug_only(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """A review page, not part of the shop: a 404 in production."""

    @wraps(view)
    def guarded(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not settings.DEBUG:
            raise Http404
        return view(request, *args, **kwargs)

    return guarded


def favicon(request: HttpRequest) -> HttpResponse:
    """Browsers and crawlers ask for /favicon.ico whatever the page links to."""
    return redirect(static_url("img/favicon.ico"))


# In the panel's own namespace, which is what makes a page the panel's (on_panel).
guide = path("guide/", admin.site.admin_view(panel_guide_view), name="guide")
panel_pages, panel_app, panel_name = admin.site.urls

urlpatterns = [
    path("sitemap.xml", seo.sitemap, name="sitemap"),
    path("robots.txt", seo.robots, name="robots"),
    path("favicon.ico", favicon),
    path("", include("apps.catalog.urls")),
    path("", include("apps.cms.urls")),
    # set_language, which the operator panel's language switch posts to. Unfold
    # reverses this name on every sidebar render, so without it the whole admin
    # raises NoReverseMatch the moment SHOW_LANGUAGES is on.
    path("i18n/", include("django.conf.urls.i18n")),
    # The design system rendered, for review. Not linked from the shop.
    path("styleguide/", debug_only(core_views.styleguide), name="styleguide"),
    path("healthz", core_views.healthz, name="healthz"),
    # Development-only email previews; the view itself 404s when DEBUG is off.
    path("dev/emails/", core_views.email_preview, name="email-previews"),
    path("dev/emails/<str:name>/", core_views.email_preview, name="email-preview"),
    path("", include("apps.accounts.urls")),
    path("cart/", include("apps.cart.urls")),
    path("", include("apps.payments.urls")),
    path("", include("apps.orders.urls")),
    path(settings.ADMIN_PATH, ([guide, *panel_pages], panel_app, panel_name)),
]

handler400 = "apps.core.errors.bad_request"
handler403 = "apps.core.errors.permission_denied"
handler404 = "apps.core.errors.page_not_found"
handler500 = "apps.core.errors.server_error"


_BYTE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_RANGE_CHUNK_SIZE = 64 * 1024


def _parse_range_int(digits: str, cap: int) -> int:
    """Parse a non-negative byte offset, clamping huge values below Python's digit limit."""
    trimmed = digits.lstrip("0")
    if not trimmed:
        return 0
    if len(trimmed) > len(str(cap)):
        return cap
    return min(int(trimmed), cap)


def _iter_file_range(path: Path, start: int, length: int) -> Iterator[bytes]:
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(_RANGE_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _serve_byte_range(request: HttpRequest, candidate: Path) -> HttpResponseBase | None:
    """Serve a single GET HTTP byte range (206/416), or None to fall back to a full response."""
    if request.method != "GET":
        return None
    range_header = request.headers.get("Range")
    if not range_header:
        return None
    match = _BYTE_RANGE_RE.fullmatch(range_header.strip())
    if not match:
        return None
    start_s, end_s = match.groups()
    if not start_s and not end_s:
        return None

    statobj = candidate.stat()
    if not was_modified_since(request.META.get("HTTP_IF_MODIFIED_SINCE"), statobj.st_mtime):
        return HttpResponseNotModified()
    file_size = statobj.st_size
    last_modified = http_date(statobj.st_mtime)
    if_range = request.headers.get("If-Range")
    if if_range and if_range.strip() != last_modified:
        return None

    if file_size == 0:
        response = HttpResponse(status=416)
        response["Content-Range"] = "bytes */0"
        response["Accept-Ranges"] = "bytes"
        return response

    if not start_s:
        suffix = _parse_range_int(end_s, file_size)
        if suffix == 0:
            response = HttpResponse(status=416)
            response["Content-Range"] = f"bytes */{file_size}"
            response["Accept-Ranges"] = "bytes"
            return response
        start = max(file_size - suffix, 0)
        end = file_size - 1
    else:
        start = _parse_range_int(start_s, file_size)
        end = _parse_range_int(end_s, file_size - 1) if end_s else file_size - 1
        if start >= file_size or end < start:
            response = HttpResponse(status=416)
            response["Content-Range"] = f"bytes */{file_size}"
            response["Accept-Ranges"] = "bytes"
            return response

    length = end - start + 1
    content_type, encoding = mimetypes.guess_type(str(candidate))
    content_type = content_type or "application/octet-stream"
    partial = StreamingHttpResponse(
        _iter_file_range(candidate, start, length),
        status=206,
        content_type=content_type,
    )
    partial["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    partial["Content-Length"] = str(length)
    partial["Accept-Ranges"] = "bytes"
    partial["Last-Modified"] = last_modified
    partial["Content-Encoding"] = encoding or "identity"
    return partial


def serve_public_media(
    request: HttpRequest,
    path: str,
    document_root: str | Path | None = None,
    show_indexes: bool = False,
) -> HttpResponseBase:
    """Serve public MEDIA_ROOT files while blocking the legacy suppliers/ subtree."""
    effective_root = document_root if document_root is not None else settings.MEDIA_ROOT
    if not effective_root:
        raise Http404
    root = Path(effective_root).resolve()
    blocked = (root / "suppliers").resolve()
    normalized = posixpath.normpath(path).lstrip("/")
    try:
        candidate = Path(safe_join(str(root), normalized)).resolve()
    except ValueError as exc:
        raise Http404 from exc
    root_norm = os.path.normcase(str(root))
    blocked_norm = os.path.normcase(str(blocked))
    candidate_norm = os.path.normcase(str(candidate))
    try:
        if os.path.commonpath([root_norm, candidate_norm]) != root_norm:
            raise Http404
        if os.path.commonpath([blocked_norm, candidate_norm]) == blocked_norm:
            raise Http404
        rel_parts = candidate.relative_to(root).parts
    except ValueError as exc:
        raise Http404 from exc
    if rel_parts and rel_parts[0].casefold() == "suppliers":
        raise Http404
    if candidate.is_file():
        ranged = _serve_byte_range(request, candidate)
        if ranged is not None:
            return ranged
    response = static_serve(
        request,
        normalized,
        document_root=str(root),
        show_indexes=show_indexes,
    )
    if candidate.is_file() and response.status_code == 200:
        response.setdefault("Accept-Ranges", "bytes")
        response.setdefault("Content-Encoding", "identity")
    return response


# Product images in development only. In production the reverse proxy serves
# MEDIA_ROOT directly and this list is empty because DEBUG is False.
# Legacy supplier avatars must never be served from public media storage.
urlpatterns += static(settings.MEDIA_URL, view=serve_public_media)
