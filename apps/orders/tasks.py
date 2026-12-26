from datetime import timedelta

from django.db.models import Exists, OuterRef
from django.utils import timezone
from huey import crontab
from huey.contrib.djhuey import db_periodic_task, db_task

from apps.orders import operator_events
from apps.orders.access_alert import tell_of_many_openings
from apps.orders.models import CredentialAccessLog, Order, OrderItem, UnpaidExpirySweep
from apps.orders.services import delete_expired_details, expire_unpaid_orders, run_input_ladder


@db_periodic_task(crontab(hour="3", minute="25"))
def clean_delivered_details() -> int:
    return delete_expired_details()


# Hourly; the sweep itself waits for support hours.
@db_periodic_task(crontab(minute="7"))
def climb_input_ladder() -> int:
    return run_input_ladder()


@db_periodic_task(crontab(hour="3", minute="20"))
def clean_credential_access_logs() -> int:
    deleted, _ = CredentialAccessLog.objects.filter(
        created_at__lt=timezone.now() - timedelta(days=365)
    ).delete()
    return deleted


# It reads the log on its own, so an opening never waits for the queue or fails with it.
@db_periodic_task(crontab(minute="*"))
def report_many_openings() -> None:
    tell_of_many_openings()


@db_task(retries=3, retry_delay=60)
def send_operator_order_event(
    event_name: str, occurrence_id: int, order_id: int, item_id: int | None = None
) -> bool:
    return operator_events.deliver_order_event(event_name, occurrence_id, order_id, item_id=item_id)


# 23:30 in Tehran (UTC+03:30): huey reads a crontab in UTC.
@db_periodic_task(crontab(hour="20", minute="0"))
def send_daily_events_report() -> bool:
    return operator_events.send_daily_report()


@db_periodic_task(crontab(minute="*"))
def sweep_unpaid_orders() -> int:
    began = timezone.now()
    processed = expire_unpaid_orders()
    pending = OrderItem.objects.filter(
        order_id=OuterRef("pk"), status=OrderItem.Status.PENDING_PAYMENT
    )
    backlog = Order.objects.filter(unpaid_expires_at__lte=timezone.now()).filter(Exists(pending))
    found = {"processed_count": processed, "overdue_count": backlog.count()}
    if backlog.filter(expiry_last_attempt_at__gte=began).exists():
        # One tried just now and still there holds its stock: no success, so the panel says so.
        UnpaidExpirySweep.objects.filter(pk=1).update(**found)
    else:
        UnpaidExpirySweep.objects.update_or_create(
            pk=1, defaults={"last_success_at": timezone.now(), **found}
        )
    return processed
