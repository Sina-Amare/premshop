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
AFTER = [("catalog", "0059_reclassify_supplier_sections")]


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
                    product_id="p-gpt-plus-already",
                    source_index=8,
                    name="GPT Plus 1M",
                    search_text="gpt plus 1m p-gpt-plus-already",
                    section_key="chatgpt",
                    **common,
                ),
                SupplierItem(
                    product_id="p-figma-already",
                    source_index=9,
                    name="Figma Pro 1M",
                    search_text="figma pro 1m p-figma-already",
                    section_key="design_editing",
                    **common,
                ),
                SupplierItem(
                    product_id="p-ambiguous-media",
                    source_index=10,
                    name="Promo Pack",
                    search_text="promo pack p-ambiguous-media",
                    section_key="editing_media",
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
                    "p-gpt-plus-already": "chatgpt",
                    "p-figma-already": "design_editing",
                    "p-ambiguous-media": "other",
                    "p-repurposed": "streaming_media",
                    "p-old-media": "vpn_security",
                }
                assert "editing_media" not in items_after.values()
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
                    c_old_media.pk: "other",
                    c_gpt_hist.pk: "chatgpt",
                }
                assert "editing_media" not in changes_after.values()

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
                    "p-gpt-plus-already": "chatgpt",
                    "p-figma-already": "design_editing",
                    "p-ambiguous-media": "editing_media",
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


def test_migration_0057_fresh_install_legacy_snapshot_survives_0059_round_trip() -> None:
    """Rows created by 0057 using the runtime classifier must not be altered by 0059 rollback."""
    PRE_0057 = [("catalog", "0056_multi_supplier_models")]
    _migrate(PRE_0057)
    try:
        apps_0056 = MigrationExecutor(connection).loader.project_state(PRE_0057).apps
        SupplierSnapshot = apps_0056.get_model("catalog", "SupplierSnapshot")
        now = timezone.now()
        snap = SupplierSnapshot.objects.create(
            key="legacy-0057",
            display_name="Legacy Shop",
            currency="USD",
            item_count=2,
            fetched_at=now,
            items=[
                {
                    "product_id": "legacy-gpt-plus",
                    "name": "GPT Plus 1M",
                    "price_amount": "5.00",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "source_index": 0,
                },
                {
                    "product_id": "legacy-figma",
                    "name": "Figma Pro 1M",
                    "price_amount": "4.00",
                    "price_currency": "USD",
                    "stock_status": "in_stock",
                    "source_index": 1,
                },
            ],
        )

        apps_0057 = _migrate(BEFORE)
        before_map = {
            row.product_id: row.section_key
            for row in apps_0057.get_model("catalog", "SupplierItem").objects.filter(
                supplier_id=snap.pk
            )
        }
        assert before_map == {
            "legacy-gpt-plus": "chatgpt",
            "legacy-figma": "design_editing",
        }

        apps_after = _migrate(AFTER)
        after_map = {
            row.product_id: row.section_key
            for row in apps_after.get_model("catalog", "SupplierItem").objects.filter(
                supplier_id=snap.pk
            )
        }
        assert after_map == before_map

        apps_rev = _migrate(BEFORE)
        rev_map = {
            row.product_id: row.section_key
            for row in apps_rev.get_model("catalog", "SupplierItem").objects.filter(
                supplier_id=snap.pk
            )
        }
        assert rev_map == before_map
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


def test_prior_release_schema_inserts_succeed_after_0058_and_0059_migration() -> None:
    """Deploy rollback keeps the migrated schema; pre-0058 ORM writers omit previous_section_key."""
    apps_0057 = _migrate(BEFORE)
    OldSnapshot = apps_0057.get_model("catalog", "SupplierSnapshot")
    OldItem = apps_0057.get_model("catalog", "SupplierItem")
    OldChange = apps_0057.get_model("catalog", "SupplierItemChange")

    try:
        apps_0059 = _migrate(AFTER)
        now = timezone.now()
        snap = OldSnapshot.objects.create(
            key="rollback-writer",
            display_name="Rollback Writer Shop",
            currency="USD",
            item_count=1,
            fetched_at=now,
            items_synced_at=now,
        )
        # Execute real INSERTs generated by the pre-0058 models against the 0059-migrated tables.
        old_item = OldItem.objects.create(
            supplier=snap,
            product_id="old-release-item",
            source_index=0,
            name="ChatGPT Plus 1M",
            search_text="chatgpt plus 1m old-release-item",
            product_type="account",
            price_amount=Decimal("5.00"),
            price_currency="USD",
            usd_equivalent_price=Decimal("5.00"),
            stock_status="in_stock",
            section_key="chatgpt",
        )
        old_change = OldChange.objects.create(
            supplier=snap,
            item=old_item,
            product_id="old-release-item",
            item_name="ChatGPT Plus 1M",
            section_key="chatgpt",
            kind="added",
        )

        NewItem = apps_0059.get_model("catalog", "SupplierItem")
        NewChange = apps_0059.get_model("catalog", "SupplierItemChange")
        assert NewItem.objects.get(pk=old_item.pk).previous_section_key == ""
        assert NewChange.objects.get(pk=old_change.pk).previous_section_key == ""

        # Down-migration back to 0057 keeps those rows intact.
        apps_rev = _migrate(BEFORE)
        assert (
            apps_rev.get_model("catalog", "SupplierItem").objects.get(pk=old_item.pk).section_key
            == "chatgpt"
        )
        assert (
            apps_rev.get_model("catalog", "SupplierItemChange")
            .objects.get(pk=old_change.pk)
            .section_key
            == "chatgpt"
        )
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
