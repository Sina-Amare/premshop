"""Unfold's admin site, with the search palette naming things in the panel's language."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from django.contrib import admin
from django.contrib.admin import sites
from django.contrib.auth import BACKEND_SESSION_KEY, REDIRECT_FIELD_NAME
from django.core.paginator import Paginator
from django.db import models
from django.db.models import Case, IntegerField, QuerySet, Value, When
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _
from unfold.apps import DefaultAppConfig
from unfold.dataclasses import SearchResult
from unfold.overrides import FORMFIELD_OVERRIDES, FORMFIELD_OVERRIDES_INLINE
from unfold.sites import UnfoldAdminSite
from unfold.widgets import UnfoldAdminTextInputWidget

from apps.core.formatting import to_latin_digits
from apps.core.panel_dates import (
    PanelDateField,
    PanelDateInput,
    PanelSplitDateTimeField,
    PanelSplitDateTimeWidget,
)
from apps.core.panel_files import PanelFileInput
from apps.core.sessions import login_session
from apps.core.templatetags.fa import panel_name

PASSWORD_BACKEND = "apps.accounts.backends.PanelSignInBackend"  # noqa: S105  # nosec B105
PALETTE_MODEL_LIMIT = 6
# What the operator most often types is a product's name or an order's number, so these records
# come first; every other kind comes after them.
PALETTE_FIRST = ("catalog.product", "catalog.plan", "orders.order", "accounts.user")
# The field that holds the name of a record: the one whose name begins with the words typed
# stands before one that only mentions them, or was found by a near spelling.
PALETTE_NAMES = {"catalog.product": "name", "catalog.plan": "product__name"}
# A number typed whole is the record's own number, not one that happens to contain it.
PALETTE_NUMBERS = {"orders.order": "order_number"}
# The number column is a 32 bit integer: a longer run of digits is a phone or a bank reference.
PALETTE_NUMBER_LENGTH = 9
# What else a page is called by somebody who does not know its name in the menu.
PALETTE_WORDS = {
    "index": "داشبورد صفحه‌ی اصلی dashboard",
    "payments_payment_changelist": "تراکنش واریز بازپرداخت",
    "orders_review_changelist": "دیدگاه کامنت",
    "accounts_user_changelist": "مشتری مشتریان خریدار customers",
    "catalog_product_changelist": "کالا سرویس",
    "catalog_category_changelist": "دسته بندی",
    "orders_discountcode_changelist": "کوپن",
    "catalog_product_supplier_watch": "ضرر زیان موجودی",
    "catalog_banner_changelist": "اسلایدر",
    "cms_page_changelist": "قوانین",
    "orders_order_report": "فروش درآمد آمار",
    "notifications_messaging_status": "ایمیل پیامک",
}
# Core may not import the shop's own folding, so the names of pages have this small one.
_FOLDED = str.maketrans(
    {
        **dict.fromkeys("أإآ", "ا"),
        **dict.fromkeys("يىئ", "ی"),
        "ؤ": "و",
        "ۀ": "ه",
        "ك": "ک",
        "\u200c": " ",
    }
)
# A plural as people type it, half typed too: «نظرات» for «نظرها», «پلنها» for «پلن‌ها».
_PLURAL = re.compile(r"(?<=...)(?:ات?|ها?)$")


def _words(text: object) -> list[str]:
    return to_latin_digits(str(text).translate(_FOLDED).lower()).split()


def names(typed: str, text: object) -> bool:
    """Whether every word typed begins a word of the text, in one spelling for the two keyboards,
    the half-space, the hamza, the digits and the plural: «تامین کننده» finds «تأمین‌کننده‌ها»."""
    typed_words, words = [_PLURAL.sub("", word) for word in _words(typed)], _words(text)
    return bool(typed_words) and all(
        any(word.startswith(part) for word in words) for part in typed_words
    )


@dataclass
class PanelSearchResult(SearchResult):
    is_private: bool = False
    # A shortcut the operator asked for by name; it stands above everything found.
    leads: bool = False
    # A page named by the term that the menu does not hold; it follows the menu's own.
    is_page: bool = False


# Where the count a provider keeps of its own messages is shown. Order messages go by email.
PROVIDER_COUNTS = {
    "index": {"mail", "sms"},
    "core_mailattempt_changelist": {"mail"},
    "core_smsattempt_changelist": {"sms"},
    "notifications_notification_changelist": {"mail"},
}
# The first page and the lists of orders have a line of their own about a program that is off.
# These promise what it does: a message to the customer, an unpaid order that is cancelled.
PROMISES_THE_PROGRAM = {
    "orders_order_change",
    "orders_order_deliver",
    "orders_order_item_action",
    "orders_order_execute_refunds",
    "orders_order_return_transfer",
    "orders_order_record_manual_payment",
    "orders_order_undo_payment",
    "orders_order_cancel_unpaid",
    "notifications_notification_changelist",
    "core_mailattempt_changelist",
}


class PanelSite(UnfoldAdminSite):
    # Django's «-» beside the panel's own «—» read as two kinds of empty.
    empty_value_display = "—"
    # The first page has one name, in the menu and at the top of the page.
    index_title = _("خانه")

    def get_urls(self) -> list[Any]:
        # No page here links to Django's shortcut to a record's public address: products and
        # texts have links and previews of their own.
        return [url for url in super().get_urls() if getattr(url, "name", "") != "view_on_site"]

    def each_context(self, request: HttpRequest) -> dict[str, Any]:
        from apps.core import email_log, quota_notices, sms_log, workers

        context = super().each_context(request)
        # Every page starts at the same edge. Unfold centres all but the wide lists in a frame of
        # 96rem, so on a wide screen the page jumped sideways from a list to one of its rows.
        context["is_fullwidth"] = "1"
        # Unfold derives the breadcrumbs from the Django app and model, but the panel's
        # sections span both: the supply pages hang off the product admin. The path shows
        # the same permitted active item as the sidebar, so the two never disagree.
        group, item = next(
            (
                (group["title"], item)
                for group in context["sidebar_navigation"]
                for item in group["items"]
                if item["active"] and item["has_permission"]
            ),
            (None, None),
        )
        request.panel_sidebar_group = group  # type: ignore[attr-defined]
        request.panel_sidebar_item = (  # type: ignore[attr-defined]
            {
                "title": item["title"],
                "link": str(item["link"]),
                "about": item["about"],
            }
            if item
            else None
        )
        place = (request.resolver_match and request.resolver_match.url_name) or ""
        counts = PROVIDER_COUNTS.get(place, set())
        if (counts or place in PROMISES_THE_PROGRAM) and workers.is_off(workers.ORDERS):
            # Nothing reads the counts either, so the line about the program says it all.
            counts = set()
            if place in PROMISES_THE_PROGRAM:
                context["stopped_work"] = {"start_url": workers.start_url(request.user)}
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
                        and place == "core_mailattempt_changelist"
                        and "mail" in counts,
                    )
            except Exception:  # noqa: BLE001 — the panel must explain an accounting outage
                context["mail_quota"] = {"error": True, "unavailable": True}
        if request.user.is_staff and request.user.has_perm("core.view_smsattempt"):
            try:
                sms_state = sms_log.usage()
                sms_state["show_reading"] = (
                    sms_state.get("provider_enabled")
                    and place == "core_smsattempt_changelist"
                    and "sms" in counts
                )
                context["sms_quota"] = sms_state
            except Exception:  # noqa: BLE001 — the panel must explain an accounting outage
                context["sms_quota"] = {"error": True, "unavailable": True}
        context["quota_notices"] = quota_notices.notices(
            context.get("mail_quota"), context.get("sms_quota"), readings=counts
        )
        return context

    def has_permission(self, request: HttpRequest) -> bool:
        # Only a session opened by the panel's password + authenticator code flow opens
        # the panel. Any code-only session or password-only ModelBackend session stays out.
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
        """Uncached, permission-checked palette search with SQL-level per-model limits.

        In the order an operator looks for things: the order whose number was typed, the pages
        of the panel with that name, products and their plans, other orders, customers, the pages
        that list such records, the remaining records, and last what `search_callback` adds (a
        few supplier offers and the way to all of them).
        """
        started = time.time()
        raw_term = request.GET.get("s", "").strip()[:120]
        if not raw_term:
            return HttpResponse()
        app_list = admin.AdminSite.get_app_list(self, request)
        config = self._get_config("COMMAND", request)
        extras: list[SearchResult] = []
        if callback := config.get("search_callback"):
            extras = list(self._get_value(callback, request, raw_term))
        menu = self.get_sidebar_list(request)
        found: dict[str, list[SearchResult]] = {}
        search_models = self._get_value(config.get("search_models"), request)
        if search_models is True or isinstance(search_models, list | tuple):
            allowed = list(search_models) if isinstance(search_models, list | tuple) else None
            icons = {
                str(item["link"]): item.get("icon") for group in menu for item in group["items"]
            }
            found = self._found_by_model(request, raw_term, allowed, icons)
        pages, listings = self._search_sections(menu, app_list, raw_term)
        leads = [item for item in extras if getattr(item, "leads", False)]
        tasks = [item for item in extras if getattr(item, "is_page", False)]
        named: dict[str, SearchResult] = {}
        for item in (*leads, *found.pop("", []), *pages, *tasks):
            # A page found in two ways is named once, where it stands first.
            named.setdefault(item.link, item)
        results = list(named.values())
        for key in PALETTE_FIRST:
            results.extend(found.pop(key, []))
        results.extend(item for item in listings if item.link not in named)
        for rest in found.values():
            results.extend(rest)
        results.extend(item for item in extras if item not in leads and item not in tasks)
        per_page = 100
        paginator = Paginator(results, per_page)
        results_page = paginator.get_page(request.GET.get("page"))
        return TemplateResponse(
            request,
            template="unfold/helpers/command_results.html",
            context={
                "search_term": raw_term,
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

    def _search_sections(
        self, menu: list[dict[str, Any]], app_list: list[dict[str, Any]], search_term: str
    ) -> tuple[list[SearchResult], list[SearchResult]]:
        """The pages of the sidebar that the term names, and those whose records it names.

        Unfold searched the models alone, so «تعطیلی», «گزارش» or «تأمین و سود» found nothing
        and the pages it did find had other names than in the menu.
        """
        pages: list[SearchResult] = []
        listings: list[SearchResult] = []
        others = {reverse(f"{self.name}:{page}"): words for page, words in PALETTE_WORDS.items()}
        records: dict[str, str] = {
            str(model["admin_url"]): f"{model['name']} {model['object_name']}"
            for app in app_list
            for model in app["models"]
            if model.get("admin_url")
        }
        for group in menu:
            for item in group["items"]:
                link = str(item["link"])
                if not item["has_permission"]:
                    continue
                if names(search_term, f"{item['title']} {others.get(link, '')}"):
                    found = pages
                elif names(search_term, records.get(link, "")):
                    found = listings
                else:
                    continue
                found.append(
                    SearchResult(
                        title=capfirst(str(item["title"])),
                        description=str(group["title"]),
                        link=link,
                        icon=item.get("icon"),
                    )
                )
        # As with the records: the name that begins with the word typed stands first.
        pages.sort(key=lambda page: not names(search_term, _words(page.title)[0]))
        return pages, listings

    def _found_by_model(
        self,
        request: HttpRequest,
        search_term: str,
        allowed_models: list[str] | None,
        icons: dict[str, Any],
    ) -> dict[str, list[SearchResult]]:
        """What each model's own search finds, by model, with SQL-level limits, per-object
        permissions and privacy flags. The empty key holds a record whose whole number was typed."""
        allowed_set = {m.lower() for m in allowed_models} if allowed_models is not None else None
        by_model: dict[str, list[SearchResult]] = {}
        for model, model_admin in self._registry.items():
            opts = model._meta
            model_key = f"{opts.app_label}.{opts.model_name}"
            if allowed_set is not None and model_key not in allowed_set:
                continue
            if not getattr(model_admin, "search_fields", None):
                continue
            if not model_admin.has_view_or_change_permission(request):
                continue
            queryset = model_admin.get_queryset(request)
            queryset, use_distinct = model_admin.get_search_results(request, queryset, search_term)
            if use_distinct:
                queryset = queryset.distinct()
            queryset = _nearest_first(queryset, model_key, search_term)
            found = by_model.setdefault(model_key, [])
            # What kind of record it is, and nothing more: the app's name told nobody anything.
            kind = capfirst(str(opts.verbose_name))
            # The section's own icon, so the names of all rows start on one line.
            listing = reverse(f"{self.name}:{opts.app_label}_{opts.model_name}_changelist")
            icon = icons.get(listing) or "description"
            is_private = bool(getattr(model_admin, "palette_private", False))
            builder = getattr(model_admin, "palette_search_result", None)
            for obj in queryset[:PALETTE_MODEL_LIMIT]:
                if not model_admin.has_view_or_change_permission(request, obj):
                    continue
                if callable(builder):
                    result = builder(request, obj, kind)
                    if result is None:
                        continue
                else:
                    result = PanelSearchResult(
                        title=panel_name(obj),
                        description=kind,
                        link=reverse(
                            f"{self.name}:{opts.app_label}_{opts.model_name}_change",
                            args=[obj.pk],
                        ),
                        icon=icon,
                        is_private=is_private,
                    )
                is_exact = not getattr(obj, "palette_rank", 1) and model_key in PALETTE_NUMBERS
                (by_model.setdefault("", []) if is_exact else found).append(result)
        return by_model


def _nearest_first(queryset: QuerySet[Any], model_key: str, search_term: str) -> QuerySet[Any]:
    """The rows in the order they match, before the limit cuts them: the record with this very
    number, or the names that begin with the term, then those that hold it."""
    if field := PALETTE_NUMBERS.get(model_key):
        number = to_latin_digits(search_term).lstrip("#").strip()
        if not (number.isascii() and number.isdigit() and len(number) <= PALETTE_NUMBER_LENGTH):
            return queryset
        steps = [When(**{field: int(number)}, then=Value(0))]
    elif field := PALETTE_NAMES.get(model_key):
        steps = [
            When(**{f"{field}__istartswith": search_term}, then=Value(0)),
            When(**{f"{field}__icontains": search_term}, then=Value(1)),
        ]
    else:
        return queryset
    ranked = queryset.annotate(
        palette_rank=Case(*steps, default=Value(2), output_field=IntegerField())
    )
    return ranked.order_by(
        "palette_rank", *(queryset.query.order_by or queryset.model._meta.ordering)
    )


class PanelAdminConfig(DefaultAppConfig):
    """Unfold's app, installing this site where Unfold installs its own."""

    def ready(self) -> None:
        # Django says «digits» and «decimal places» of a price.
        wrong_number = {
            "max_digits": _("عدد خیلی بزرگ است."),
            "max_whole_digits": _("عدد خیلی بزرگ است."),
            "max_decimal_places": _("عدد را بدون اعشار بنویسید."),
        }
        # A number input drops Persian digits as they are typed; a text input keeps them
        # for input-format.js. Every decimal column is MoneyField, so it also gets the toman
        # preview. Set before any ModelAdmin is registered, since each copies these.
        numeric = {"inputmode": "numeric", "dir": "ltr", "data-format": "number"}
        overrides: dict[Any, Any]
        for overrides in (FORMFIELD_OVERRIDES, FORMFIELD_OVERRIDES_INLINE):
            overrides[models.IntegerField] = {"widget": UnfoldAdminTextInputWidget(numeric)}
            overrides[models.DecimalField] = {
                "widget": UnfoldAdminTextInputWidget({**numeric, "data-money": ""}),
                "error_messages": wrong_number,
            }
            # Jalali in and out, like every date the panel prints (apps/core/panel_dates.py).
            overrides[models.DateField] = {
                "form_class": PanelDateField,
                "widget": PanelDateInput,
            }
            overrides[models.DateTimeField] = dict[str, Any](
                form_class=PanelSplitDateTimeField, widget=PanelSplitDateTimeWidget
            )
            overrides[models.FileField] = {"widget": PanelFileInput}
            overrides[models.ImageField] = {"widget": PanelFileInput}
        admin.site = sites.site = PanelSite()
