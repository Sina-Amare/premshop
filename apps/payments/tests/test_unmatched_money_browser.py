"""The daily page leads to the form of the list below what is open, and each press answers where
the operator is looking."""

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from apps.accounts.models import User
from apps.catalog.tests.test_admin_browser import open_panel as open_panel
from apps.core.formatting import input_jalali
from apps.payments.models import UnmatchedMoney
from apps.payments.tests.test_unmatched_money import listed

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]


@pytest.mark.parametrize("width", [390, 1440])
def test_every_press_answers_on_the_screen(open_panel, width):
    operator = User.objects.get(email="operator@example.test")
    for n in range(8):
        listed(operator, 10_000 + n)
    page = open_panel(reverse("admin:orders_order_reconciliation"), width)
    page.get_by_role("link", name="ثبت پول بلاتکلیف").click()
    save = page.locator(".order-payment-form button[type=submit]")

    save.click()
    expect(page.locator("#id_amount")).to_be_focused()
    expect(page.locator("#id_amount")).to_be_in_viewport()

    page.locator("#id_amount").fill("7000")
    page.locator("#id_bank_ref").fill("TR-1")
    page.locator("#id_arrived_on").fill(input_jalali(timezone.localdate()))
    save.click()
    asked = page.locator("[data-focus-on-load]")
    expect(asked).to_be_focused()
    expect(asked).to_be_in_viewport()

    save.click()
    expect(page.get_by_text("پول در فهرست ثبت شد.")).to_be_in_viewport()
    # The day the operator came from is still the way back.
    back = page.locator(".order-page__ways a").get_attribute("href")
    assert back.startswith(reverse("admin:orders_order_reconciliation"))
    assert UnmatchedMoney.objects.filter(amount=7000).exists()
