from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import to_panel_digits


class MailAttempt(models.Model):
    class Status(models.TextChoices):
        IN_FLIGHT = "in_flight", _("در حال ارسال")
        ACCEPTED = "accepted", _("سرویس ایمیل پذیرفت")
        REJECTED = "rejected", _("ارسال ناموفق")
        UNCERTAIN = "uncertain", _("نتیجه نامشخص")
        BLOCKED = "blocked", _("سهمیه پر بود")

    template = models.CharField(
        _("نوع ایمیل"),
        max_length=64,
        # Every email the shop sends (core.views.EMAIL_PREVIEWS), the order ones named as in
        # the order messages; the first five are older kinds that earlier rows may carry.
        choices=[
            ("otp_code", _("کد ورود")),
            ("password_reset", _("کد بازیابی رمز عبور")),
            ("signin_alert", _("خبر ورود با کد")),
            ("password_changed", _("خبر تغییر رمز عبور")),
            ("item_delivered", _("خبر تحویل سفارش")),
            ("purchase_confirmation", _("ثبت سفارش")),
            ("payment_confirmed", _("تأیید پرداخت")),
            ("payment_undone", _("لغو ثبت پرداخت")),
            ("input_requested", _("درخواست اطلاعات")),
            ("input_reminder", _("یادآوری اطلاعات")),
            ("input_final_warning", _("آخرین یادآوری اطلاعات")),
            ("delivery_completed", _("تحویل محصول")),
            ("delivery_code", _("کد دیدن اطلاعات تحویل")),
            ("account_email", _("کد تأیید ایمیل")),
            ("customer_claim", _("درخواست تعویض مشتری")),
            ("replacement_rejected", _("رد درخواست تعویض")),
            ("supply_delayed", _("تغییر مهلت تحویل")),
            ("item_cancelled", _("لغو خرید")),
            ("item_refunded", _("واریز بازپرداخت")),
            ("refund_returned", _("برگشت واریز بازپرداخت")),
            ("renewal_reminder", _("یادآوری تمدید")),
            ("telegram_changed", _("خبر تغییر تلگرام")),
            ("sms_budget", _("هشدار سقف پیامک")),
            ("panel_signin", _("هشدار ورود به پنل")),
            ("many_openings", _("هشدار باز شدن اطلاعات محرمانه")),
        ],
    )
    recipient_hash = models.CharField(_("اثر انگشت گیرنده"), max_length=64, db_index=True)
    created_at = models.DateTimeField(_("زمان درخواست"), default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(_("زمان ثبت نتیجه"), null=True)
    status = models.CharField(_("نتیجه"), max_length=12, choices=Status, default=Status.IN_FLIGHT)
    error_type = models.CharField(_("نوع خطا"), max_length=64, blank=True)
    smtp_code = models.PositiveSmallIntegerField(_("کد پاسخ SMTP"), null=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = _("سابقه‌ی ارسال ایمیل")
        verbose_name_plural = _("سابقه‌ی ارسال ایمیل‌ها")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["in_flight", "accepted", "rejected", "uncertain", "blocked"]
                ),
                name="mail_attempt_known_status",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_template_display()} {to_panel_digits(self.pk)}"


class MailCycleReading(models.Model):
    class Outcome(models.TextChoices):
        READ = "read"
        FAILED = "failed"

    started_at = models.DateTimeField(db_index=True)
    read_at = models.DateTimeField()
    cycle_start = models.DateTimeField(null=True)
    used = models.PositiveIntegerField(null=True)
    allowance = models.PositiveIntegerField(null=True)
    local_used = models.PositiveIntegerField(null=True)
    outcome = models.CharField(max_length=6, choices=Outcome, default=Outcome.READ)

    class Meta:
        indexes = [models.Index(fields=["cycle_start", "-started_at"])]

    def __str__(self) -> str:
        return f"{self.read_at.isoformat()} · {self.outcome}"


