"""Migration 0058 forward/reverse determinism and round-trip safety on PostgreSQL."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

pytestmark = pytest.mark.django_db(transaction=True)
BEFORE = [("catalog", "0057_backfill_supplier_items_and_rate")]
AFTER = [("catalog", "0058_reclassify_supplier_sections")]


def _migrate(target: list[tuple[str, str]]) -> Any:
    executor = MigrationExecutor(connection)
    executor.migrate(target)
    return executor.loader.project_state(target).apps


def test_migration_0058_round_trip_preserves_figma_historical_changes_and_fresh_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fresh empty install: 0057 -> 0058 -> 0057 must succeed cleanly with zero rows.
    _migrate(BEFORE)
    try:
        _migrate(AFTER)
        apps_before = _migrate(BEFORE)

        SupplierSnapshot = apps_before.get_model("catalog", "SupplierSnapshot")
        SupplierItem = apps_before.get_model("catalog", "SupplierItem")
        SupplierItemChange = apps_before.get_model("catalog", "SupplierItemChange")

        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="mig-0058",
            display_name="Migration Shop",
            currency="USD",
            item_count=8,
            fetched_at=now,
            items_synced_at=now,
        )

        common = {
            "supplier": snap,
            "product_type": "account",
            "price_amount": Decimal("5.00"),
            "price_currency": "USD",
            "usd_equivalent_price": Decimal("5.00"),
            "stock_status": "in_stock",
        }
        SupplierItem.objects.bulk_create(
            [
                SupplierItem(
                    product_id="p-figma",
                    source_index=0,
                    name="Figma Pro 1M",
                    search_text="figma pro 1m p-figma",
                    section_key="ai_coding_writing",
                    **common,
                ),
                SupplierItem(
                    product_id="p-freepik",
                    source_index=1,
                    name="Freepik Premium 1Y",
                    search_text="freepik premium 1y p-freepik",
                    section_key="ai_video_image",
                    **common,
                ),
                SupplierItem(
                    product_id="p-adobe",
                    source_index=2,
                    name="Adobe Photoshop CC",
                    search_text="adobe photoshop cc p-adobe",
                    section_key="editing_media",
                    **common,
                ),
                SupplierItem(
                    product_id="p-spotify",
                    source_index=3,
                    name="Spotify Premium 1M",
                    search_text="spotify premium 1m p-spotify",
                    section_key="editing_media",
                    **common,
                ),
                SupplierItem(
                    product_id="p-api",
                    source_index=4,
                    name="OpenAI API Credits $20",
                    search_text="openai api credits $20 p-api",
                    section_key="chatgpt",
                    **common,
                ),
                SupplierItem(
                    product_id="p-gpt-plus",
                    source_index=5,
                    name="GPT Plus 1M",
                    search_text="gpt plus 1m p-gpt-plus",
                    section_key="other",
                    **common,
                ),
                SupplierItem(
                    product_id="p-repurposed",
                    source_index=6,
                    name="1 Month Bundle",
                    search_text="1 month bundle p-repurposed",
                    upstream_category="Spotify",
                    section_key="editing_media",
                    **common,
                ),
                SupplierItem(
                    product_id="p-old-media",
                    source_index=7,
                    name="Promo Pack",
                    search_text="promo pack p-old-media",
                    upstream_category="NordVPN",
                    section_key="vpn_security",
                    **common,
                ),
            ]
        )

        # Historical changes: Figma, Adobe, Spotify, PLUS two rows whose historical category
        # differs from the current item's upstream_category, PLUS a pre-0058 GPT Plus row
        # that was already in chatgpt from a historical upstream_category.
        c_figma = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-figma",
            item_name="Figma Pro 1M",
            section_key="ai_coding_writing",
            kind="added",
        )
        c_adobe = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-adobe",
            item_name="Adobe Photoshop CC",
            section_key="editing_media",
            kind="price_drop",
        )
        c_spotify = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-spotify",
            item_name="Spotify Premium 1M",
            section_key="editing_media",
            kind="restocked",
        )
        c_repurposed_vpn = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-repurposed",
            item_name="1 Month Bundle",
            section_key="vpn_security",
            kind="price_drop",
        )
        c_old_media = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-old-media",
            item_name="Promo Pack",
            section_key="editing_media",
            kind="added",
        )
        c_gpt_hist = SupplierItemChange.objects.create(
            supplier=snap,
            product_id="p-gpt-plus",
            item_name="GPT Plus 1M",
            section_key="chatgpt",
            kind="price_hike",
        )

        # Forward migration must be frozen and independent of runtime supplier_feed rules.
        with monkeypatch.context() as mp:
            mp.setattr(
                "apps.catalog.supplier_feed.classify_item_section",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    AssertionError("runtime classifier called")
                ),
            )
            for _ in range(2):
                apps_after = _migrate(AFTER)
                items_after = {
                    row.product_id: row.section_key
                    for row in apps_after.get_model("catalog", "SupplierItem").objects.filter(
                        supplier_id=snap.pk
                    )
                }
                assert items_after == {
                    "p-figma": "design_editing",
                    "p-freepik": "design_editing",
                    "p-adobe": "design_editing",
                    "p-spotify": "streaming_media",
                    "p-api": "ai_api_credits",
                    "p-gpt-plus": "chatgpt",
                    "p-repurposed": "streaming_media",
                    "p-old-media": "vpn_security",
                }
                changes_after = {
                    row.pk: row.section_key
                    for row in apps_after.get_model("catalog", "SupplierItemChange").objects.filter(
                        supplier_id=snap.pk
                    )
                }
                assert changes_after == {
                    c_figma.pk: "design_editing",
                    c_adobe.pk: "design_editing",
                    c_spotify.pk: "streaming_media",
                    c_repurposed_vpn.pk: "vpn_security",
                    c_old_media.pk: "editing_media",
                    c_gpt_hist.pk: "chatgpt",
                }

                apps_rev = _migrate(BEFORE)
                items_rev = {
                    row.product_id: row.section_key
                    for row in apps_rev.get_model("catalog", "SupplierItem").objects.filter(
                        supplier_id=snap.pk
                    )
                }
                assert items_rev == {
                    "p-figma": "ai_coding_writing",
                    "p-freepik": "ai_video_image",
                    "p-adobe": "editing_media",
                    "p-spotify": "editing_media",
                    "p-api": "chatgpt",
                    "p-gpt-plus": "other",
                    "p-repurposed": "editing_media",
                    "p-old-media": "vpn_security",
                }
                changes_rev = {
                    row.pk: row.section_key
                    for row in apps_rev.get_model("catalog", "SupplierItemChange").objects.filter(
                        supplier_id=snap.pk
                    )
                }
                assert changes_rev == {
                    c_figma.pk: "ai_coding_writing",
                    c_adobe.pk: "editing_media",
                    c_spotify.pk: "editing_media",
                    c_repurposed_vpn.pk: "vpn_security",
                    c_old_media.pk: "editing_media",
                    c_gpt_hist.pk: "chatgpt",
                }
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
