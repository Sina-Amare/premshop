from collections.abc import Callable
from functools import wraps
from typing import Any

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotFound
from django.shortcuts import redirect
from django.templatetags.static import static as static_url
from django.urls import include, path, re_path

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


def _private_media_not_found(_request: HttpRequest, **_kwargs: Any) -> HttpResponse:
    return HttpResponseNotFound()


# Product images in development only. In production the reverse proxy serves
# MEDIA_ROOT directly and this list is empty because DEBUG is False.
# Legacy supplier avatars must never be served from public media storage.
_media_prefix = settings.MEDIA_URL.lstrip("/")
if _media_prefix:
    urlpatterns.append(
        re_path(rf"^{_media_prefix}suppliers(?:/.*)?$", _private_media_not_found),
    )
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
