from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0016_payment_undone_mail_type"),
    ]

    operations = [
        migrations.AlterField(
            model_name="mailattempt",
            name="template",
            field=models.CharField(
                choices=[
                    ("otp_code", "کد ورود"),
                    ("password_reset", "کد بازیابی رمز عبور"),
                    ("signin_alert", "خبر ورود با کد"),
                    ("password_changed", "خبر تغییر رمز عبور"),
                    ("item_delivered", "خبر تحویل سفارش"),
                    ("purchase_confirmation", "ثبت سفارش"),
                    ("payment_confirmed", "تأیید پرداخت"),
                    ("payment_undone", "لغو ثبت پرداخت"),
                    ("input_requested", "درخواست اطلاعات"),
                    ("input_reminder", "یادآوری اطلاعات"),
                    ("input_final_warning", "آخرین یادآوری اطلاعات"),
                    ("delivery_completed", "تحویل محصول"),
                    ("delivery_code", "کد دیدن اطلاعات تحویل"),
                    ("customer_claim", "درخواست تعویض مشتری"),
                    ("replacement_rejected", "رد درخواست تعویض"),
                    ("supply_delayed", "تغییر مهلت تحویل"),
                    ("item_cancelled", "لغو خرید"),
                    ("item_refunded", "واریز بازپرداخت"),
                    ("refund_returned", "برگشت واریز بازپرداخت"),
                    ("renewal_reminder", "یادآوری تمدید"),
                    ("telegram_changed", "خبر تغییر تلگرام"),
                    ("sms_budget", "هشدار سقف پیامک"),
                    ("panel_signin", "هشدار ورود به پنل"),
                    ("many_openings", "هشدار باز شدن اطلاعات محرمانه"),
                ],
                max_length=64,
                verbose_name="نوع ایمیل",
            ),
        ),
    ]
