from datetime import timedelta

from django.core.management import call_command
from django.utils import timezone
from huey import crontab
from huey.contrib.djhuey import db_periodic_task


@db_periodic_task(crontab(hour="3", minute="10"))
def clean_expired_sessions() -> None:
    call_command("clearsessions", verbosity=0)


@db_periodic_task(crontab(hour="3", minute="15"))
def clean_mail_attempts() -> int:
    from apps.core.models import MailAttempt, MailCycleReading, SmsAttempt, SmsCreditReading

    cutoff = timezone.now() - timedelta(days=90)
    deleted, _ = MailAttempt.objects.filter(created_at__lt=cutoff).delete()
    readings, _ = MailCycleReading.objects.filter(started_at__lt=cutoff).delete()
    sms_deleted, _ = SmsAttempt.objects.filter(created_at__lt=cutoff).delete()
    sms_readings, _ = SmsCreditReading.objects.filter(started_at__lt=cutoff).delete()
    return deleted + readings + sms_deleted + sms_readings


@db_periodic_task(crontab(minute="*/5"))
def read_mail_cycle() -> None:
    from apps.core.mail_cycle import poll

    poll()


@db_periodic_task(crontab(minute="*/5"))
def read_sms_status() -> None:
    from apps.core.sms_status import poll

    poll()
