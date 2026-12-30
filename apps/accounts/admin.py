"""Customers in the admin: look one up by number, correct a number, deactivate.

Read-mostly by design. Passwords are never shown or set here: a customer has
none, and staff change theirs on the panel's own password page. A customer's
number changes here, through support, because it is the account's way in.
"""

from __future__ import annotations

from typing import Any, ClassVar, cast
from urllib.parse import urlencode

from django import forms
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.urls import reverse
from django.utils import translation
from django.utils.html import format_html
from django.utils.translation import gettext, pgettext_lazy
from django.utils.translation import gettext_lazy as _
from unfold.forms import AuthenticationForm
from unfold.widgets import INPUT_CLASSES

from apps.accounts import services, telegram
from apps.accounts.models import PanelSignInEvent, User
from apps.accounts.validators import normalize_mobile_phone, phone_search_term
from apps.catalog.admin_form import CalmFormMixin
from apps.catalog.delete_page import DeletePageMixin, Instead
from apps.core import ratelimit
from apps.core.admin import NOTHING, RecordPageMixin
from apps.core.admin_delete import HideLinkRows
from apps.core.admin_lists import ListPageMixin, yes_no_filter
from apps.core.admin_return import ReturnToAdminMixin
from apps.core.admin_site import PASSWORD_BACKEND
from apps.core.form_snapshot import KeepsNewerValues
from apps.core.formatting import panel_join, panel_moment, to_latin_digits, to_panel_digits
from apps.core.panel_links import page_address, with_return_to
from apps.core.templatetags.fa import panel_count, panel_date, panel_name, panel_when
from apps.orders.models import Order

RECENT_ORDERS = 5


class _CodeInput(forms.TextInput):
    """Text input that never echoes a submitted code back in the HTML after a failed sign-in."""

    def format_value(self, value: Any) -> None:
        return None


class PanelLoginForm(AuthenticationForm):
    """The panel's sign-in: mobile number, password, and authenticator or backup code.

    Unfold's form underneath, keeping Unfold's styling on all three inputs.
    Ten tries per number in fifteen minutes, thirty per IP in an hour, and ten
    wrong codes per day after a right password. Staff sign in by phone, the
    account's username, and every staff account needs a configured TOTP key.
    """

    otp_code = forms.CharField(
        label=_("کد احراز هویت"),
        help_text=_("کد ۶ رقمی اپلیکیشن یا یکی از کدهای پشتیبان را وارد کنید."),
        max_length=32,
        required=True,
        widget=_CodeInput(
            attrs={
                "inputmode": "numeric",
                "autocomplete": "one-time-code",
                "dir": "ltr",
                "data-format": "digits",
                "class": " ".join(INPUT_CLASSES),
            }
        ),
    )

    error_messages = {
        **AuthenticationForm.error_messages,
        "invalid_login": _("شماره‌ی موبایل، رمز عبور یا کد احراز هویت درست نیست."),
    }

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
        password = self.cleaned_data.get("password")
        otp_code = self.cleaned_data.get("otp_code")
        if username and password and otp_code:
            try:
                self.user_cache = services.authenticate_panel(
                    self.request, username, password, otp_code
                )
            except services.RateLimited as error:
                raise ValidationError(_(error.message), code="rate_limited") from None
            if self.user_cache is None:
                raise self.get_invalid_login_error()
            # Marked as password + authenticator code so older sessions cannot enter.
            self.user_cache.backend = PASSWORD_BACKEND
            self.confirm_login_allowed(self.user_cache)
        return self.cleaned_data


admin.site.login_form = PanelLoginForm


class OwnPassword(forms.CharField):
    """Asked before a change that a session left open must not make. Never part of the change, so
    the page's history does not name it."""

    def has_changed(self, initial: Any, data: Any) -> bool:
        return False


