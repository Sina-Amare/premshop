from django.db import migrations, models


def drop_refund_returned_rows(apps, schema_editor):
    # As in 0010: the check before this one has no place for the message.
    apps.get_model("notifications", "Notification").objects.filter(
        template_name="refund_returned"
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("notifications", "0010_payment_undone"),
        ("orders", "0034_event_panel_names"),
    ]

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
                    ("payment_undone", "لغو ثبت پرداخت"),
                    ("input_requested", "درخواست اطلاعات"),
                    ("input_reminder", "یادآوری اطلاعات"),
                    ("input_final_warning", "آخرین یادآوری اطلاعات"),
                    ("delivery_completed", "تحویل محصول"),
                    ("replacement_rejected", "رد درخواست تعویض"),
                    ("supply_delayed", "تغییر مهلت تحویل"),
                    ("item_cancelled", "لغو خرید"),
                    ("item_refunded", "واریز بازپرداخت"),
                    ("refund_returned", "برگشت واریز بازپرداخت"),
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
                            "payment_undone",
                            "input_requested",
                            "input_reminder",
                            "input_final_warning",
                            "delivery_completed",
                            "replacement_rejected",
                            "supply_delayed",
                            "item_cancelled",
                            "item_refunded",
                            "refund_returned",
                            "customer_claim",
                            "renewal_reminder",
                        ],
                    )
                ),
                name="notification_template_valid",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, drop_refund_returned_rows),
    ]
