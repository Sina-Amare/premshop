from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0057_backfill_supplier_items_and_rate"),
    ]

    operations = [
        migrations.AddField(
            model_name="supplieritem",
            name="previous_section_key",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=32, verbose_name="بخش قبلی"
            ),
        ),
        migrations.AddField(
            model_name="supplieritemchange",
            name="previous_section_key",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=32, verbose_name="بخش قبلی"
            ),
        ),
    ]