class UserForm(KeepsNewerValues):
    """The number is the way into an account and the switches the way into the shop and the panel,
    so each change asks for the password of the person making it (UserAdmin.get_form)."""

    request: ClassVar[HttpRequest]

    own_password = OwnPassword(
        label=_("رمز عبور خودتان"),
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "autocomplete": "current-password",
                "dir": "ltr",
                "class": " ".join(INPUT_CLASSES),
            }
        ),
        help_text=_("برای ذخیره‌ی تغییرها، رمزی را بنویسید که با آن وارد پنل می‌شوید."),
    )

    class Meta:
        help_texts = {
            # What a change of the number does concerns who may change it (__init__).
            "phone": "",
            # A switch, which the model's words call a box to tick. Said here and not on the field,
            # so that it also stands under a value that can only be read.
            "is_active": _("اگر غیرفعال شود، کاربر از حسابش خارج می‌شود و نمی‌تواند وارد شود."),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if "phone" in self.fields:
            self.fields["phone"].widget.attrs.update(
                {"inputmode": "tel", "dir": "ltr", "data-format": "phone"}
            )
            self.fields["phone"].help_text = (
                _(
                    "این کاربر رمز عبور دارد، پس با عوض شدن شماره از دستگاه‌هایش "
                    "خارج نمی‌شود. دفعه‌ی بعد باید با شماره‌ی جدید وارد شود. اگر "
                    "شماره را پاک کنید، دیگر نمی‌تواند وارد شود."
                )
                if self.instance.has_usable_password()
                else _(
                    "اگر شماره را عوض کنید، مشتری از همه‌ی دستگاه‌هایش خارج می‌شود، اتصال "
                    "تلگرامش قطع می‌شود و باید با شماره‌ی جدید وارد شود. اگر پاکش کنید، "
                    "دیگر نمی‌تواند وارد شود."
                )
            )
        if "is_staff" in self.fields:
            # The switch alone opens nothing: panel sign-in needs password, key and permissions.
            self.fields["is_staff"].help_text = _(
                "روشن کردن این گزینه به‌تنهایی کافی نیست. رمز عبور، کلید احراز هویت و دسترسی هر بخش "
                "روی سرور تنظیم می‌شود."
            )

    def clean_phone(self) -> str | None:
        # One normal form, as the database insists; blank is no number at all.
        phone = normalize_mobile_phone(self.cleaned_data.get("phone") or "") or None
        if phone is None and self.instance.phone and self.instance.is_staff:
            raise ValidationError(
                _("این کاربر با شماره‌ی موبایل وارد پنل می‌شود. شماره‌اش را وارد کنید.")
            )
        holder = phone and User.objects.filter(phone=phone).exclude(pk=self.instance.pk).first()
        if holder:
            raise ValidationError(self._taken_by(holder))
        return phone

    def _taken_by(self, holder: User) -> str:
        """A customer with a new number often signs in with it first, which makes a second
        account: the number is free once that one is gone."""
        # Plain text: the form's list of errors makes each one a link to its field.
        operator = cast(User, self.request.user)
        if holder.is_staff and operator.is_superuser:
            return gettext("این شماره برای حسابی ثبت شده است که وارد پنل می‌شود.")
        if holder.is_staff:
            return gettext("این شماره برای حساب دیگری ثبت شده است.")
        if holder.orders.exists():
            return gettext(
                "این شماره برای حساب دیگری ثبت شده است که سفارش دارد. دو حساب را نمی‌شود یکی کرد."
            )
        kept = LogEntry.objects.filter(user=holder).exists()
        if kept or not operator.has_perm("accounts.delete_user"):
            return gettext("این شماره برای حساب دیگری ثبت شده است.")
        return gettext(
            "این شماره برای حساب دیگری ثبت شده است که سفارشی ندارد. اگر حساب همین مشتری است، "
            "آن را در فهرست کاربران پیدا و حذف کنید، بعد این فرم را دوباره ذخیره کنید."
        )

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        if self.errors or not self.changed_data:
            return cleaned
        operator, password = cast(User, self.request.user), self.cleaned_data["own_password"]
        if not password:
            self.add_error("own_password", _("رمز عبور خودتان را وارد کنید."))
        # Not the network's tries as well: they stop guesses spread over many numbers, and this
        # number is always the operator's own.
        elif not ratelimit.hit(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, str(operator.phone)):
            self.add_error(
                "own_password",
                _("رمز عبور را ۱۰ بار اشتباه زدید. ۱۵ دقیقه صبر کنید و دوباره امتحان کنید."),
            )
        elif not operator.check_password(password):
            self.add_error("own_password", _("رمز عبور درست نیست."))
        else:
            ratelimit.reset(ratelimit.LOGIN_ATTEMPTS_PER_PHONE, str(operator.phone))
        return cleaned

    def locked_row(self) -> User:
        # As checkout and sign-in lock an account. A full lock also stops rows that only point at it.
        return User.objects.select_for_update(no_key=True).get(pk=self.instance.pk)

    def shown_value(self, row: models.Model, name: str) -> str:
        # A number is text to the database, and the panel writes it in its own digits.
        return to_panel_digits(super().shown_value(row, name))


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
class UserAdmin(DeletePageMixin, HideLinkRows, ListPageMixin, ReturnToAdminMixin, CalmFormMixin):
    form = UserForm
    change_form_template = "admin/accounts/user/change_form.html"
    delete_confirmation_template = "admin/catalog/delete_confirmation.html"
    list_display = ["number", "state", "order_count", "telegram_shown", "joined"]
    list_display_links = ["number"]
    list_filter = [
        ("is_active", yes_no_filter(_("وضعیت حساب"), _("فعال"), _("غیرفعال"))),
        (
            "is_verified",
            yes_no_filter(_("تأیید شماره‌ی موبایل"), _("تأیید شده"), _("تأیید نشده")),
        ),
        TelegramLinkedFilter,
        (
            "is_staff",
            yes_no_filter(_("دسترسی پنل"), _("دارد"), pgettext_lazy("yes or no", "ندارد")),
        ),
    ]
    main_filters = ("is_active__exact", "is_verified__exact")
    search_fields = ["phone", "email"]
    search_help_text = _("موبایل، ایمیل یا تلگرام")
    palette_private = True
    ordering = ["-date_joined"]
    readonly_fields = ["phone_state", "email", "telegram_shown", "joined", "last_seen"]
    empty_text = _("هر کسی که با شماره‌ی موبایل وارد فروشگاه شود، اینجا دیده می‌شود.")
    fieldsets = (
        (
            _("حساب کاربری"),
            {
                "classes": ("section-account",),
                "fields": ("phone", *readonly_fields),
            },
        ),
        (_("دسترسی"), {"classes": ("section-access",), "fields": ("is_active", "is_staff")}),
        (_("تأیید تغییر"), {"classes": ("section-confirm",), "fields": ("own_password",)}),
    )

    def lookup_allowed(self, lookup: str, value: Any, request: HttpRequest) -> bool:
        # As Django's own user admin: ?password__startswith= answers with one row or none, so
        # anyone who may see the list could read a stored hash character by character.
        return not lookup.startswith("password") and super().lookup_allowed(lookup, value, request)

    def get_queryset(self, request: HttpRequest) -> QuerySet[User]:
        return super().get_queryset(request).annotate(orders_total=Count("orders"))

    def get_list_display(self, request: HttpRequest) -> list[str]:
        columns = list(super().get_list_display(request))
        if not request.user.has_perm("orders.view_order"):
            columns.remove("order_count")
        return columns

    def get_fieldsets(self, request: HttpRequest, obj: User | None = None) -> Any:
        fieldsets = super().get_fieldsets(request, obj)
        if self.has_change_permission(request, obj):
            return fieldsets
        # The box writes a number in the panel's digits; read without a box, it is written here.
        (title, options), *rest, _confirm = fieldsets
        return [(title, {**options, "fields": ("phone_shown", *self.readonly_fields)}), *rest]

    def get_form(
        self, request: HttpRequest, obj: User | None = None, change: bool = False, **kwargs: Any
    ) -> type[forms.ModelForm]:
        form = super().get_form(request, obj, change=change, **kwargs)
        form.request = request  # a class of this request alone
        return form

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
        if "is_active" in changed:
            # Switched off for a lost device: switching it on again must not open that one.
            obj.end_sessions()
            telegram.cancel_link(obj)
        if "password" in changed:
            # The old number's Telegram would receive the new number's sign-in codes.
            telegram.unlink(obj)

    def construct_change_message(
        self, request: HttpRequest, form: Any, formsets: Any, add: bool = False
    ) -> list[dict[str, Any]]:
        """With the old number and the new one, as the history of a price has both, so that a slip
        can be put right."""
        message = super().construct_change_message(request, form, formsets, add)
        if "phone" in form.changed_data:
            with translation.override(None):
                label = str(form.fields["phone"].label)
                old, new = (
                    to_panel_digits(values.get("phone") or "") or "خالی"
                    for values in (form.initial, form.cleaned_data)
                )
            fields = message[0]["changed"]["fields"]
            fields[fields.index(label)] = f"{label} از {old} به {new}"
        return message

    # The row's link: the number, with the address under it. With no number the address, or
    # the account's own name, is the link itself, so every row can be opened.
    @admin.display(description=_("کاربر"), ordering="phone")
    def number(self, obj: User) -> str:
        if not obj.phone:
            return str(obj)
        phone = to_panel_digits(obj.phone)
        if not obj.email:
            return phone
        return format_html(
            '{}<bdi class="user-email" dir="ltr" translate="no">{}</bdi>', phone, obj.email
        )

    @admin.display(description=_("وضعیت حساب"), ordering="is_active")
    def state(self, obj: User) -> str:
        """In words: a cross for «no panel access» read as a fault on every customer."""
        notes = []
        if obj.is_staff:
            notes.append(gettext("دسترسی پنل"))
        if not obj.phone:
            notes.append(gettext("بدون شماره"))
        elif not obj.is_verified:
            notes.append(gettext("شماره تأیید نشده"))
        # Inside a phrase an English word starts small; Persian has no capitals to change.
        notes = [note[:1].lower() + note[1:] for note in notes]
        if not obj.is_active:
            return format_html(
                '<span class="user-off"><span class="panel-pill" data-tone="closed">{}</span> {}'
                "</span>",
                gettext("غیرفعال"),
                panel_join(notes),
            )
        return panel_join([gettext("فعال"), *notes])

    @admin.display(description=User._meta.get_field("phone").verbose_name)
    def phone_shown(self, obj: User) -> str:
        return to_panel_digits(obj.phone or "") or NOTHING

    @admin.display(description=_("تأیید شماره‌ی موبایل"))
    def phone_state(self, obj: User) -> str:
        return gettext("تأیید شده") if obj.is_verified else gettext("تأیید نشده")

    @admin.display(description=_("سفارش‌ها"), ordering="orders_total")
    def order_count(self, obj: User) -> str:
        total = getattr(obj, "orders_total", 0)
        return panel_count(total) if total else gettext("ندارد")

    @admin.display(description=_("تلگرام"), ordering="telegram_username")
    def telegram_shown(self, obj: User) -> str:
        if obj.telegram_username:
            return format_html('<bdi dir="ltr">@{}</bdi>', obj.telegram_username)
        if obj.telegram_id is not None:
            return format_html('<bdi dir="ltr">{}</bdi>', to_panel_digits(obj.telegram_id))
        return NOTHING

    @admin.display(description=_("تاریخ عضویت"), ordering="date_joined")
    def joined(self, obj: User) -> str:
        """Jalali, like every date the shop shows its operator. The page
        printed both dates as Django does, «۲۰ اکتبر ۲۰۲۶»."""
        return panel_date(obj.date_joined)

    @admin.display(description=_("آخرین ورود"))
    def last_seen(self, obj: User) -> str:
        if obj.last_login is None:
            return gettext("هنوز وارد نشده است")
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
            context["original"] = User.objects.get(pk=obj.pk)
        if obj is not None:
            context["subtitle"] = panel_name(context["original"])
        if obj is not None and request.user.has_perm("orders.view_order"):
            here = page_address(request)
            # The order list's own words for the state of an order.
            orders = self.admin_site.get_model_admin(Order)
            newest = orders.get_queryset(request).filter(user=obj).order_by("-created_at", "-pk")
            context["recent_orders"] = [
                (order, with_return_to(_order_page(order), here), orders.item_states(order))
                for order in newest[:RECENT_ORDERS]
            ]
            context["order_total"] = getattr(obj, "orders_total", 0)
            context["orders_url"] = _orders_of(context["original"])
        return super().render_change_form(request, context, add, change, form_url, obj)

    def get_deleted_objects(self, objs: Any, request: HttpRequest) -> Any:
        tree, counts, perms_needed, protected = super().get_deleted_objects(objs, request)
        # The history of a price is the lines of whoever changed it, and they go with the account.
        wrote_history = LogEntry.objects.filter(user__in=objs).exists()
        # Nobody may delete an order, so what must stay is the answer, not a missing permission.
        if not protected and not wrote_history:
            return tree, counts, perms_needed, protected
        if isinstance(objs, QuerySet):
            # Several at once: the page names the accounts that stay, each with its orders.
            holds = Q(Exists(LogEntry.objects.filter(user=OuterRef("pk"))))
            for relation in User._meta.related_objects:
                if relation.on_delete is models.PROTECT:
                    rows = relation.related_model._base_manager
                    holds |= Q(Exists(rows.filter(**{relation.field.name: OuterRef("pk")})))
            protected = list(objs.filter(holds).prefetch_related("orders"))
        else:
            if protected and not request.user.has_perm("orders.view_order"):
                # The page says that there are orders, and which ones only to who may see them.
                protected = [gettext("سفارش‌ها")]
            if wrote_history:
                protected = [*protected, gettext("تاریخچه‌ی تغییرات")]
        return tree, counts, set(), protected

    def delete_losses(self, request: HttpRequest, obj: User) -> list[str]:
        return [gettext("سبد خرید این حساب هم حذف می‌شود.")] if hasattr(obj, "cart") else []

    def delete_instead(self, request: HttpRequest, obj: User) -> Instead | None:
        if not obj.is_active:
            return None
        # A code sent to the same number makes a new account.
        return _turn_off(
            obj,
            gettext(
                "کاربر حذف‌شده می‌تواند دوباره حساب بسازد. اگر نمی‌خواهید وارد شود، "
                "«فعال» را در صفحه‌ی کاربر خاموش کنید."
            ),
        )

    def delete_blocked(self, request: HttpRequest, obj: User, blocking: int) -> Instead:
        if obj.orders.exists():
            why = gettext("از این حساب سفارش ثبت شده، برای همین حذف نمی‌شود.")
        else:
            why = gettext(
                "کارهایی که با این حساب انجام شده در تاریخچه‌ی فروشگاه ثبت است، برای همین "
                "حذف نمی‌شود."
            )
        if not obj.is_active:
            already = gettext("حساب همین حالا غیرفعال است و کاربر نمی‌تواند وارد شود.")
            return Instead(f"{why} {already}")
        instead = gettext(
            "به‌جای حذف، «فعال» را در صفحه‌ی کاربر خاموش کنید تا دیگر نتواند وارد شود."
        )
        return _turn_off(obj, f"{why} {instead}")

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


def _turn_off(user: User, text: str) -> Instead:
    page = reverse("admin:accounts_user_change", args=[user.pk])
    return Instead(text, f"{page}#id_is_active", gettext("مشاهده‌ی صفحه‌ی کاربر"))


def _order_page(order: Order) -> str:
    return reverse("admin:orders_order_change", args=[order.pk])


def _orders_of(user: User) -> str:
    """The order list narrowed to one customer, where its own search can find them."""
    name = user.phone or user.email
    if not name:
        return ""
    return f"{reverse('admin:orders_order_changelist')}?{urlencode({'tab': 'all', 'q': name})}"


def _out_of_reach(request: HttpRequest, obj: User | None) -> bool:
    return obj is not None and (obj.is_staff or obj.is_superuser) and not request.user.is_superuser


@admin.register(PanelSignInEvent)
class PanelSignInEventAdmin(RecordPageMixin, ListPageMixin):
    """Read-only panel sign-in log for staff accounts; owner-only unless view is granted."""

    list_display = ("happened_at", "account_shown", "outcome_pill", "ip_shown")
    list_filter = (
        "outcome",
        ("used_backup_code", yes_no_filter(_("با کد پشتیبان"), _("بله"), _("خیر"))),
    )
    search_fields = ("user__phone", "user__email", "ip")
    search_help_text = _("حساب یا نشانی شبکه")
    palette_private = True
    actions = None
    counted_noun = _("تلاش")
    empty_title = _("هنوز تلاشی ثبت نشده است")
    empty_text = _("تلاش‌های ورود به پنل با حساب‌های همکار اینجا ثبت می‌شود.")
    record_fields = (
        "outcome_pill",
        "account_shown",
        "ip_shown",
        "backup_used_shown",
        "happened_at",
    )

    def get_search_fields(self, request: HttpRequest) -> list[str]:
        # A number half hidden is not to be tried out in the search.
        hidden = set() if request.user.has_perm("accounts.view_user") else {"user__phone"}
        return [name for name in self.search_fields if name not in hidden]

    def get_queryset(self, request: HttpRequest) -> QuerySet[PanelSignInEvent]:
        return super().get_queryset(request).select_related("user")

    @admin.display(description=_("زمان"), ordering="created_at")
    def happened_at(self, obj: PanelSignInEvent) -> str:
        return panel_moment(obj.created_at, seconds=True)

    @admin.display(description=_("حساب"), ordering="user__phone")
    def account_shown(self, obj: PanelSignInEvent) -> str:
        return panel_name(obj.user)

    @admin.display(description=_("نتیجه"), ordering="outcome")
    def outcome_pill(self, obj: PanelSignInEvent) -> str:
        tones: dict[str, str] = {
            PanelSignInEvent.Outcome.SIGNED_IN: "done",
            PanelSignInEvent.Outcome.WRONG_PASSWORD: "problem",
            PanelSignInEvent.Outcome.WRONG_CODE: "problem",
            PanelSignInEvent.Outcome.NO_KEY: "problem",
            PanelSignInEvent.Outcome.TOO_MANY_TRIES: "attention",
        }
        tone = tones.get(obj.outcome, "closed")
        label = obj.get_outcome_display()
        if obj.used_backup_code:
            return format_html(
                '<span class="panel-pill" data-tone="{}">{}</span> <span>{}</span>',
                tone,
                label,
                gettext("با کد پشتیبان"),
            )
        return format_html('<span class="panel-pill" data-tone="{}">{}</span>', tone, label)

    @admin.display(description=_("نشانی شبکه"), ordering="ip")
    def ip_shown(self, obj: PanelSignInEvent) -> str:
        if not obj.ip:
            return NOTHING
        return format_html('<bdi dir="ltr">{}</bdi>', obj.ip)

    @admin.display(description=_("با کد پشتیبان"))
    def backup_used_shown(self, obj: PanelSignInEvent) -> str:
        return gettext("بله") if obj.used_backup_code else ""

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: PanelSignInEvent | None = None
    ) -> bool:
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: PanelSignInEvent | None = None
    ) -> bool:
        return False


# Groups are Django's role system, and this project does not have roles: there
# is one operator, and ADR-0014 parks RBAC until a second person needs a
# different view. An empty permission model on the panel's front page is a
# door to nowhere, so it is unregistered rather than left to confuse.
admin.site.unregister(Group)
