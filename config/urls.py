import os
import posixpath
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.shortcuts import redirect
from django.templatetags.static import static as static_url
from django.urls import include, path
from django.utils._os import safe_join
from django.views.static import serve as static_serve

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
    path(settings.ADMIN_PATH, admin.site.urls),
]

handler400 = "apps.core.errors.bad_request"
handler403 = "apps.core.errors.permission_denied"
handler404 = "apps.core.errors.page_not_found"
handler500 = "apps.core.errors.server_error"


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
    return static_serve(
        request,
        normalized,
        document_root=str(root),
        show_indexes=show_indexes,
    )


# Product images in development only. In production the reverse proxy serves
# MEDIA_ROOT directly and this list is empty because DEBUG is False.
# Legacy supplier avatars must never be served from public media storage.
urlpatterns += static(settings.MEDIA_URL, view=serve_public_media)
