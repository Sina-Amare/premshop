"""The image before a migration has to go on writing (docs/runbooks/deploy.md).

It sees new columns. One that stops being nullable is still a reader's to find.
"""

from __future__ import annotations

from django.db.migrations import AddField, SeparateDatabaseAndState
from django.db.migrations.loader import MigrationLoader
from django.db.models import ManyToManyField
from django.db.models.fields import NOT_PROVIDED

# The last migration of each app on the live shop on 2027-01-02: what came before is past.
PAST = {
    "accounts": 8,
    "cart": 6,
    "catalog": 72,
    "cms": 15,
    "core": 18,
    "notifications": 11,
    "orders": 37,
    "payments": 8,
}


def columns_an_older_image_cannot_fill(app: str, operations: list) -> list[str]:
    steps = [
        step
        for outer in operations
        for step in getattr(outer, "database_operations", None) or [outer]
    ]
    return [
        f"{app}.{step.model_name}.{step.name}"
        for step in steps
        if isinstance(step, AddField)
        and not isinstance(step.field, ManyToManyField)
        and not step.field.null
        and step.field.db_default is NOT_PROVIDED
    ]


def test_a_new_column_is_nullable_or_has_a_default_in_the_database():
    found = []
    for (app, name), migration in MigrationLoader(None).disk_migrations.items():
        if app in PAST and int(name[:4]) > PAST[app]:
            found += columns_an_older_image_cannot_fill(app, migration.operations)
    assert not found, f"give these db_default, or null=True: {found}"


def test_the_rule_sees_the_columns_that_broke_it_before():
    terms = MigrationLoader(None).disk_migrations["catalog", "0067_plan_terms"]
    assert len(columns_an_older_image_cannot_fill("catalog", terms.operations)) == 6
    hidden = [SeparateDatabaseAndState(database_operations=terms.operations)]
    assert len(columns_an_older_image_cannot_fill("catalog", hidden)) == 6
