"""Settings, model constraints, feed transport, concurrency, validation, CLI, and panel
tests for the read-only supplier catalog."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction


class TestSupplierSettings:
    @pytest.mark.parametrize(
        "raw",
        [
            "http://supplier.example/api/products",
            "https://supplier.example",
            "https://supplier.example/",
            "https://supplier.example/api/products?key=abc",
            "https://supplier.example/api/products#frag",
            "https://user:pass@supplier.example/api/products",
            "ftp://supplier.example/api/products",
        ],
    )
    def test_invalid_supplier_products_url_is_rejected(self, raw: str) -> None:
        from config.settings.base import supplier_products_url

        with pytest.raises(ImproperlyConfigured):
            supplier_products_url(raw)

    def test_valid_and_blank_supplier_products_url(self) -> None:
        from config.settings.base import supplier_products_url

        assert supplier_products_url("") == ""
        assert (
            supplier_products_url(" https://supplier.example/v1/products ")
            == "https://supplier.example/v1/products"
        )

    @pytest.mark.parametrize("raw", ["Bad Header", "X-Key\r\nInjected: 1", "X:Key", ""])
    def test_invalid_supplier_header_name_is_rejected(self, raw: str) -> None:
        from config.settings.base import supplier_header_name

        with pytest.raises(ImproperlyConfigured):
            supplier_header_name(raw)

    def test_valid_supplier_header_name(self) -> None:
        from config.settings.base import supplier_header_name

        assert supplier_header_name("X-Api-Key") == "X-Api-Key"


@pytest.mark.django_db
class TestSupplierSnapshotModel:
    @pytest.mark.parametrize("rate", [Decimal("0"), Decimal("-5"), Decimal("100000001")])
    def test_usdt_rate_check_constraint_rejects_out_of_bounds(self, rate: Decimal) -> None:
        from apps.catalog.models import SupplierSnapshot

        with pytest.raises(IntegrityError), transaction.atomic():
            SupplierSnapshot.objects.create(key="primary", usdt_rate_toman=rate)

    @pytest.mark.parametrize("rate", [None, Decimal("1"), Decimal("100000000")])
    def test_usdt_rate_check_constraint_accepts_valid_values(self, rate: Decimal | None) -> None:
        from apps.catalog.models import SupplierSnapshot

        snap = SupplierSnapshot.objects.create(key=f"k-{rate}", usdt_rate_toman=rate)
        assert snap.usdt_rate_toman == rate
