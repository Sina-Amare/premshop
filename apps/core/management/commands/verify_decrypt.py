"""Decrypt every stored encrypted value and report counts only (ADR-0007).

A site that cannot decrypt is a failed one, so `scripts/deploy.py` runs this before a
restored site opens and before a deploy switches to the new image.
"""

from typing import Any

from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection
from psycopg import sql

from apps.core.fields import EncryptedTextField, field_keys

NAMED = 20


class Command(BaseCommand):
    help = "Check that every encrypted value decrypts, printing counts and never a value."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--allow-empty",
            action="store_true",
            help="Pass when no value is encrypted at all, as before any customer input.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        # Where nothing decrypts, only this, compared with the fingerprint kept
        # beside the escrowed key, shows the site will write under that key.
        current, _ = field_keys()
        self.stdout.write(f"Field encryption key fingerprint: {current}")
        total = failed = 0
        for model in apps.get_models():
            for field in model._meta.fields:
                if not isinstance(field, EncryptedTextField):
                    continue
                query = sql.SQL("SELECT {pk}, {column} FROM {table} WHERE {column} <> ''").format(
                    pk=sql.Identifier(model._meta.pk.attname),
                    table=sql.Identifier(model._meta.db_table),
                    column=sql.Identifier(field.attname),
                )
                decrypted = unreadable = 0
                with connection.chunked_cursor() as cursor:
                    cursor.execute(query.as_string())
                    while rows := cursor.fetchmany(500):
                        for row_pk, stored in rows:
                            try:
                                field.from_db_value(stored, None, connection)
                                decrypted += 1
                            except ImproperlyConfigured as error:
                                unreadable += 1
                                # Under a wrong key every row fails; a few names are enough.
                                if unreadable <= NAMED:
                                    self.stdout.write(
                                        f"{model._meta.label}.{field.name} id {row_pk}: {error}"
                                    )
                self.stdout.write(
                    f"{model._meta.label}.{field.name}: {decrypted} decrypted, {unreadable} failed"
                )
                total += decrypted + unreadable
                failed += unreadable
        if failed:
            raise CommandError(f"{failed} of {total} encrypted values cannot be decrypted.")
        if not total and not options["allow_empty"]:
            raise CommandError(
                "No encrypted value was found, so nothing proves the key; "
                "--allow-empty passes a database that has none yet."
            )
        self.stdout.write(f"All {total} encrypted values decrypt.")
