"""Fields that format as they are typed never turn a paste into a different value.

Whatever the script cannot clean without guessing stays as pasted, so the server refuses
it as it does with JavaScript off, rather than accepting what the dropped characters glued.
"""

from pathlib import Path

import pytest
from django.conf import settings

SCRIPT = Path(settings.BASE_DIR) / "static" / "js" / "input-format.js"


@pytest.mark.parametrize(
    ("kind", "typed", "kept"),
    [
        ("email", "Sina <sina@gmail.com>", "Sina <sina@gmail.com>"),
        ("email", "mailto:someone@gmail.com", "mailto:someone@gmail.com"),
        ("email", "sina@outlook.com (personal)", "sina@outlook.com (personal)"),
        ("username", "https://t.me/sina_a", "https://t.me/sina_a"),
        ("username", "my-name", "my-name"),
        # Persian digits turn Latin, a Persian letter goes (the keyboard hint says why), ends trim.
        ("email", " sina۱۲@gmail.com ", "sina12@gmail.com"),
        ("email", "sinaس@gmail.com", "sina@gmail.com"),
        # A decimal amount keeps its point for the server to refuse; read without it, it was 100 times more.
        ("amount", "150000.00", "150,000.00"),
        ("amount", "۱۵۰۰۰۰٫۵", "150,000.5"),
        ("amount", "۱۵۰۰۰۰۰", "1,500,000"),
    ],
)
def test_a_formatted_field_never_glues_a_paste_into_another_value(browser, kind, typed, kept):
    page = browser.new_page()
    try:
        page.set_content(f'<input data-format="{kind}">')
        page.add_script_tag(path=str(SCRIPT))
        page.locator("input").fill(typed)
        assert page.locator("input").input_value() == kept
    finally:
        page.close()
