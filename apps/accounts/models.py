"""The customer account.

This is the one model in the project that must be right the first time. Django
permits swapping AUTH_USER_MODEL only while the database has no tables; once
anything holds a foreign key to it, changing it means rebuilding the schema by
hand on a live system with real orders in it. Hence the ordering rule: this
migration is 0001 of the project's history, and no other app has models yet.

The mobile number is the identity (ADR-0031): a customer signs in with it and a
code sent by SMS. Email is an optional address for order mail.
"""

from __future__ import annotations

from typing import ClassVar

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.accounts.validators import normalize_mobile_phone
from apps.core.fields import EncryptedTextField
from apps.core.formatting import shown_phone


class UserManager(BaseUserManager["User"]):
    """Creates users with a normalised phone and email and no username concept."""

    use_in_migrations = True

    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        """Lowercase the WHOLE address, not just the domain.

        Django's own normalize_email lowercases the domain only, because RFC 5321
        says the local part is case-sensitive. No mail provider a customer of this
        shop actually uses honours that.
        """
        return super().normalize_email(email or "").lower().strip()

    def _create(self, email: str, password: str | None, **extra: object) -> User:
        phone = normalize_mobile_phone(str(extra.pop("phone", None) or "")) or None
        email = self.normalize_email(email)
        if not phone and not email:
            raise ValueError("A phone number or an email address is required.")
        user = self.model(phone=phone, email=email, **extra)
        # set_password hashes; set_unusable_password marks the account code-only,
        # which is every customer's state.
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.full_clean(exclude=["password"])
        user.save(using=self._db)
        return user

    def create_user(self, email: str = "", password: str | None = None, **extra: object) -> User:
        extra.setdefault("is_staff", False)
        extra.setdefault("is_superuser", False)
        return self._create(email, password, **extra)

    def create_superuser(
        self, email: str = "", password: str | None = None, **extra: object
    ) -> User:
        extra.setdefault("is_staff", True)
        extra.setdefault("is_superuser", True)
        extra.setdefault("is_verified", True)
        if not (extra["is_staff"] and extra["is_superuser"]):
            raise ValueError("A superuser must have is_staff and is_superuser set.")
        return self._create(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    # NULL for an account with no number (one made before the phone was the
    # identity): it cannot sign in. One normal form, enforced in the database,
    # because the panel, a shell and an import reach the table without the manager.
    phone = models.CharField(
        _("شماره‌ی موبایل"),
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        help_text=_(
            "با تغییر شماره، کاربری که رمز عبور ندارد از همه‌ی دستگاه‌ها خارج می‌شود. خالی = ورود ممکن نیست."
        ),
    )

    # A contact address for order mail, never a way in, so not unique: two accounts may share one.
    email = models.EmailField(_("ایمیل"), max_length=254, blank=True, default="")
    # The account page saves an address only after a code sent to it. One that checkout saved waits
    # for its code here. Nothing is refused to an address that was never confirmed.
    email_confirmed = models.BooleanField(default=False, db_default=False, editable=False)

    # Set by any flow that proves the number receives messages: today the sign-in
    # code, which is why it doubles as verification.
    is_verified = models.BooleanField(_("شماره‌ی موبایل تأیید شده"), default=False)

    # Present in 0001 because these are part of the identity shape and belong in
    # the table that must not be redesigned. Set by the linking flow.
    telegram_id = models.BigIntegerField(_("شناسه‌ی تلگرام"), null=True, blank=True, unique=True)
    telegram_username = models.CharField(
        _("نام کاربری تلگرام"), max_length=64, blank=True, default=""
    )
    telegram_linked_at = models.DateTimeField(_("زمان اتصال تلگرام"), null=True, blank=True)

    is_active = models.BooleanField(
        _("فعال"),
        default=True,
        help_text=_("بدون تیک، کاربر از حسابش خارج می‌شود و نمی‌تواند وارد شود."),
    )
    is_staff = models.BooleanField(_("دسترسی پنل"), default=False)
    date_joined = models.DateTimeField(_("تاریخ عضویت"), default=timezone.now)
    # Part of every sign-in's mark, so a step up ends them all, on every device.
    sessions_ended = models.PositiveIntegerField(default=0, db_default=0, editable=False)

    objects: ClassVar[UserManager] = UserManager()

    USERNAME_FIELD = "phone"
    REQUIRED_FIELDS: ClassVar[list[str]] = []

    class Meta:
        verbose_name = _("کاربر")
        verbose_name_plural = _("کاربران")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(phone__isnull=True) | models.Q(phone__regex=r"^09[0-9]{9}$"),
                name="user_phone_normal_form",
            ),
        ]

    def __str__(self) -> str:
        # An account whose number moved away may have neither; a blank name is a blank link.
        name = shown_phone(self.phone) if self.phone else self.email
        return name or str(_("بدون شماره و ایمیل"))

    def get_username(self) -> str:
        # What Django signs in with, always whole; a page prints the account itself.
        return self.phone or self.email

    def clean(self) -> None:
        # One normal form for the number. Not AbstractBaseUser.clean, which writes
        # get_username() back into the phone, email and all.
        self.phone = normalize_mobile_phone(self.phone or "") or None

    def _get_session_auth_hash(self, secret: str | None = None) -> str:
        # Django's own mark, of the password alone, when nothing was ever ended.
        mark = super()._get_session_auth_hash(secret=secret)  # type: ignore[misc]
        return f"{mark}:{self.sessions_ended}" if self.sessions_ended else mark

    def end_sessions(self) -> None:
        """Sign this account out of every device, the one asking included."""
        User.objects.filter(pk=self.pk).update(sessions_ended=models.F("sessions_ended") + 1)

    def mark_verified(self) -> None:
        """Idempotent: called on every code sign-in, not just the first."""
        if not self.is_verified:
            self.is_verified = True
            self.save(update_fields=["is_verified"])


