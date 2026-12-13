"""Copy supplier avatars into private database bytes without unlinking media pre-commit."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import migrations, models

_MIME_BY_SUFFIX: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_SUFFIX_BY_MIME: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


def _copy_public_avatars_to_private(apps: Any, schema_editor: Any) -> None:
    """Copy referenced public avatar files into private DB columns.

    Leaves storage files intact during this transaction so any failure rolls back
    cleanly without losing legacy files. Legacy cleanup runs in migration 0055
    after this transaction commits.
    """
    SupplierSnapshot = apps.get_model("catalog", "SupplierSnapshot")
    for row in SupplierSnapshot.objects.exclude(avatar=""):
        old_name = str(row.avatar)
        if not old_name or not default_storage.exists(old_name):
            continue
        with default_storage.open(old_name, "rb") as handle:
            raw_bytes = handle.read()
        if not raw_bytes:
            continue
        suffix = Path(old_name).suffix.lower()
        row.avatar_data = raw_bytes
        row.avatar_mime = _MIME_BY_SUFFIX.get(suffix, "image/jpeg")
        row.avatar_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        row.save(update_fields=["avatar_data", "avatar_mime", "avatar_sha256"])


def _restore_private_avatars_to_public(apps: Any, schema_editor: Any) -> None:
    """Restore private avatar bytes back to media files and row references on rollback."""
    SupplierSnapshot = apps.get_model("catalog", "SupplierSnapshot")
    created_files: list[str] = []
    try:
        for row in SupplierSnapshot.objects.all():
            raw_bytes = bytes(row.avatar_data) if row.avatar_data else b""
            if not raw_bytes:
                continue
            suffix = _SUFFIX_BY_MIME.get(str(row.avatar_mime), ".jpg")
            digest = str(row.avatar_sha256) or hashlib.sha256(raw_bytes).hexdigest()
            target_name = f"suppliers/{digest[:16]}{suffix}"
            reuse_existing = False
            if default_storage.exists(target_name):
                with default_storage.open(target_name, "rb") as existing_handle:
                    reuse_existing = existing_handle.read() == raw_bytes
            if reuse_existing:
                saved_name = target_name
            else:
                saved_name = default_storage.save(target_name, ContentFile(raw_bytes))
                created_files.append(saved_name)
            row.avatar = saved_name
            row.save(update_fields=["avatar"])
    except Exception:
        for path in created_files:
            if default_storage.exists(path):
                default_storage.delete(path)
        raise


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
        migrations.RunPython(
            _copy_public_avatars_to_private,
            _restore_private_avatars_to_public,
        ),
        migrations.RemoveField(
            model_name="suppliersnapshot",
            name="avatar",
        ),
    ]
