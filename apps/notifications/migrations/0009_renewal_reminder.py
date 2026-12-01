from django.db import migrations, models


def drop_renewal_rows(apps, schema_editor):
    # 0008's check has no place for the renewal reminder, so reversing drops it first.
    apps.get_model("notifications", "Notification").objects.filter(
        template_name="renewal_reminder"
    ).delete()


class Migration(migrations.Migration):
    dependencies = [("notifications", "0008_hold_email_fallbacks")]
    operations = [
        migrations.RemoveConstraint(
            model_name="notification",
            name="notification_template_valid",
        ),
        migrations.AlterField(
            model_name="notification",
            name="template_name",
            field=models.CharField(
                choices=[
                    ("purchase_confirmation", "ثبت سفارش"),
                    ("payment_confirmed", "تأیید پرداخت"),
                    ("input_requested", "درخواست اطلاعات"),
                    ("input_reminder", "یادآوری اطلاعات"),
                    ("input_final_warning", "آخرین یادآوری اطلاعات"),
                    ("delivery_completed", "تحویل محصول"),
                    ("replacement_rejected", "رد درخواست تعویض"),
                    ("supply_delayed", "تغییر مهلت تحویل"),
                    ("item_cancelled", "لغو خرید"),
                    ("item_refunded", "واریز بازپرداخت"),
                    ("customer_claim", "درخواست تعویض مشتری"),
                    ("renewal_reminder", "یادآوری تمدید"),
                ],
                default="purchase_confirmation",
                editable=False,
                max_length=32,
                verbose_name="نوع پیام",
            ),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "template_name__in",
                        [
                            "purchase_confirmation",
                            "payment_confirmed",
                            "input_requested",
                            "input_reminder",
                            "input_final_warning",
                            "delivery_completed",
                            "replacement_rejected",
                            "supply_delayed",
                            "item_cancelled",
                            "item_refunded",
                            "customer_claim",
                            "renewal_reminder",
                        ],
                    )
                ),
                name="notification_template_valid",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, drop_renewal_rows),
    ]