class StaffTotp(models.Model):
    """Per-staff TOTP key and hashed single-use backup codes.

    Never registered in the panel so a stolen panel session can neither read nor replace a key.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="panel_totp")
    secret = EncryptedTextField()
    last_used_step = models.BigIntegerField(null=True, blank=True)
    backup_codes = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("کلید احراز هویت پنل")
        verbose_name_plural = _("کلیدهای احراز هویت پنل")

    def __str__(self) -> str:
        return f"totp:{self.user_id}"


class PanelSignInEvent(models.Model):
    """Audit record of panel sign-in attempts for staff accounts.

    Never stores input for unknown or customer numbers, because people type passwords into the
    wrong box. Rows older than one year are purged by `clean_panel_sign_in_events`.
    """

    class Outcome(models.TextChoices):
        SIGNED_IN = "signed_in", _("ورود موفق")
        WRONG_PASSWORD = "wrong_password", _("رمز عبور نادرست")
        WRONG_CODE = "wrong_code", _("کد نادرست")
        NO_KEY = "no_key", _("بدون کلید")
        TOO_MANY_TRIES = "too_many_tries", _("تلاش بیش از حد")

    user = models.ForeignKey(User, on_delete=models.PROTECT, verbose_name=_("کاربر"))
    ip = models.GenericIPAddressField(_("نشانی شبکه"), null=True, blank=True)
    outcome = models.CharField(_("نتیجه"), max_length=20, choices=Outcome.choices)
    used_backup_code = models.BooleanField(_("با کد پشتیبان"), default=False)
    created_at = models.DateTimeField(
        _("زمان"), default=timezone.now, editable=False, db_index=True
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = _("ورود به پنل")
        verbose_name_plural = _("تاریخچه‌ی ورود به پنل")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    outcome__in=[
                        "signed_in",
                        "wrong_password",
                        "wrong_code",
                        "no_key",
                        "too_many_tries",
                    ]
                ),
                name="panel_signin_outcome_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.user_id} / {self.outcome} / {self.created_at.isoformat()}"
