from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0035_input_cancel_day"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="credentialaccesslog",
            options={
                "ordering": ["created_at", "pk"],
                "verbose_name": "دیدن اطلاعات محرمانه",
                "verbose_name_plural": "تاریخچه‌ی دیدن اطلاعات محرمانه",
            },
        ),
    ]