class SmsAttempt(models.Model):
    class Kind(models.TextChoices):
        LOGIN_CODE = "login_code", _("کد ورود")
        DELIVERY_CODE = "delivery_code", _("کد دیدن اطلاعات تحویل")
        PROVIDER_SYNC = "provider_sync", _("گزارش سرویس پیامک")

    class Mode(models.TextChoices):
        VERIFY = "verify", _("قالب خدماتی")
        BULK = "bulk", _("خط اختصاصی")
        UNKNOWN = "unknown", _("نامشخص")

    class Status(models.TextChoices):
        IN_FLIGHT = "in_flight", _("در حال ارسال")
        ACCEPTED = "accepted", _("سرویس پیامک پذیرفت")
        REJECTED = "rejected", _("ارسال ناموفق")
        UNCERTAIN = "uncertain", _("نتیجه نامشخص")
        BLOCKED = "blocked", _("سقف روزانه پر بود")

    class DeliveryState(models.IntegerChoices):
        DELIVERED = 1, _("رسیده به گوشی")
        UNDELIVERED = 2, _("نرسیده به گوشی")
        PROCESSING = 3, _("در صف مخابرات")
        NOT_REACHED_TELECOM = 4, _("نرسیده به مخابرات")
        REACHED_TELECOM = 5, _("رسیده به مخابرات")
        FAILED = 6, _("خطای ارسال")
        BLACKLISTED = 7, _("لیست سیاه مخابرات")

    kind = models.CharField(_("نوع پیامک"), max_length=24, choices=Kind)
    mode = models.CharField(_("روش ارسال"), max_length=12, choices=Mode, default=Mode.UNKNOWN)
    recipient_hash = models.CharField(
        _("اثر انگشت گیرنده"), max_length=64, db_index=True, blank=True
    )
    created_at = models.DateTimeField(_("زمان درخواست"), default=timezone.now, db_index=True)
    completed_at = models.DateTimeField(_("زمان ثبت نتیجه"), null=True, blank=True)
    status = models.CharField(_("نتیجه"), max_length=12, choices=Status, default=Status.IN_FLIGHT)
    http_status = models.PositiveSmallIntegerField(_("کد پاسخ HTTP"), null=True, blank=True)
    provider_status = models.SmallIntegerField(_("کد پاسخ SMS.ir"), null=True, blank=True)
    message_id = models.BigIntegerField(_("شناسه‌ی پیامک"), null=True, blank=True)
    delivery_state = models.PositiveSmallIntegerField(
        _("وضعیت تحویل"), choices=DeliveryState, null=True, blank=True
    )
    delivery_at = models.DateTimeField(_("زمان تحویل"), null=True, blank=True)
    cost = models.DecimalField(
        _("هزینه (اعتبار)"), max_digits=8, decimal_places=2, null=True, blank=True
    )

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = _("سابقه‌ی ارسال پیامک")
        verbose_name_plural = _("سابقه‌ی ارسال پیامک‌ها")
        indexes = [models.Index(fields=["created_at", "status"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(kind__in=["login_code", "delivery_code", "provider_sync"]),
                name="sms_attempt_known_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(mode__in=["verify", "bulk", "unknown"]),
                name="sms_attempt_known_mode",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=["in_flight", "accepted", "rejected", "uncertain", "blocked"]
                ),
                name="sms_attempt_known_status",
            ),
            models.CheckConstraint(
                condition=models.Q(delivery_state__isnull=True)
                | models.Q(delivery_state__in=[1, 2, 3, 4, 5, 6, 7]),
                name="sms_attempt_known_delivery_state",
            ),
            models.UniqueConstraint(
                fields=["message_id"],
                condition=models.Q(message_id__isnull=False),
                name="sms_attempt_unique_message_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {to_panel_digits(self.pk)}"


class SmsCreditReading(models.Model):
    class Outcome(models.TextChoices):
        READ = "read"
        FAILED = "failed"

    class ArchiveOutcome(models.TextChoices):
        READ = "read"
        PAUSED = "paused"
        PARTIAL = "partial"
        FAILED = "failed"

    started_at = models.DateTimeField(db_index=True)
    read_at = models.DateTimeField()
    credit = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    outcome = models.CharField(max_length=6, choices=Outcome, default=Outcome.READ)
    live_outcome = models.CharField(max_length=6, choices=Outcome, blank=True, default="")
    live_synced_at = models.DateTimeField(null=True)
    archive_outcome = models.CharField(max_length=8, choices=ArchiveOutcome, blank=True, default="")
    archive_synced_at = models.DateTimeField(null=True)
    archive_attempted_at = models.DateTimeField(null=True)
    archive_next_page = models.PositiveSmallIntegerField(null=True)
    archive_window_from = models.BigIntegerField(null=True)
    archive_window_to = models.BigIntegerField(null=True)
    archive_window_opened_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["-started_at", "-id"])]

    def __str__(self) -> str:
        return f"{self.read_at.isoformat()} · {self.outcome}"
