"""The side menu in a browser whose scroll bars take room, as they do on Windows.

Below 1280px the open menu holds the page still, so the page's scroll bar goes and the page gets
wider. Unfold closes the menu at every change of the page's size, so it closed in the moment it
opened. The Chromium of the other browser tests hides its scroll bars, and none of them saw it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from playwright.sync_api import Browser, Page, expect

from apps.catalog.tests.test_admin_browser import open_panel as open_panel

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.browser]

OpenPanel = Callable[..., Page]
ORDERS = "/admin/orders/order/"
# Shorter than any page of the panel, so that every page has its scroll bar.
HEIGHT = 500


@pytest.fixture(scope="module")
def browser(browser: Browser) -> Iterator[Browser]:
    with_scroll_bars = browser.browser_type.launch(ignore_default_args=["--hide-scrollbars"])
    yield with_scroll_bars
    with_scroll_bars.close()


def _settle(page: Page) -> None:
    """Unfold answers a change of size one frame later: a look before that would still find
    the menu it is about to close."""
    page.evaluate("new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def _press_menu(page: Page) -> None:
    page.get_by_role("button", name="منو", exact=True).click()
    _settle(page)


def _page_width(page: Page) -> int:
    return int(page.evaluate("document.documentElement.clientWidth"))


@pytest.mark.parametrize("opened_at", [1000, 1440])
def test_the_menu_opens_though_the_page_gets_wider_and_escape_closes_it(
    open_panel: OpenPanel, opened_at: int
) -> None:
    page = open_panel(ORDERS, opened_at, HEIGHT)
    page.set_viewport_size({"width": 1000, "height": HEIGHT})
    # The styles keep the room of the bar free. An older Safari does not know that rule, and
    # there the menu must open without its help.
    page.evaluate("document.documentElement.style.scrollbarGutter = 'auto'")
    menu = page.locator("#nav-sidebar")
    expect(menu).to_be_hidden()
    assert _page_width(page) < 1000, "positive control: the scroll bar takes room"

    _press_menu(page)
    expect(menu).to_be_visible()
    assert _page_width(page) == 1000, "positive control: the menu took the scroll bar away"
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()


def test_a_page_that_grows_behind_the_open_menu_leaves_it_open(open_panel: OpenPanel) -> None:
    page = open_panel(ORDERS, 1000, HEIGHT)
    menu = page.locator("#nav-sidebar")
    _press_menu(page)
    expect(menu).to_be_visible()
    # As when a list behind it brings itself up to date and has more rows than before.
    page.locator("#content").evaluate("content => { content.style.paddingBlockEnd = '900px'; }")
    _settle(page)
    expect(menu).to_be_visible()


def test_at_exactly_1280px_the_menu_stands_beside_the_page_and_opens_again(
    open_panel: OpenPanel,
) -> None:
    """The styles give the menu its place beside the page from this width on, and Unfold took the
    same width for a narrow window: the menu was gone, and no press brought it back."""
    page = open_panel(ORDERS, 1280, HEIGHT)
    menu = page.locator("#nav-sidebar")
    _settle(page)
    expect(menu).to_be_visible()
    _press_menu(page)
    expect(menu).to_be_hidden()
    _press_menu(page)
    expect(menu).to_be_visible()
