"""Honest pages instead of tracebacks, the panel's language, and its own session and token."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from functools import cache
from typing import Any, cast
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user
from django.contrib.auth.middleware import AuthenticationMiddleware
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.views import redirect_to_login
from django.contrib.sessions.backends.base import UpdateError
from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.http.request import split_domain_port
from django.shortcuts import render
from django.urls import Resolver404, resolve, reverse
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.functional import SimpleLazyObject
from django.utils.http import http_date, url_has_allowed_host_and_scheme
from django.utils.translation import gettext
from redis.exceptions import RedisError

from apps.core import support
from apps.core.formatting import numbers_shown
from apps.core.observability import redact_url

logger = logging.getLogger(__name__)


class HostPerSide:
    """Once the panel has a host of its own (PANEL_URL), each side answers on its host alone:
    a page of the shop never runs in the panel's origin, where a script could read the panel
    (ADR-0037)."""

    # No route has it, with a slash at its end or without.
    NOWHERE = "/404"

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not settings.PANEL_URL:
            return self.get_response(request)
        host, _port = split_domain_port(request.get_host())
        panel_host = host == urlsplit(settings.PANEL_URL).hostname
        panel_page = f"{request.path}/".startswith(reverse("admin:index"))
        if panel_host and not panel_page and request.path != reverse("healthz"):
            # The panel's links to the shop are paths, so they lead on to the same path there.
            return HttpResponseRedirect(settings.SITE_URL + request.get_full_path())
        if panel_page and not panel_host:
            # Routed as an address nobody has, so that nothing below, from the session to the
            # missing slash, answers otherwise than for any other unknown page.
            request.path_info = self.NOWHERE
        return self.get_response(request)


class ContentSecurityPolicy:
    """The shop's pages run and load only what this host serves, so a script slipped into
    one cannot run or reach another host. The panel has a host of its own instead; the
    styleguide and the email previews are development pages."""

    POLICY = "; ".join(
        (
            "default-src 'self'",
            "script-src 'self'",
            # The orbit and the brand colours write style attributes, until S12 moves them.
            "style-src-attr 'unsafe-inline'",
            # The order pages' icons are data: SVGs, and an image runs no script.
            "img-src 'self' data:",
            "object-src 'none'",
            "base-uri 'self'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        )
    )
    # The seal's picture in the footer, once the shop has one.
    SEAL_POLICY = POLICY.replace("data:", "data: https://trustseal.enamad.ir")
    OUTSIDE = {"styleguide", "email-previews", "email-preview"}
    # A draft's preview is a page of the shop at the panel's address: its scripts run, in an
    # origin that is nobody's.
    PREVIEWS = {"catalog_product_saved", "cms_page_saved"}
    SANDBOX = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox"

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        # Routing decides, as for the session: an unrouted address is a shop 404.
        match = request.resolver_match
        if match is None or (match.namespace != "admin" and match.url_name not in self.OUTSIDE):
            policy = self.SEAL_POLICY if settings.ENAMAD_ID else self.POLICY
            response.headers.setdefault("Content-Security-Policy", policy)
        elif match.namespace == "admin" and match.url_name in self.PREVIEWS:
            response.headers["Content-Security-Policy"] = f"{self.POLICY}; {self.SANDBOX}"
            # The HTML standard refuses to open a sandboxed page that asks for same-origin here.
            response.headers["Cross-Origin-Opener-Policy"] = "unsafe-none"
        return response


class OrderPagePrivacy:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        tracking = request.path.lower().startswith("/track/")
        if tracking and response.status_code >= 400:
            retained = {
                name: response[name]
                for name in (
                    "Allow",
                    "Strict-Transport-Security",
                    "Cross-Origin-Opener-Policy",
                    "Content-Security-Policy",
                )
                if name in response
            }
            response = render(
                None,
                "orders/tracking_error.html",
                {
                    "unavailable": response.status_code >= 500,
                    "limited": response.status_code == 429,
                    "support": support.details(),
                },
                status=response.status_code,
            )
            for name, value in retained.items():
                response[name] = value
            if response.status_code == 429:
                response["Retry-After"] = "60"
        if tracking or request.path.startswith("/account/orders/"):
            patch_cache_control(
                response,
                private=True,
                no_store=True,
                no_cache=True,
                max_age=0,
                must_revalidate=True,
            )
            response["X-Robots-Tag"] = "noindex, nofollow"
            if tracking:
                response["Referrer-Policy"] = "no-referrer"
            response["X-Frame-Options"] = "DENY"
            response["X-Content-Type-Options"] = "nosniff"
            if "/delivery/" in request.path:
                response["Content-Encoding"] = "identity"
                # Never no-referrer: the page has forms, signing out among them, and under it
                # the browser posts Origin: null, which Django's CSRF check refuses.
                response["Referrer-Policy"] = "same-origin"
        return response


class RejectNul:
    """An address with a NUL in it is no page here: a 404 before anything queries.

    PostgreSQL refuses a NUL inside a string, so a slug or a search query
    carrying one reached the database and came back as a 500, on any URL. A
    cookie with one is dropped instead, before the session lookup reads it, and
    the visitor carries on without it.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        query = request.META.get("QUERY_STRING", "")
        if "\x00" in request.path or "\x00" in query or "%00" in query:
            raise Http404
        for name in [name for name, value in request.COOKIES.items() if "\x00" in value]:
            del request.COOKIES[name]
        return self.get_response(request)


