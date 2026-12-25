from huey import crontab
from huey.contrib.djhuey import db_periodic_task

from apps.notifications.services import (
    discover_confirmations,
    discover_customer_claims,
    drop_superseded_delay_notices,
    queue_renewal_reminders,
    release_due_fallbacks,
    send_due_notifications,
    send_due_telegram,
)


@db_periodic_task(crontab(minute="*"))
def send_order_notifications() -> int:
    discover_confirmations()
    discover_customer_claims()
    drop_superseded_delay_notices()
    release_due_fallbacks()
    # Telegram first: a mail server that does not answer must not hold its notices back.
    return send_due_telegram() + send_due_notifications()


# 10:00 in Tehran: huey reads a crontab in UTC.
@db_periodic_task(crontab(hour="6", minute="30"))
def remind_renewals() -> int:
    return queue_renewal_reminders()
