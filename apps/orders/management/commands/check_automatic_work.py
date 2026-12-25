from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.catalog import supplier_feed
from apps.orders.work import expiry_check


class Command(BaseCommand):
    """`scripts/alarm.py` runs it on the server and has a sentence for each of the names."""

    help = "Name what the shop has stopped doing by itself, as the panel's first page does."

    def handle(self, *args: Any, **options: Any) -> None:
        expiry = expiry_check(timezone.now())
        if expiry.program_off:
            self.stdout.write("worker")
        elif expiry.stale:
            self.stdout.write("unpaid-orders")
        if supplier_feed.updates_are_off():
            self.stdout.write("supplier-worker")
