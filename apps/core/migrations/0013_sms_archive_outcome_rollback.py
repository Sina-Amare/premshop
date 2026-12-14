"""Normalize new archive outcomes before rolling back the column length in 0012."""

from __future__ import annotations

from typing import Any

from django.db import migrations


def normalize_archive_outcomes(apps: Any, schema_editor: Any) -> None:
    SmsCreditReading = apps.get_model("core", "SmsCreditReading")
    SmsCreditReading.objects.filter(archive_outcome__in=["partial", "paused"]).update(
        archive_outcome="failed"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0012_sms_archive_outcome"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, normalize_archive_outcomes),
    ]
