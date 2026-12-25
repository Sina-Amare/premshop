import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    """Reversing fails while an undone payment exists: the old table has no place for one, and
    making it anything else would rewrite money history."""

    dependencies = [
        ("orders", "0034_event_panel_names"),
        ("payments", "0005_panel_names"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="payment",
            name="payment_status_valid",
        ),
        migrations.RemoveConstraint(
            model_name="payment",
            name="payment_verification_has_time",
        ),
        migrations.AddField(
            model_name="payment",
            name="undo_reason",
            field=models.TextField(
                blank=True, db_default="", default="", verbose_name="دلیل لغو ثبت"
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="undone_at",
            field=models.DateTimeField(
                blank=True, editable=False, null=True, verbose_name="زمان لغو ثبت"
            ),
        ),
        migrations.AddField(
            model_name="payment",
            name="undone_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
                verbose_name="لغوکننده\u200cی ثبت",
            ),
        ),
        migrations.AlterField(
            model_name="payment",
            name="status",
            field=models.CharField(
                choices=[
                    ("created", "پرداخت\u200cنشده"),
                    ("initiated", "در حال پرداخت"),
                    ("verified", "تأییدشده"),
                    ("failed", "ناموفق"),
                    ("abandoned", "تکمیل\u200cنشده"),
                    ("undone", "ثبت اشتباه"),
                ],
                default="created",
                max_length=12,
                verbose_name="وضعیت",
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        ["created", "initiated", "verified", "failed", "abandoned", "undone"],
                    )
                ),
                name="payment_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("status__in", ["verified", "undone"]), ("verified_at__isnull", False)
                    ),
                    models.Q(
                        models.Q(("status__in", ["verified", "undone"]), _negated=True),
                        ("verified_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="payment_verification_has_time",
            ),
        ),
        migrations.AddConstraint(
            model_name="payment",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("status", "undone"),
                        ("undone_at__isnull", False),
                        ("undone_by__isnull", False),
                        models.Q(("undo_reason", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "undone"), _negated=True),
                        ("undo_reason", ""),
                        ("undone_at__isnull", True),
                        ("undone_by__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="payment_undoing_complete",
            ),
        ),
        migrations.RunSQL(
            """
            CREATE FUNCTION payments_preserve_undone() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF OLD.status = 'undone' THEN
                    RAISE EXCEPTION 'An undone payment never changes' USING ERRCODE = '23514';
                END IF;
                IF TG_OP = 'DELETE' THEN
                    RETURN OLD;
                END IF;
                IF NEW.status = 'undone' THEN
                    IF OLD.status <> 'verified' OR NEW.order_id <> OLD.order_id
                       OR NEW.method <> OLD.method OR NEW.amount <> OLD.amount
                       OR NEW.bank_ref <> OLD.bank_ref
                       OR NEW.matched_by_id IS DISTINCT FROM OLD.matched_by_id
                       OR NEW.created_at <> OLD.created_at
                       OR NEW.verified_at <> OLD.verified_at THEN
                        RAISE EXCEPTION 'Only a verified payment is undone, and it keeps its facts'
                            USING ERRCODE = '23514';
                    END IF;
                    IF EXISTS (
                        SELECT 1 FROM orders_orderitem
                        WHERE order_id = NEW.order_id
                          AND status NOT IN ('QUEUED', 'AWAITING_INPUT')
                    ) THEN
                        RAISE EXCEPTION 'A payment is undone only while its whole order waits'
                            USING ERRCODE = '23514';
                    END IF;
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER payments_undone_preserved
            BEFORE UPDATE OR DELETE ON payments_payment
            FOR EACH ROW EXECUTE FUNCTION payments_preserve_undone();
            """,
            """
            DROP TRIGGER payments_undone_preserved ON payments_payment;
            DROP FUNCTION payments_preserve_undone();
            """,
        ),
    ]
