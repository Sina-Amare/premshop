import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [("orders", "0032_panel_names")]


def test_a_code_saved_over_a_hundred_percent_is_taken_out_of_use_not_left_to_stop_migrate():
    executor = MigrationExecutor(connection)
    try:
        executor.migrate(BEFORE)
        old = executor.loader.project_state(BEFORE).apps.get_model("orders", "DiscountCode")
        old.objects.create(code="OVER", kind="percent", value=150, scope="selected")
        old.objects.create(code="HALF", kind="percent", value=50, scope="all")
        old.objects.create(code="TOMAN", kind="fixed", value=500000, scope="all")
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
        from apps.orders.models import DiscountCode

        rows = DiscountCode.objects.order_by("code").values_list("code", "value", "is_active")
        assert list(rows) == [("HALF", 50, True), ("OVER", 100, False), ("TOMAN", 500000, True)]
        MigrationExecutor(connection).migrate(BEFORE)
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
