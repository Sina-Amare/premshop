"""Retire all legacy and orphaned files under public `suppliers/` storage post-commit."""

from __future__ import annotations

from typing import Any

from django.core.files.storage import default_storage
from django.db import migrations


def _delete_tree(prefix: str) -> None:
    try:
        dirs, files = default_storage.listdir(prefix)
    except FileNotFoundError:
        return
    for filename in files:
        default_storage.delete(f"{prefix}/{filename}")
    for dirname in dirs:
        _delete_tree(f"{prefix}/{dirname}")


def _retire_legacy_supplier_media(apps: Any, schema_editor: Any) -> None:
    """Remove all legacy/orphaned files under `suppliers/` after 0054 has committed."""
    _delete_tree("suppliers")


class Migration(migrations.Migration):
    # Runs after 0054 committed all private avatar bytes in PostgreSQL, so storage
    # cleanup is idempotent and cannot leave rows pointing to deleted files on retry.
    atomic = False

    dependencies = [
        ("catalog", "0054_supplier_private_avatar"),
    ]

    operations = [
        migrations.RunPython(_retire_legacy_supplier_media, migrations.RunPython.noop),
    ]
