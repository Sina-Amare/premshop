from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.formatting import to_persian_digits


class MailAttempt(models.Model):
    class Status(models.TextChoices):
        IN_FLIGHT = "in_flight", _("در حال ارسال")
        ACCEPTED = "accepted", _("سرویس ایمیل پذیرفت")
        REJECTED = "rejected", _("ارسال ناموفق")
        UNCERTAIN = "uncertain", _("نتیجه نامشخص")
        BLOCKED = "blocked", _("متوقف به‌دلیل سقف ارسال")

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
            ("input_requested", _("درخواست اطلاعات")),
            ("input_reminder", _("یادآوری اطلاعات")),
            ("input_final_warning", _("آخرین یادآوری اطلاعات")),
            ("delivery_completed", _("تحویل محصول")),
            ("delivery_code", _("کد دیدن اطلاعات تحویل")),
            ("customer_claim", _("درخواست تعویض مشتری")),
            ("replacement_rejected", _("رد درخواست تعویض")),
            ("supply_delayed", _("تغییر مهلت تحویل")),
            ("item_cancelled", _("لغو خرید")),
            ("item_refunded", _("واریز بازپرداخت")),
            ("renewal_reminder", _("یادآوری تمدید")),
            ("telegram_changed", _("خبر تغییر تلگرام")),
            ("sms_budget", _("هشدار سقف پیامک")),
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
        return f"{self.get_template_display()} {to_persian_digits(self.pk)}"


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
