from django.db import migrations, models


class Migration(migrations.Migration):
    """Rows that kept the rule before keep this one too. Reversing fails once one transfer brought
    two orders the same amount: under that rule the shop would forget one of them."""

    dependencies = [("payments", "0008_unmatched_money")]

    operations = [
        migrations.RemoveConstraint(
            model_name="unmatchedmoney", name="unmatched_money_listed_once"
        ),
        migrations.AddConstraint(
            model_name="unmatchedmoney",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "mistake"), _negated=True),
                fields=("bank_ref", "amount", "arrived_on", "order"),
                name="unmatched_money_listed_once",
                nulls_distinct=False,
            ),
        ),
    ]
