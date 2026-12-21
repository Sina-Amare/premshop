"""Customers in the admin: look one up by number, correct a number, deactivate.

Read-mostly by design. Passwords are never shown or set here: a customer has
none, and staff change theirs on the panel's own password page. A customer's
number changes here, through support, because it is the account's way in.
"""

from __future__ import annotations

from typing import Any

from django import forms
from django.contrib import admin
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db.models import Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _
from unfold.forms import AuthenticationForm

from apps.accounts import services
from apps.accounts.models import User
from apps.accounts.validators import normalize_mobile_phone, phone_search_term
from apps.core import ratelimit
from apps.core.admin_delete import HideLinkRows
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.formatting import to_latin_digits, to_panel_digits
from apps.core.templatetags.fa import panel_date, panel_when


class PanelLoginForm(AuthenticationForm):
    """The panel's sign-in, with a budget of its own.

    Unfold's form underneath, which is Django's admin form with Unfold's
    styling on the two inputs.

    The panel is where every price on the shop is changed, and its sign-in was
    the one without a limit. Ten tries per number in fifteen minutes, a budget the
    shop's code form cannot spend, and thirty per IP in an hour, shared with the
    shop's sign-in. The window opens
    with the first attempt and no later guess moves it (ratelimit.hit). Staff
    sign in by phone, the account's username.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {"inputmode": "tel", "dir": "ltr", "data-format": "phone"}
        )

    def clean(self) -> dict[str, Any]:
        typed = self.cleaned_data.get("username", "")
        try:
            username = normalize_mobile_phone(typed) or typed
        except ValidationError:
            # Not a number: it matches nobody, and still costs one hash and one try.
            username = typed
        self.cleaned_data["username"] = username
        if username and (password := self.cleaned_data.get("password")):
            try:
                self.user_cache = services.authenticate_password(self.request, username, password)
            except services.RateLimited as error:
                raise ValidationError(error.message, code="rate_limited") from None
            if self.user_cache is None:
                raise self.get_invalid_login_error()
            # The password backend, never the code's: the panel lets this session in.
            self.user_cache.backend = PASSWORD_BACKEND
            self.confirm_login_allowed(self.user_cache)
        # Only a sign-in that passed. A post with no password skips the check
        # and returns cleanly too; clearing on it would undo the limit.
        if self.get_user() is not None:
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, username)
        return self.cleaned_data


admin.site.login_form = PanelLoginForm


class UserForm(forms.ModelForm):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "phone" in self.fields:
            self.fields["phone"].widget.attrs.update(
                {"inputmode": "tel", "dir": "ltr", "data-format": "phone"}
            )
        if "is_staff" in self.fields:
            # The switch alone opens nothing: the panel signs in by password only.
            self.fields["is_staff"].help_text = _(
                "ورود به پنل رمز عبور می‌خواهد و هر بخش دسترسی جداگانه دارد. هر دو فعلاً روی"
                " سرور ساخته می‌شوند، نه اینجا."
            )

    def clean_phone(self) -> str | None:
        # One normal form, as the database insists; blank is no number at all.
        return normalize_mobile_phone(self.cleaned_data.get("phone") or "") or None


class TelegramLinkedFilter(admin.SimpleListFilter):
    title = _("اتصال تلگرام")
    parameter_name = "telegram"

    def lookups(self, request: HttpRequest, model_admin: Any) -> list[tuple[str, Any]]:
        return [("yes", _("متصل")), ("no", _("متصل نیست"))]

    def queryset(self, request: HttpRequest, queryset: QuerySet[User]) -> QuerySet[User]:
        if self.value() == "yes":
            return queryset.filter(telegram_id__isnull=False)
        if self.value() == "no":
            return queryset.filter(telegram_id__isnull=True)
        return queryset


@admin.register(User)
class UserAdmin(HideLinkRows):
    form = UserForm
    list_display = [
        "number",
        "email",
        "telegram_shown",
        "is_verified",
        "joined",
        "is_active",
        "is_staff",
    ]
    # An account with no number would open only from a dash; its address opens it too.
    list_display_links = ["number", "email"]
    list_filter = ["is_verified", TelegramLinkedFilter, "is_active", "is_staff"]
    search_fields = ["phone", "email"]
    search_help_text = _("شماره‌ی موبایل، ایمیل یا نام کاربری و شناسه‌ی تلگرام")
    palette_private = True
    ordering = ["-date_joined"]
    readonly_fields = ["email", "joined", "last_seen", "is_verified"]
    fieldsets = (
        (_("حساب کاربری"), {"fields": ("phone", "is_verified", "email")}),
        (_("دسترسی"), {"fields": ("is_active", "is_staff")}),
        (_("تاریخ‌ها"), {"fields": ("joined", "last_seen")}),
    )

    def save_model(self, request: HttpRequest, obj: User, form: Any, change: bool) -> None:
        changed = set(form.changed_data) & {"phone", "is_active", "is_staff"}
        if "phone" in changed and not obj.has_usable_password():
            # Support moving a customer to a new number, after a lost SIM: a fresh
            # unusable mark changes the session hash, so whoever holds the old
            # number is signed out, and the new number is proven by its first code.
            obj.set_unusable_password()
            obj.is_verified = False
            changed |= {"password", "is_verified"}
        if changed:
            obj.save(update_fields=changed)

    # The row's link: with no number, the account's own name, so the row can still be opened.
    @admin.display(description=_("شماره‌ی موبایل"), ordering="phone")
    def number(self, obj: User) -> str:
        if obj.phone:
            return to_panel_digits(obj.phone)
        return "—" if obj.email else str(obj)

    @admin.display(description=_("تلگرام"), ordering="telegram_username")
    def telegram_shown(self, obj: User) -> str:
        if obj.telegram_username:
            return format_html('<bdi dir="ltr">@{}</bdi>', obj.telegram_username)
        if obj.telegram_id is not None:
            return format_html('<bdi dir="ltr">{}</bdi>', to_panel_digits(obj.telegram_id))
        return "—"

    @admin.display(description=_("تاریخ عضویت"), ordering="date_joined")
    def joined(self, obj: User) -> str:
        """Jalali, like every date the shop shows its operator. The page
        printed both dates as Django does, «۲۰ اکتبر ۲۰۲۶»."""
        return panel_date(obj.date_joined)

    @admin.display(description=_("آخرین ورود"))
    def last_seen(self, obj: User) -> str:
        if obj.last_login is None:
            return "—"
        return panel_when(obj.last_login)

    def render_change_form(
        self,
        request: HttpRequest,
        context: dict[str, Any],
        add: bool = False,
        change: bool = False,
        form_url: str = "",
        obj: User | None = None,
    ) -> HttpResponse:
        # A refused save has already written the typed number onto the loaded object, and the
        # title and breadcrumb print that object: they would name another account's number.
        if obj is not None and request.method == "POST":
            saved = User.objects.get(pk=obj.pk)
            context.update(original=saved, subtitle=str(saved))
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_search_results(
        self, request: HttpRequest, queryset: QuerySet[User], search_term: str
    ) -> tuple[QuerySet[User], bool]:
        raw = (search_term or "").strip()[:120]
        if not raw:
            return queryset, False
        latin = to_latin_digits(raw)
        phone_term = phone_search_term(latin)
        cond = Q(email__icontains=raw)
        if phone_term:
            cond |= Q(phone__icontains=phone_term)
        handle = raw.lstrip("@").strip()
        if handle:
            cond |= Q(telegram_username__icontains=handle)
        if latin.isascii() and latin.isdigit() and len(latin) <= 18:
            cond |= Q(telegram_id=int(latin))
        return queryset.filter(cond), False

    def has_add_permission(self, request: HttpRequest, obj: User | None = None) -> bool:
        # Accounts are created by the customer's first code, never by hand:
        # a hand-made account has an unverified address nobody proved.
        return False

    # The people permissions are for support moving a customer to a new number. A staff
    # account opens the panel, so only the owner, a superuser, changes or removes one.
    def has_change_permission(self, request: HttpRequest, obj: User | None = None) -> bool:
        return super().has_change_permission(request, obj) and not _out_of_reach(request, obj)

    def has_delete_permission(self, request: HttpRequest, obj: User | None = None) -> bool:
        # No one deletes the account they are signed in with: the one operator would lock the shop.
        own = obj is not None and obj.pk == request.user.pk
        return (
            super().has_delete_permission(request, obj)
            and not own
            and not _out_of_reach(request, obj)
        )

    def get_readonly_fields(self, request: HttpRequest, obj: User | None = None) -> list[str]:
        fields = list(super().get_readonly_fields(request, obj))
        # Who may enter the panel is the owner's call. Turning a customer off is support's,
        # as the page refusing to delete one advises; nobody does either to their own
        # account, where one click locks them out.
        if obj is not None and obj.pk == request.user.pk:
            fields += ["is_active", "is_staff"]
        elif not request.user.is_superuser:
            fields.append("is_staff")
        return fields


def _out_of_reach(request: HttpRequest, obj: User | None) -> bool:
    return obj is not None and (obj.is_staff or obj.is_superuser) and not request.user.is_superuser


# Groups are Django's role system, and this project does not have roles: there
# is one operator, and ADR-0014 parks RBAC until a second person needs a
# different view. An empty permission model on the panel's front page is a
# door to nowhere, so it is unregistered rather than left to confuse.
admin.site.unregister(Group)
