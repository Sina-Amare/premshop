"""Unfold's admin site, with the search palette naming things in the panel's language."""

from __future__ import annotations

import hashlib
import time
from typing import Any

from django.contrib import admin
from django.contrib.admin import sites
from django.contrib.auth import BACKEND_SESSION_KEY, REDIRECT_FIELD_NAME
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import models
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import translation
from django.utils.encoding import force_bytes
from django.utils.http import url_has_allowed_host_and_scheme
from unfold.apps import DefaultAppConfig
from unfold.dataclasses import SearchResult
from unfold.overrides import FORMFIELD_OVERRIDES, FORMFIELD_OVERRIDES_INLINE
from unfold.sites import UnfoldAdminSite
from unfold.widgets import UnfoldAdminTextInputWidget

from apps.core.sessions import login_session

PASSWORD_BACKEND = "django.contrib.auth.backends.ModelBackend"  # noqa: S105  # nosec B105


class PanelSite(UnfoldAdminSite):
    # Django's «-» beside the panel's own «—» read as two kinds of empty.
    empty_value_display = "—"

    def each_context(self, request: HttpRequest) -> dict[str, Any]:
        from apps.core import email_log, sms_log

        context = super().each_context(request)
        # The counts belong to the mail history, so they show to whoever may read it.
        if request.user.is_staff and request.user.has_perm("core.view_mailattempt"):
            try:
                totals = email_log.usage()
                context["mail_quota"] = totals
                if totals.get("unavailable"):
                    totals["error"] = True
                else:
                    daily, monthly = totals["daily"], totals["monthly_brake"]
                    daily_limit, monthly_limit = email_log.DAILY_LIMIT, email_log.MONTHLY_LIMIT
                    exhausted = daily >= daily_limit or totals["monthly"] >= monthly_limit
                    provider_full = not exhausted and monthly >= monthly_limit
                    totals.update(
                        daily_limit=daily_limit,
                        monthly_limit=monthly_limit,
                        daily_remaining=max(0, daily_limit - daily),
                        monthly_remaining=max(0, monthly_limit - monthly),
                        warning=daily >= daily_limit * 0.8 or monthly >= monthly_limit * 0.8,
                        reserve=daily >= daily_limit - email_log.DAILY_RESERVE
                        or monthly >= monthly_limit - email_log.MONTHLY_RESERVE,
                        exhausted=exhausted,
                        provider_full=provider_full,
                        error=exhausted or provider_full or bool(totals.get("provider_error")),
                        show_reading=totals.get("provider_enabled")
                        and request.resolver_match is not None
                        and request.resolver_match.url_name == "core_mailattempt_changelist",
                    )
            except Exception:  # noqa: BLE001 — the panel must explain an accounting outage
                context["mail_quota"] = {"error": True, "unavailable": True}
        if request.user.is_staff and request.user.has_perm("core.view_smsattempt"):
            try:
                sms_state = sms_log.usage()
                sms_state["show_reading"] = (
                    request.resolver_match is not None
                    and request.resolver_match.url_name == "core_smsattempt_changelist"
                )
                context["sms_quota"] = sms_state
            except Exception:  # noqa: BLE001 — the panel must explain an accounting outage
                context["sms_quota"] = {"error": True, "unavailable": True}
        return context

    def has_permission(self, request: HttpRequest) -> bool:
        # Only the panel's own password sign-in opens the panel. A session any other
        # way in opened (a sign-in code's) stays out, even on an account made staff
        # afterwards, since a session does not change when is_staff does.
        return (
            super().has_permission(request)
            and request.session.get(BACKEND_SESSION_KEY) == PASSWORD_BACKEND
        )

    def login(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        # Django's sign-in drops an unsafe ?next= for the shop's LOGIN_REDIRECT_URL, the
        # customer's /account/; a panel sign-in belongs on the panel's home instead.
        home = reverse("admin:index", current_app=self.name)
        for method in ("GET", "POST"):
            data = getattr(request, method)
            target = data.get(REDIRECT_FIELD_NAME)
            if target is not None and not url_has_allowed_host_and_scheme(
                target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
            ):
                data = data.copy()
                data[REDIRECT_FIELD_NAME] = home
                setattr(request, method, data)
        with login_session(request):
            return super().login(request, extra_context)

    def logout(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> HttpResponse:
        # LOGOUT_REDIRECT_URL is the shop's front page; leaving the panel ends at its sign-in.
        from django.contrib.auth.views import LogoutView  # models load after this module

        request.current_app = self.name
        return LogoutView.as_view(next_page=reverse("admin:login"))(request)

    def search(
        self, request: HttpRequest, extra_context: dict[str, Any] | None = None
    ) -> TemplateResponse | HttpResponse:
        """Unfold's palette search, its cache keyed by language as well. Unfold keys the
        five-minute cache by user and term alone, so a term searched in Persian answered
        in Persian after the switch to English, and the other way round."""
        started = time.time()
        term = request.GET.get("s", "").lower()
        if not term:
            return HttpResponse()
        digest = hashlib.sha256(
            force_bytes(f"{request.user.pk}_{translation.get_language()}_{term}")
        ).hexdigest()
        key = f"panel_search_{digest}"
        results = cache.get(key)
        if not results:
            app_list = admin.AdminSite.get_app_list(self, request)
            config = self._get_config("COMMAND", request)
            results = self._search_apps(app_list, term)
            if callback := config.get("search_callback"):
                results.extend(self._get_value(callback, request, term))
            search_models = self._get_value(config.get("search_models"), request)
            if search_models is True or isinstance(search_models, list | tuple):
                allowed = list(search_models) if isinstance(search_models, list | tuple) else None
                results.extend(self._search_models(request, app_list, term, allowed))
            cache.set(key, results, timeout=5 * 60)
        per_page = 100
        paginator = Paginator(results, per_page)
        results_page = paginator.get_page(request.GET.get("page"))
        return TemplateResponse(
            request,
            template="unfold/helpers/command_results.html",
            context={
                "search_term": term,
                "page_obj": paginator,
                "results": results_page,
                "page_counter": (results_page.number - 1) * per_page,
                "execution_time": time.time() - started,
                "command_show_history": self._get_value(
                    self._get_config("COMMAND", request).get("show_history"), request
                ),
            },
            headers={"HX-Trigger": "search"},
        )

    def _search_models(
        self,
        request: HttpRequest,
        app_list: list[dict[str, Any]],
        search_term: str,
        allowed_models: list[str] | None = None,
    ) -> list[SearchResult]:
        """Unfold describes a found item as «<app label> - <model>», and the label
        is the app's code name, so every product in the Persian palette was
        «Catalog - محصول». The app's own name takes its place."""
        found = super()._search_models(request, app_list, search_term, allowed_models)
        names = {app["app_label"].capitalize(): str(app["name"]) for app in app_list}
        for result in found:
            label, _, model = result.description.partition(" - ")
            result.description = f"{names.get(label, label)} - {model}"
        return found


class PanelAdminConfig(DefaultAppConfig):
    """Unfold's app, installing this site where Unfold installs its own."""

    def ready(self) -> None:
        # A number input drops Persian digits as they are typed; a text input keeps them
        # for input-format.js. Every decimal column is MoneyField, so it also gets the toman
        # preview. Set before any ModelAdmin is registered, since each copies these.
        numeric = {"inputmode": "numeric", "dir": "ltr", "data-format": "number"}
        for overrides in (FORMFIELD_OVERRIDES, FORMFIELD_OVERRIDES_INLINE):
            overrides[models.IntegerField] = {"widget": UnfoldAdminTextInputWidget(numeric)}
            overrides[models.DecimalField] = {
                "widget": UnfoldAdminTextInputWidget({**numeric, "data-money": ""})
            }
        admin.site = sites.site = PanelSite()
