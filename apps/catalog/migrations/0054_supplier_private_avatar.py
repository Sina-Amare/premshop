"""Move supplier avatars out of public media storage into private database bytes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from django.core.files.storage import default_storage
from django.db import migrations, models

_MIME_BY_SUFFIX: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _migrate_public_avatars_to_private(apps: Any, schema_editor: Any) -> None:
    SupplierSnapshot = apps.get_model("catalog", "SupplierSnapshot")
    for row in SupplierSnapshot.objects.exclude(avatar=""):
        old_name = str(row.avatar)
        if not old_name:
            continue
        if default_storage.exists(old_name):
            with default_storage.open(old_name, "rb") as handle:
                raw_bytes = handle.read()
            if raw_bytes:
                suffix = Path(old_name).suffix.lower()
                row.avatar_data = raw_bytes
                row.avatar_mime = _MIME_BY_SUFFIX.get(suffix, "image/jpeg")
                row.avatar_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                row.save(update_fields=["avatar_data", "avatar_mime", "avatar_sha256"])
            default_storage.delete(old_name)


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0053_supplier_profile_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="suppliersnapshot",
            name="avatar_data",
            field=models.BinaryField(blank=True, default=b"", verbose_name="داده‌ی تصویر"),
        ),
        migrations.AddField(
            model_name="suppliersnapshot",
            name="avatar_mime",
            field=models.CharField(blank=True, default="", max_length=32, verbose_name="نوع تصویر"),
        ),
        migrations.AddField(
            model_name="suppliersnapshot",
            name="avatar_sha256",
            field=models.CharField(
                blank=True, default="", max_length=64, verbose_name="اثر انگشت تصویر"
            ),
        ),
        migrations.RunPython(_migrate_public_avatars_to_private, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="suppliersnapshot",
            name="avatar",
        ),
    ]
