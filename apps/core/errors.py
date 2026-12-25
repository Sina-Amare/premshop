"""Error pages Django would render in English, or without the shop around them."""

from __future__ import annotations

from django.contrib import admin
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import DisallowedHost
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseServerError,
    JsonResponse,
)
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.views import defaults

from apps.core import support

# What the panel says when it refuses, loses or rejects a request, in its own frame.
PANEL_ERRORS = {
    "forbidden": (
        _("به این صفحه دسترسی ندارید"),
        _("اگر به آن نیاز دارید، از مدیر فروشگاه بخواهید دسترسی بدهد."),
    ),
    "missing": (
        _("این صفحه را پیدا نکردیم"),
        _("از منوی کنار صفحه به بخش مورد نظرتان بروید."),
    ),
    "form": (
        _("فرم ثبت نشد"),
        _("صفحه را دوباره باز کنید و فرم را از اول پر کنید."),
    ),
}


def _in_panel(request: HttpRequest) -> bool:
    # The routed address: HostPerSide sends a panel address on the shop's host to nowhere.
    return request.path_info.startswith(reverse("admin:index"))


def _panel_error(request: HttpRequest, kind: str, status: int) -> HttpResponse:
    """The shop's frame has a cart and a customer account link, neither of which
    is for staff. Signed out (a login form whose token went stale), the page has
    only the login layout, since the sidebar would list nothing."""
    title, text = PANEL_ERRORS[kind]
    if not hasattr(request, "user"):
        request.user = AnonymousUser()
    user = request.user
    staff = user.is_active and user.is_staff
    context = {
        **admin.site.each_context(request),
        "title": title,
        "text": text,
        "code": status,
        "base_template": "admin/base_site.html" if staff else "unfold/layouts/unauthenticated.html",
    }
    return render(request, "admin/error.html", context, status=status)


def permission_denied(request: HttpRequest, exception: Exception) -> HttpResponse:
    if _in_panel(request):
        return _panel_error(request, "forbidden", 403)
    return defaults.permission_denied(request, exception)


def page_not_found(request: HttpRequest, exception: Exception) -> HttpResponse:
    if _in_panel(request):
        return _panel_error(request, "missing", 404)
    return defaults.page_not_found(request, exception)


def server_error(request: HttpRequest) -> HttpResponse:
    """500.html without a request context, so no context processor runs: the
    database or the session may be what failed, and this page must still
    render. What it prints about support is passed in and touches no table."""
    if _in_panel(request):
        return HttpResponseServerError(render_to_string("admin/500.html"))
    return HttpResponseServerError(render_to_string("500.html", {"support": support.details()}))


def bad_request(request: HttpRequest, exception: Exception) -> HttpResponse:
    """400.html without a request context, like the 500: a refused Host header or a
    malformed request must not reach `get_host()` or a table on its way to an answer.
    The panel's own page is for a host that was accepted."""
    if _in_panel(request) and not isinstance(exception, DisallowedHost):
        return _panel_error(request, "form" if request.method == "POST" else "missing", 400)
    return HttpResponseBadRequest(render_to_string("400.html", {"support": support.details()}))


def csrf_failure(request: HttpRequest, reason: str = "") -> HttpResponse:
    """Django's own view renders without a request, which would leave the
    shell without its support details and its departments. A form in the
    panel fails here too, and its way back is the panel."""
    if _in_panel(request):
        return _panel_error(request, "form", 403)
    if "application/json" in request.headers.get("Accept", ""):
        # A page opened before a sign-in in another tab. Its scripts print this sentence: the
        # cart reads `message`, the code forms `error`.
        said = "درخواستتان ثبت نشد. صفحه را دوباره باز کنید و یک بار دیگر امتحان کنید."
        return JsonResponse({"ok": False, "message": said, "error": said}, status=403)
    return render(request, "403_csrf.html", status=403)
