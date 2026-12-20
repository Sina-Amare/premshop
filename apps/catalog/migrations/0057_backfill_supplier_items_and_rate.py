"""Backfill shared SupplierSettings rate and indexed SupplierItem rows from snapshots."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import migrations
from django.db.models import F
from django.utils import timezone


def _parse_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    if not value.is_finite() or value < 0:
        return None
    return value.quantize(Decimal("0.0001"))


def _duration_label_from_requirements(reqs: dict[str, Any]) -> str:
    allowed = reqs.get("allowed_months")
    if isinstance(allowed, list) and allowed:
        valid = [m for m in allowed if isinstance(m, int) and not isinstance(m, bool) and m > 0]
        if valid:
            if len(valid) == 1:
                return f"{valid[0]}m"
            return f"{min(valid)}-{max(valid)}m"
    return ""


def _min_qty_from_requirements(reqs: dict[str, Any]) -> int:
    fixed = reqs.get("quantity_fixed")
    if isinstance(fixed, int) and not isinstance(fixed, bool) and fixed >= 1:
        return fixed
    return 1


def _backfill_forward(apps: Any, schema_editor: Any) -> None:
    from apps.catalog import supplier_feed

    SupplierSettings = apps.get_model("catalog", "SupplierSettings")
    SupplierSnapshot = apps.get_model("catalog", "SupplierSnapshot")
    SupplierItem = apps.get_model("catalog", "SupplierItem")

    primary_with_rate = SupplierSnapshot.objects.filter(
        key="primary", usdt_rate_toman__isnull=False
    ).first()
    if primary_with_rate is not None:
        chosen_rate = primary_with_rate.usdt_rate_toman
    else:
        recent_with_rate = (
            SupplierSnapshot.objects.filter(usdt_rate_toman__isnull=False)
            .order_by(F("fetched_at").desc(nulls_last=True), "sort_order", "id")
            .first()
        )
        chosen_rate = recent_with_rate.usdt_rate_toman if recent_with_rate is not None else None

    SupplierSettings.objects.update_or_create(
        id=1,
        defaults={
            "usdt_rate_toman": chosen_rate,
            "mirrored_usdt_rate_toman": chosen_rate,
            "mirrored_rate_synced": True,
        },
    )
    if SupplierSnapshot.objects.exists():
        SupplierSnapshot.objects.update(usdt_rate_toman=chosen_rate, rate_mirrored=True)

    now = timezone.now()
    valid_stock = {"in_stock", "manual", "out_of_stock", "unknown"}
    for snapshot in SupplierSnapshot.objects.all().iterator():
        raw_items = snapshot.items if isinstance(snapshot.items, list) else []
        seen_at = snapshot.fetched_at or now
        for idx, raw in enumerate(raw_items):
            if not isinstance(raw, dict):
                continue
            product_id = str(raw.get("product_id", "")).strip()[:128]
            name = str(raw.get("name", "")).strip()[:500]
            if not product_id or not name:
                continue
            description = str(raw.get("description", "") or "")
            price_val = _parse_decimal(raw.get("price_amount", "0"))
            if price_val is None:
                continue
            currency = (
                str(raw.get("price_currency") or snapshot.currency or "USD").strip().upper()[:12]
            )
            usd_equiv = price_val if currency in {"USD", "USDT"} else None
            stock_status = str(raw.get("stock_status", "unknown")).strip()
            if stock_status not in valid_stock:
                stock_status = "unknown"
            raw_avail = raw.get("available")
            available = (
                raw_avail
                if isinstance(raw_avail, int) and not isinstance(raw_avail, bool) and raw_avail >= 0
                else None
            )
            raw_sold = raw.get("sold", 0)
            sold = (
                raw_sold
                if isinstance(raw_sold, int) and not isinstance(raw_sold, bool) and raw_sold >= 0
                else 0
            )
            raw_index = raw.get("source_index", idx)
            source_index = (
                raw_index
                if isinstance(raw_index, int) and not isinstance(raw_index, bool) and raw_index >= 0
                else idx
            )
            reqs = (
                raw.get("purchase_requirements")
                if isinstance(raw.get("purchase_requirements"), dict)
                else {}
            )
            promos = raw.get("promotions") if isinstance(raw.get("promotions"), list) else []
            section_key = supplier_feed.classify_section(name)
            warranty = supplier_feed.extract_warranty(name, description)
            search_text = supplier_feed.fold_for_match(f"{name} {product_id} {description}")
            SupplierItem.objects.update_or_create(
                supplier_id=snapshot.pk,
                product_id=product_id,
                defaults={
                    "source_index": source_index,
                    "is_active": True,
                    "removed_at": None,
                    "name": name,
                    "name_sort_key": supplier_feed.fold_for_match(name)[:1000],
                    "description": description,
                    "search_text": search_text,
                    "price_amount": price_val,
                    "price_currency": currency,
                    "usd_equivalent_price": usd_equiv,
                    "secondary_price_amount": None,
                    "secondary_price_currency": "",
                    "stock_status": stock_status,
                    "available": available,
                    "sold": sold,
                    "stock_inferred_oos": False,
                    "section_key": section_key,
                    "product_type": str(raw.get("product_type", "") or "").strip()[:64],
                    "access_type": "",
                    "duration_days": None,
                    "duration_label": _duration_label_from_requirements(reqs),
                    "min_quantity": _min_qty_from_requirements(reqs),
                    "max_quantity": None,
                    "region": "",
                    "upstream_category": "",
                    "warranty_bucket": warranty.bucket,
                    "warranty_min_days": warranty.min_days,
                    "warranty_summary": warranty.summary[:300],
                    "structured_warranty_days": None,
                    "promotions": promos,
                    "purchase_requirements": reqs,
                    "first_seen_at": seen_at,
                    "last_seen_at": seen_at,
                },
            )
        if snapshot.fetched_at is not None:
            SupplierSnapshot.objects.filter(pk=snapshot.pk).update(
                items_synced_at=snapshot.fetched_at
            )


def _backfill_reverse(apps: Any, schema_editor: Any) -> None:
    SupplierSettings = apps.get_model("catalog", "SupplierSettings")
    SupplierSnapshot = apps.get_model("catalog", "SupplierSnapshot")

    settings_row = SupplierSettings.objects.filter(id=1).first()
    if settings_row is not None and SupplierSnapshot.objects.exists():
        SupplierSnapshot.objects.update(usdt_rate_toman=settings_row.usdt_rate_toman)


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0056_multi_supplier_models"),
    ]

    operations = [
        migrations.RunPython(_backfill_forward, _backfill_reverse),
    ]