class CacheUnavailableMiddleware:
    """Render a Persian 503 when Redis is unreachable, anywhere in the app.

    Login codes and every rate-limit counter live in the cache, so a Redis outage
    genuinely breaks authentication — there is no failing open here, because
    failing open would mean unlimited guesses at a six-digit code. What is NOT
    acceptable is what happened before this existed: a customer clicking "send me
    a code" and getting a Django traceback with the settings, the database URL and
    the whole environment printed down the page.

    A single process_exception hook rather than try/except in each view: the next
    step adds views too, and a guard that must be remembered is a guard that will
    be forgotten.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.get_response(request)

    def process_exception(self, request: HttpRequest, exception: Exception) -> HttpResponse | None:
        if not isinstance(exception, RedisError):
            return None
        # Loud in the log and in error tracking, quiet and honest on screen.
        logger.error(
            "cache unavailable on %s (%s)", redact_url(request.path), type(exception).__name__
        )
        # The panel's own page: the shop's would run the shop's scripts there.
        template = "admin/500.html" if on_panel(request) else "503.html"
        return render(request, template, {"code": 503}, status=503)


class PersianUnlessChosen:
    """The panel opens in Persian whatever the browser claims to prefer.

    `LocaleMiddleware` negotiates in order: language cookie, then the browser's
    Accept-Language, then LANGUAGE_CODE. Windows ships an English browser, so
    without this the operator of a Persian shop opens the panel and finds it in
    English — and the language switch the owner asked for would read as a bug
    rather than a choice.

    Dropping the header only when no cookie is set is what keeps the switch
    working: once the operator picks a language, `set_language` writes the
    cookie, this stands aside, and their choice wins on every later request.

    The choice is the panel's alone. The shop has one language, and with the
    cookie read everywhere a panel switched to English printed the product
    page's delivery type and warranty in English as well.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not on_panel(request):
            request.COOKIES.pop(settings.LANGUAGE_COOKIE_NAME, None)
        if settings.LANGUAGE_COOKIE_NAME not in request.COOKIES:
            request.META.pop("HTTP_ACCEPT_LANGUAGE", None)
        return self.get_response(request)


# The panel and the shop each keep their own session, side by side in one browser: the
# panel's lives in a cookie of its own, which the browser sends only to the panel's address,
# so signing in there signs nobody in on the shop. A path is no wall inside one origin (a
# script on a shop page could still reach the panel's pages): in production that wall is the
# panel's own host (HostPerSide, ADR-0037).
PANEL_COOKIE = "panel_session"
# The token that the panel's forms send back.
PANEL_CSRF_COOKIE = "panel_csrftoken"


def on_panel(request: HttpRequest) -> bool:
    """Whether the request goes to the panel. Routing decides, not the address alone, so a
    shop page under the panel's address would still run with the shop's session."""
    if not request.path.startswith(reverse("admin:index")):
        return False
    try:
        return resolve(request.path_info).namespace == "admin"
    except Resolver404:
        return False


