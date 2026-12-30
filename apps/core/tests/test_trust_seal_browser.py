"""The seal's picture comes from Enamad's own server, which does not answer from abroad."""

from __future__ import annotations

from typing import Any

import pytest
from django.urls import reverse
from playwright.sync_api import Route, expect

from apps.core.tests.test_trust_seal import HOST, seal  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]

PIXEL = (
    b"<svg xmlns='http://www.w3.org/2000/svg' width='88' height='96'>"
    b"<rect width='88' height='96' fill='blue'/></svg>"
)


@pytest.mark.parametrize("answer", ["silence", "refusal", "picture"])
@pytest.mark.usefixtures("seal")
def test_a_seal_that_does_not_come_leaves_its_name_and_a_finished_page(
    browser: Any, live_server: Any, answer: str
) -> None:
    def answers(route: Route) -> None:
        if answer == "refusal":
            route.fulfill(status=403, content_type="text/html", body="no")
        elif answer == "picture":
            route.fulfill(content_type="image/svg+xml", body=PIXEL)

    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        page = context.new_page()
        page.clock.install()
        page.route(f"{HOST}/**", answers)
        page.goto(live_server.url + reverse("faq"), wait_until="domcontentloaded")
        link = page.locator(".v-footer__seal a")
        if answer == "silence":
            expect(link.locator("img")).to_have_count(1)
            assert page.evaluate("document.readyState") == "interactive", "the tab still loads"
        page.clock.fast_forward(20_000)
        page.wait_for_load_state("load", timeout=5_000)
        expect(link).to_have_attribute("href", f"{HOST}/?id=123456&Code=AbC123")
        expect(link.locator("img")).to_have_count(1 if answer == "picture" else 0)
        name = page.locator(".v-footer__seal").get_by_text("نماد اعتماد الکترونیکی")
        expect(name).to_have_count(1)
        expect(name).to_be_visible()
        if answer != "picture":
            expect(page.get_by_role("link", name="نماد اعتماد الکترونیکی")).to_be_visible()
    finally:
        context.close()
