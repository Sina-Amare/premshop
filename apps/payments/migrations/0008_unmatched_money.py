import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Reversing fails while the list has a row: the shop would forget money it owes."""

    dependencies = [
        ("orders", "0034_event_panel_names"),
        ("payments", "0007_returned_transfer"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="UnmatchedMoney",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "amount",
                    models.DecimalField(decimal_places=0, max_digits=12, verbose_name="مبلغ"),
                ),
                (
                    "bank_ref",
                    models.CharField(max_length=64, verbose_name="شماره\u200cی پیگیری بانک"),
                ),
                ("arrived_on", models.DateField(verbose_name="تاریخ رسیدن پول")),
                ("note", models.TextField(blank=True, default="", verbose_name="یادداشت")),
                (
                    "created_at",
                    models.DateTimeField(
                        default=django.utils.timezone.now, editable=False, verbose_name="زمان ثبت"
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("open", "بلاتکلیف"),
                            ("used", "استفاده\u200cشده برای سفارش"),
                            ("returned", "برگردانده\u200cشده"),
                            ("mistake", "ثبت اشتباه"),
                        ],
                        default="open",
                        max_length=8,
                        verbose_name="وضعیت",
                    ),
                ),
                (
                    "closed_at",
                    models.DateTimeField(blank=True, null=True, verbose_name="زمان تعیین تکلیف"),
                ),
                (
                    "returned_on",
                    models.DateField(blank=True, null=True, verbose_name="تاریخ واریز"),
                ),
                (
                    "destination_kind",
                    models.CharField(
                        blank=True,
                        choices=[("card", "کارت"), ("sheba", "شبا")],
                        default="",
                        max_length=8,
                        verbose_name="نوع مقصد",
                    ),
                ),
                (
                    "destination_last4",
                    models.CharField(
                        blank=True, default="", max_length=4, verbose_name="چهار رقم آخر مقصد"
                    ),
                ),
                (
                    "return_ref",
                    models.CharField(
                        blank=True,
                        default="",
                        max_length=64,
                        verbose_name="شماره\u200cی پیگیری واریز",
                    ),
                ),
                ("reason", models.TextField(blank=True, default="", verbose_name="دلیل")),
                (
                    "closed_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="تعیین\u200cتکلیف\u200cکننده",
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="ثبت\u200cکننده",
                    ),
                ),
                (
                    "order",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="unmatched_money",
                        to="orders.order",
                        verbose_name="سفارش",
                    ),
                ),
                (
                    "payment",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="unmatched_money",
                        to="payments.payment",
                        verbose_name="پرداخت",
                    ),
                ),
            ],
            options={
                "verbose_name": "پول بلاتکلیف",
                "verbose_name_plural": "پول\u200cهای بلاتکلیف",
                "ordering": ["arrived_on", "pk"],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("amount__gt", 0), models.Q(("bank_ref", ""), _negated=True)
                        ),
                        name="unmatched_money_has_facts",
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("status", "mistake"), _negated=True),
                        fields=("bank_ref", "amount", "arrived_on"),
                        name="unmatched_money_listed_once",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("closed_at__isnull", True),
                                ("closed_by__isnull", True),
                                ("destination_kind", ""),
                                ("destination_last4", ""),
                                ("payment__isnull", True),
                                ("reason", ""),
                                ("return_ref", ""),
                                ("returned_on__isnull", True),
                                ("status", "open"),
                            ),
                            models.Q(
                                ("closed_at__isnull", False),
                                ("closed_by__isnull", False),
                                ("destination_kind", ""),
                                ("destination_last4", ""),
                                ("payment__isnull", False),
                                ("reason", ""),
                                ("return_ref", ""),
                                ("returned_on__isnull", True),
                                ("status", "used"),
                            ),
                            models.Q(
                                ("closed_at__isnull", False),
                                ("closed_by__isnull", False),
                                ("destination_kind__in", ["card", "sheba"]),
                                ("destination_last4__regex", "^[0-9]{4}$"),
                                ("payment__isnull", True),
                                ("reason", ""),
                                ("returned_on__gte", models.F("arrived_on")),
                                ("status", "returned"),
                                models.Q(("return_ref", ""), _negated=True),
                            ),
                            models.Q(
                                ("closed_at__isnull", False),
                                ("closed_by__isnull", False),
                                ("destination_kind", ""),
                                ("destination_last4", ""),
                                ("payment__isnull", True),
                                ("return_ref", ""),
                                ("returned_on__isnull", True),
                                ("status", "mistake"),
                                models.Q(("reason", ""), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="unmatched_money_closing_complete",
                    ),
                ],
            },
        ),
        migrations.RunSQL(
            """
            CREATE FUNCTION payments_keep_unmatched_money() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    RAISE EXCEPTION 'Unmatched money is never deleted' USING ERRCODE = '23514';
                END IF;
                IF NEW.amount <> OLD.amount OR NEW.bank_ref <> OLD.bank_ref
                   OR NEW.arrived_on <> OLD.arrived_on
                   OR NEW.order_id IS DISTINCT FROM OLD.order_id OR NEW.note <> OLD.note
                   OR NEW.created_by_id <> OLD.created_by_id
                   OR NEW.created_at <> OLD.created_at THEN
                    RAISE EXCEPTION 'What was recorded of unmatched money never changes'
                        USING ERRCODE = '23514';
                END IF;
                IF OLD.status = 'open' OR (
                    OLD.status = 'used' AND NEW.status = 'open' AND EXISTS (
                        SELECT 1 FROM payments_payment
                        WHERE id = OLD.payment_id AND status = 'undone'
                    )
                ) THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'Unmatched money is closed once, unless its payment is undone'
                    USING ERRCODE = '23514';
            END;
            $$;
            CREATE TRIGGER payments_unmatched_money_kept
            BEFORE UPDATE OR DELETE ON payments_unmatchedmoney
            FOR EACH ROW EXECUTE FUNCTION payments_keep_unmatched_money();
            """,
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM payments_unmatchedmoney) THEN
                    RAISE EXCEPTION 'Unmatched money is on the list, and the tables before have none'
                        USING ERRCODE = '23514';
                END IF;
            END;
            $$;
            DROP TRIGGER payments_unmatched_money_kept ON payments_unmatchedmoney;
            DROP FUNCTION payments_keep_unmatched_money();
            """,
        ),
    ]
