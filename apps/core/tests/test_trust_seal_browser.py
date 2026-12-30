"""Enamad's own server draws the seal and does not answer from abroad: the shop's copy stands in."""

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
def test_the_seal_is_seen_and_the_page_finishes_whatever_its_server_does(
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
        picture = link.locator("img")
        behind = "el => getComputedStyle(el).backgroundImage"
        if answer == "silence":
            assert page.evaluate("document.readyState") == "interactive", "the tab still loads"
            assert "enamad" in picture.evaluate(behind), "the copy is there before any answer"
        page.clock.fast_forward(20_000)
        page.wait_for_load_state("load", timeout=5_000)
        expect(link).to_have_attribute("href", f"{HOST}/?id=123456&Code=AbC123")
        shown = picture.evaluate("async el => { await el.decode(); return el.currentSrc; }")
        assert shown.startswith(HOST if answer == "picture" else f"{live_server.url}/static/")
        if answer == "picture":
            assert picture.evaluate(behind) == "none", "nothing shows through Enamad's own"
        expect(picture).to_be_visible()
    finally:
        context.close()
