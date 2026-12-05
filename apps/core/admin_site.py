"""Unfold's admin site, with the search palette naming things in the panel's language."""

from __future__ import annotations

from typing import Any

from django.contrib import admin
from django.contrib.admin import sites
from django.contrib.auth import BACKEND_SESSION_KEY
from django.db import models
from django.http import HttpRequest, HttpResponse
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
        from apps.core import email_log

        context = super().each_context(request)
        if request.user.is_active and request.user.is_staff:
            try:
                totals = email_log.usage()
                context["mail_quota"] = totals
                if totals.get("unavailable"):
                    totals["error"] = True
                    return context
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
        with login_session(request):
            return super().login(request, extra_context)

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
