"""A plan takes its cost and stock from its suppliers, and the check that keeps them is always on."""

import django.db.models.deletion
from django.db import migrations, models
from django.db.models import F


def switch_the_check_on(apps, schema_editor):
    """The switch is gone from the panel. A rate saved so far is as old as its row says."""
    settings = apps.get_model("catalog", "SupplierSettings").objects
    settings.update(watch_enabled=True)
    settings.filter(usdt_rate_toman__isnull=False).update(usdt_rate_at=F("updated_at"))


def leave_the_new_state(apps, schema_editor):
    """The older rule on this column does not know a sale stopped for its loss."""
    apps.get_model("catalog", "PlanWatchState").objects.filter(
        supply_state="stopped_for_loss"
    ).update(supply_state="primary_unusable_no_confirmed_backup")


class Migration(migrations.Migration):

    dependencies = [
        ("catalog", "0060_supplier_watch"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="planwatchstate",
            name="plan_watch_supply_state_valid",
        ),
        migrations.RunPython(migrations.RunPython.noop, leave_the_new_state),
        migrations.AddField(
            model_name="plan",
            name="supplier_stock",
            field=models.PositiveSmallIntegerField(
                blank=True, editable=False, null=True, verbose_name="موجودی تأمین\u200cکننده"
            ),
        ),
        migrations.AddField(
            model_name="planwatchstate",
            name="accepted_cost",
            field=models.DecimalField(
                blank=True,
                decimal_places=0,
                max_digits=12,
                null=True,
                verbose_name="ضرر پذیرفته\u200cشده تا",
            ),
        ),
        migrations.AddField(
            model_name="planwatchstate",
            name="current_link",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="catalog.plansupplierlink",
                verbose_name="تأمین\u200cکننده\u200cی فعلی",
            ),
        ),
        migrations.AddField(
            model_name="suppliersettings",
            name="currency_rates",
            field=models.JSONField(blank=True, null=True, verbose_name="نرخ ارزهای دیگر"),
        ),
        migrations.AddField(
            model_name="suppliersettings",
            name="usdt_rate_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="زمان ثبت نرخ تتر"),
        ),
        migrations.AddField(
            model_name="suppliersnapshot",
            name="last_error_detail",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                max_length=80,
                verbose_name="جزئیات آخرین خطا",
            ),
        ),
        migrations.AlterField(
            model_name="planwatchstate",
            name="supply_state",
            field=models.CharField(
                choices=[
                    ("primary_usable", "تأمین اصلی آماده"),
                    ("stopped_for_loss", "توقف فروش، قیمت تأمین بیشتر از قیمت فروش"),
                    ("primary_unusable_backup_ready", "اصلی غیرقابل\u200cاستفاده · جایگزین آماده"),
                    ("all_supply_oos", "همه\u200cی تأمین\u200cکننده\u200cها ناموجود"),
                    (
                        "primary_unusable_no_confirmed_backup",
                        "بدون تأمین\u200cکننده\u200cی تأییدشده",
                    ),
                ],
                default="primary_unusable_no_confirmed_backup",
                max_length=40,
                verbose_name="وضعیت تأمین",
            ),
        ),
        migrations.AlterField(
            model_name="suppliersettings",
            name="watch_enabled",
            field=models.BooleanField(
                db_default=True, default=True, verbose_name="پایش زمان\u200cبندی\u200cشده"
            ),
        ),
        migrations.AddConstraint(
            model_name="planwatchstate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "supply_state__in",
                        [
                            "primary_usable",
                            "primary_unusable_backup_ready",
                            "all_supply_oos",
                            "primary_unusable_no_confirmed_backup",
                            "stopped_for_loss",
                        ],
                    )
                ),
                name="plan_watch_supply_state_valid",
            ),
        ),
        migrations.RunPython(switch_the_check_on, migrations.RunPython.noop),
    ]
