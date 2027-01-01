from datetime import datetime, timedelta

from django.core.management import call_command
from django.utils import timezone
from huey import crontab
from huey.contrib.djhuey import db_periodic_task, task
from huey.exceptions import CancelExecution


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


# A day of tries: the road to Telegram has been down for most of one. Not a `db_task`, which
# looks at the database first: that may be what broke.
@task(retries=96, retry_delay=15 * 60)
def tell_of_crash(*, page: str, in_background: bool, kind: str, where: str, at: datetime) -> None:
    from apps.core import crash_alert
    from apps.core.operator_alert import send_operator_event

    said = crash_alert.message(
        page=page, in_background=in_background, kind=kind, where=where, at=at
    )
    if not send_operator_event("crash alert", said):
        # Tried again while tries are left, and no crash of its own in the log.
        raise CancelExecution
