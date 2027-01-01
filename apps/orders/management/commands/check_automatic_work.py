from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.catalog import supplier_feed
from apps.core import sms_log
from apps.core.models import SmsAttempt
from apps.notifications.models import Notification
from apps.orders.work import expiry_check


class Command(BaseCommand):
    """`scripts/alarm.py` runs it on the server and has a sentence for each of the names."""

    help = "Name what the shop has stopped doing by itself, as the panel's first page does."

    def handle(self, *args: Any, **options: Any) -> None:
        now = timezone.now()
        expiry = expiry_check(now)
        if expiry.program_off:
            self.stdout.write("worker")
        elif expiry.stale:
            self.stdout.write("unpaid-orders")
        if supplier_feed.updates_are_off():
            self.stdout.write("supplier-worker")
        sms = sms_log.usage()
        if sms["low_credit"] or sms["provider_error"] == "empty":
            self.stdout.write("sms-credit")
        # A refusal can be about its own number. Three in a row to two phones are about the shop.
        sent = SmsAttempt.objects.filter(
            kind__in=(SmsAttempt.Kind.LOGIN_CODE, SmsAttempt.Kind.DELIVERY_CODE),
            created_at__gt=now - timedelta(hours=2),
        ).exclude(status__in=(SmsAttempt.Status.IN_FLIGHT, SmsAttempt.Status.BLOCKED))
        last = sent.order_by("-created_at").values_list("status", "recipient_hash")[:3]
        results, phones = [row[0] for row in last], {row[1] for row in last}
        if len(last) == 3 and len(phones) > 1 and SmsAttempt.Status.ACCEPTED not in results:
            self.stdout.write("sms-refused")
        mail = Notification.objects.filter(channel=Notification.Channel.EMAIL)
        # Four tries take an hour and twenty minutes. When other mail left since, it is one address.
        if (
            mail.filter(status=Notification.Status.PENDING, attempts__gte=4).exists()
            and not mail.filter(sent_at__gt=now - timedelta(hours=2)).exists()
        ):
            self.stdout.write("mail")