class SessionPerSide(SessionMiddleware):
    """Django's session middleware, with the panel's session under its own cookie."""

    def process_request(self, request: HttpRequest) -> None:
        name = PANEL_COOKIE if on_panel(request) else settings.SESSION_COOKIE_NAME
        request.session = self.SessionStore(request.COOKIES.get(name))

    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        # Django's own, with the cookie's name and path chosen for the side.
        try:
            accessed = request.session.accessed
            modified = request.session.modified
            empty = request.session.is_empty()
        except AttributeError:
            return response
        if on_panel(request):
            name, path = PANEL_COOKIE, reverse("admin:index")
        else:
            name, path = settings.SESSION_COOKIE_NAME, settings.SESSION_COOKIE_PATH
        if name in request.COOKIES and empty:
            response.delete_cookie(
                name,
                path=path,
                domain=settings.SESSION_COOKIE_DOMAIN,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )
            need_vary_cookie = True
        else:
            need_vary_cookie = accessed
            if (modified or settings.SESSION_SAVE_EVERY_REQUEST) and not empty:
                if request.session.get_expire_at_browser_close():
                    max_age, expires = None, None
                else:
                    max_age = request.session.get_expiry_age()
                    expires = http_date(time.time() + max_age)
                if response.status_code < 500:
                    try:
                        request.session.save()
                    except UpdateError as error:
                        raise SessionInterrupted(
                            "The request's session was deleted before the request completed."
                        ) from error
                    response.set_cookie(
                        name,
                        cast(str, request.session.session_key),
                        max_age=max_age,
                        expires=expires,
                        domain=settings.SESSION_COOKIE_DOMAIN,
                        path=path,
                        secure=settings.SESSION_COOKIE_SECURE,
                        httponly=settings.SESSION_COOKIE_HTTPONLY,
                        samesite=settings.SESSION_COOKIE_SAMESITE,
                    )
                    need_vary_cookie = True
        if need_vary_cookie:
            patch_vary_headers(response, ("Cookie",))
        return response


class CsrfCookiePerSide:
    """The panel's forms carry a token of their own. A sign-in changes the token of its side,
    so with one for both a sign-in on the shop refused every form open in the panel, and what
    was typed in it was lost.

    Django's check, here and in the admin's own decorators, knows one cookie name, the one in
    the settings. On the panel's requests this stands around it and puts the panel's cookie
    under that name.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not on_panel(request):
            return self.get_response(request)
        name = settings.CSRF_COOKIE_NAME
        request.COOKIES.pop(name, None)
        if PANEL_CSRF_COOKIE in request.COOKIES:
            request.COOKIES[name] = request.COOKIES[PANEL_CSRF_COOKIE]
        response = self.get_response(request)
        if name in response.cookies:
            cookie = response.cookies.pop(name)
            cookie.set(PANEL_CSRF_COOKIE, cookie.value, cookie.coded_value)
            cookie["path"] = reverse("admin:index")
            response.cookies[PANEL_CSRF_COOKIE] = cookie
        return response


class AuthenticationPerSide(AuthenticationMiddleware):
    """The shop never runs a request as an operator. Staff sign in only at the panel, so a
    staff account's session on the shop's side is one from before the panel had its own
    cookie, or a customer's made staff since: it is ended, and the request is a visitor's."""

    def process_request(self, request: HttpRequest) -> None:
        super().process_request(request)
        if on_panel(request):
            return

        @cache
        def shop_user() -> Any:
            user = get_user(request)
            if getattr(user, "is_staff", False):
                request.session.flush()
                return AnonymousUser()
            return user

        request.user = cast(Any, SimpleLazyObject(shop_user))
        request.auser = sync_to_async(shop_user)


class NumbersPerReader:
    """On the panel, customers' and colleagues' mobile numbers are for whoever may open their
    accounts; an account is named to everybody else with half of its number hidden. Django and
    the panel print an account in lists, histories, filters and titles, so the name itself asks
    (`User.__str__`), and no page has to."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not on_panel(request):
            return self.get_response(request)
        asked = numbers_shown.set(lambda: request.user.has_perm("accounts.view_user"))
        try:
            return self.get_response(request)
        finally:
            numbers_shown.reset(asked)


class SignInBackToTheForm:
    """A form sent after the sign-in ended is not filed. Most of these addresses answer only a
    POST, so signing in leads back to the page the form stood on, not to a blank one. The
    sign-in pages check `next` again themselves."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if request.method != "POST" or response.status_code != 302:
            return response
        login = reverse("admin:login") if on_panel(request) else settings.LOGIN_URL
        if response["Location"] != redirect_to_login(request.get_full_path(), login).url:
            return response
        messages.info(
            request, gettext("درخواستتان ثبت نشد. وارد حساب کاربری شوید و دوباره امتحان کنید.")
        )
        referer = request.headers.get("Referer", "")
        if url_has_allowed_host_and_scheme(
            referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            page = urlsplit(referer)._replace(scheme="", netloc="", fragment="").geturl()
            login = redirect_to_login(page, login).url
        response["Location"] = login
        return response
