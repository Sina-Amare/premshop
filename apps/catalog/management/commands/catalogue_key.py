"""A key with an end, for a machine outside to fill the catalogue (ADR-0041)."""

from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from apps.catalog import transfer


class Command(BaseCommand):
    help = "Print a new catalogue key, once. The one before ends. With --off, end it."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--days", type=int, default=14, help="how long it lives, 30 at most")
        parser.add_argument("--off", action="store_true", help="end the key now")

    def handle(self, *args: Any, days: int, off: bool, **options: Any) -> None:
        if off:
            ended = transfer.end_key()
            self.stdout.write("The key has ended." if ended else "There was no key.")
            return
        if not 1 <= days <= 30:
            raise CommandError("A key lives for 1 to 30 days.")
        key = transfer.make_key(days)
        self.stdout.write(f"{key}\n\nIt works for {days} days, and is not shown again.")
        self.stdout.write("To end it sooner: manage.py catalogue_key --off")
