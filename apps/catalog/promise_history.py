"""Which of the shop's own promises changed after a supplier's offer was confirmed.

A confirmation keeps a fingerprint of the promises, not a copy of them, so it can say that
something changed and not what. The panel's change history can: every save writes the labels
of the fields it changed.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from django.contrib.admin.models import LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import translation
from django.utils.translation import gettext

from apps.catalog.models import Plan, PlanSupplierLink, Product, ProductSection, ProductSpec

# The fields of `supplier_watch.compute_promise_fingerprint`.
PRODUCT_FIELDS = (
    "delivery_type",
    "warranty",
    "delivery_hours",
    "renewable",
    "delivery_note",
    "usage_notes",
    "refund_note",
)
PLAN_FIELDS = (
    "title",
    "duration_days",
    "input_type",
    "telegram_required",
    "customer_input_label",
    "max_quantity",
)


def _labels(model: Any, names: Iterable[str]) -> set[str]:
    return {str(model._meta.get_field(name).verbose_name) for name in names}


def _changed_labels(entry: LogEntry, *, plan: Plan, of_plan: bool) -> list[str]:
    """The promises one history line touched, by the labels it was written with."""
    try:
        parts = json.loads(entry.change_message)
    except ValueError:
        return []
    found: list[str] = []
    # History is written in the source language, whatever the panel is read in.
    with translation.override(None):
        # A plan was once written the other way round, and those lines are still in the history.
        names = {str(plan), f"{plan.title}، \u2068{plan.product}\u2069"}
        whole = {str(model._meta.verbose_name) for model in (ProductSpec, ProductSection)}
        for part in parts if isinstance(parts, list) else []:
            for action, about in part.items() if isinstance(part, dict) else []:
                name = str(about.get("name", ""))
                if name in whole:
                    # Specs and texts are promised as a list: a new or a removed one counts too.
                    found.append(name)
                    continue
                if action != "changed" or (name and about.get("object") not in names):
                    continue
                promised = (
                    _labels(Plan, PLAN_FIELDS)
                    if of_plan or name
                    else _labels(Product, PRODUCT_FIELDS)
                )
                found += [str(field) for field in about.get("fields", []) if field in promised]
    return found


def promise_changes(links: Iterable[PlanSupplierLink]) -> dict[int, list[str]]:
    """For each confirmed link, the promises changed since, in one query for all of them.

    A change made outside the panel's forms left no line, so an empty list says nothing.
    """
    confirmed = [(link, link.verified_at) for link in links if link.verified_at is not None]
    if not confirmed:
        return {}
    product_type = ContentType.objects.get_for_model(Product)
    plan_type = ContentType.objects.get_for_model(Plan)
    entries = list(
        LogEntry.objects.filter(
            Q(
                content_type=product_type,
                object_id__in={str(link.plan.product_id) for link, _at in confirmed},
            )
            | Q(
                content_type=plan_type, object_id__in={str(link.plan_id) for link, _at in confirmed}
            ),
            action_time__gt=min(at for _link, at in confirmed),
        ).order_by("action_time")
    )
    changes: dict[int, list[str]] = {}
    for link, confirmed_at in confirmed:
        labels: list[str] = []
        for entry in entries:
            of_plan = entry.content_type_id == plan_type.pk
            target = link.plan_id if of_plan else link.plan.product_id
            if entry.object_id != str(target) or entry.action_time <= confirmed_at:
                continue
            labels += _changed_labels(entry, plan=link.plan, of_plan=of_plan)
        changes[link.pk] = [gettext(label) for label in dict.fromkeys(labels)]
    return changes
