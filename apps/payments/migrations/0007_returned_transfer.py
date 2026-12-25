import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

PRESERVE = """
CREATE OR REPLACE FUNCTION payments_preserve_refund() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'A refund is never deleted' USING ERRCODE = '23514';
    END IF;
    IF NEW.order_item_id = OLD.order_item_id AND NEW.amount = OLD.amount
       AND NEW.created_by_id IS NOT DISTINCT FROM OLD.created_by_id
       AND NEW.created_at = OLD.created_at THEN
        IF OLD.status = 'owed' AND NEW.status = 'executed' THEN
            RETURN NEW;
        END IF;
        -- Each time it was executed, but no more, has a returned transfer behind it.
        IF OLD.status = 'executed' AND NEW.status = 'owed'
           AND (SELECT status FROM orders_orderitem WHERE id = OLD.order_item_id) <> 'REFUNDED'
           AND (SELECT count(*) FROM payments_returnedtransfer WHERE refund_id = OLD.id)
             = (SELECT count(*) FROM orders_orderitemevent
                WHERE order_item_id = OLD.order_item_id
                  AND from_status = 'CANCELLED' AND to_status = 'REFUNDED') THEN
            RETURN NEW;
        END IF;
    END IF;
    RAISE EXCEPTION 'A refund only becomes executed, or owed again once its transfer came back'
        USING ERRCODE = '23514';
END;
$$;
"""
# As 0003 left it.
PRESERVE_BEFORE = """
CREATE OR REPLACE FUNCTION payments_preserve_refund() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'A refund is never deleted' USING ERRCODE = '23514';
    END IF;
    IF OLD.status <> 'owed' OR NEW.status <> 'executed'
       OR NEW.order_item_id <> OLD.order_item_id OR NEW.amount <> OLD.amount
       OR NEW.created_by_id IS DISTINCT FROM OLD.created_by_id
       OR NEW.created_at <> OLD.created_at THEN
        RAISE EXCEPTION 'An owed refund only becomes executed; an executed one never changes'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
"""


class Migration(migrations.Migration):
    """Reversing fails while a returned transfer exists: the old tables have no place for one."""

    dependencies = [
        ("orders", "0034_event_panel_names"),
        ("payments", "0006_undone_payment"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReturnedTransfer",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "amount",
                    models.DecimalField(
                        decimal_places=0, max_digits=12, verbose_name="مبلغ بازپرداخت"
                    ),
                ),
                (
                    "destination_kind",
                    models.CharField(
                        choices=[("card", "کارت"), ("sheba", "شبا")],
                        max_length=8,
                        verbose_name="نوع مقصد",
                    ),
                ),
                (
                    "destination_last4",
                    models.CharField(max_length=4, verbose_name="چهار رقم آخر مقصد"),
                ),
                (
                    "bank_ref",
                    models.CharField(max_length=64, verbose_name="شماره\u200cی پیگیری بانک"),
                ),
                ("executed_at", models.DateTimeField(verbose_name="زمان واریز")),
                ("returned_on", models.DateField(verbose_name="تاریخ برگشت پول")),
                (
                    "created_at",
                    models.DateTimeField(
                        default=django.utils.timezone.now, editable=False, verbose_name="زمان ثبت"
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
                    "executed_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                        verbose_name="واریزکننده",
                    ),
                ),
                (
                    "refund",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="returned",
                        to="payments.refund",
                        verbose_name="بازپرداخت",
                    ),
                ),
            ],
            options={
                "verbose_name": "واریز برگشتی",
                "verbose_name_plural": "واریزهای برگشتی",
                "ordering": ["created_at", "pk"],
            },
        ),
        migrations.RunSQL(
            """
            CREATE FUNCTION payments_keep_returned_transfer() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP <> 'INSERT' THEN
                    RAISE EXCEPTION 'A returned transfer never changes or goes'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM payments_refund refund
                    WHERE refund.id = NEW.refund_id AND refund.status = 'executed'
                      AND refund.amount = NEW.amount AND refund.bank_ref = NEW.bank_ref
                      AND refund.destination_kind = NEW.destination_kind
                      AND refund.destination_last4 = NEW.destination_last4
                      AND refund.executed_by_id = NEW.executed_by_id
                      AND refund.executed_at = NEW.executed_at
                      AND (SELECT count(*) FROM payments_returnedtransfer
                           WHERE refund_id = refund.id)
                        < (SELECT count(*) FROM orders_orderitemevent
                           WHERE order_item_id = refund.order_item_id
                             AND from_status = 'CANCELLED' AND to_status = 'REFUNDED')
                    FOR UPDATE OF refund
                ) THEN
                    RAISE EXCEPTION 'Only the transfer that is on a refund now comes back, and once'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER payments_returned_transfer_kept
            BEFORE INSERT OR UPDATE OR DELETE ON payments_returnedtransfer
            FOR EACH ROW EXECUTE FUNCTION payments_keep_returned_transfer();
            """,
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM payments_returnedtransfer) THEN
                    RAISE EXCEPTION 'A transfer came back, and the tables before have no place for it'
                        USING ERRCODE = '23514';
                END IF;
            END;
            $$;
            DROP TRIGGER payments_returned_transfer_kept ON payments_returnedtransfer;
            DROP FUNCTION payments_keep_returned_transfer();
            """,
        ),
        migrations.RunSQL(PRESERVE, PRESERVE_BEFORE),
    ]
