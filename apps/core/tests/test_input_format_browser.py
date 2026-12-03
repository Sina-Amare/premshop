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
        # A valid Iranian mobile in any server-accepted spelling normalises; a bad paste stays for the server.
        ("phone", "+98 994 191 1533", "09941911533"),
        ("phone", "\u202a+98 (938) 516-56-79\u202c", "09385165679"),
        ("phone", "۰۹۹۴-۱۹۱-۱۵۳۳", "09941911533"),
        ("phone", "0098 938 516 5679", "09385165679"),
        ("phone", "0912abc3456789", "0912abc3456789"),
        ("phone", "09941911533999", "09941911533999"),
        ("phone", "123", "123"),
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


@pytest.mark.parametrize(
    ("typed", "kept", "hint_visible"),
    [
        ("09941911533999", "09941911533", False),
        ("093851656790", "09385165679", False),
        ("۰۹۹۴۱۹۱۱۵۳۳۹", "09941911533", False),
        ("0994-191-15339", "09941911533", False),
        ("99419115339", "9941911533", False),
        ("9899419115339", "989941911533", False),
        ("98099419115339", "9809941911533", False),
        ("+9899419115339", "+989941911533", False),
        ("+98099419115339", "+9809941911533", False),
        ("009899419115339", "00989941911533", False),
        ("0098099419115339", "009809941911533", False),
        ("1234124222222222222", "", True),
        ("02122334455", "0", True),
        ("+1234", "+", True),
        ("000123", "00", True),
        ("00994", "009", True),
        ("00981", "0098", True),
    ],
)
def test_phone_typing_keeps_only_iranian_mobile_prefixes(browser, typed, kept, hint_visible):
    page = browser.new_page()
    try:
        page.set_content('<input type="tel" maxlength="32" data-format="phone">')
        page.add_script_tag(path=str(SCRIPT))
        field = page.locator("input")
        field.click()
        for ch in typed:
            page.keyboard.insert_text(ch)
        assert field.input_value() == kept
        hint = page.locator("[data-keyboard-hint]")
        assert (hint.count() > 0 and hint.is_visible()) is hint_visible
        if hint_visible:
            assert hint.text_content() == "شماره‌ی موبایل باید ۱۱ رقم باشد و با ۰۹ شروع شود."
    finally:
        page.close()


def test_phone_typing_preserves_existing_digits_and_allows_middle_edits(browser):
    page = browser.new_page()
    try:
        page.set_content('<form><input type="tel" maxlength="32" data-format="phone"></form>')
        page.add_script_tag(path=str(SCRIPT))
        field = page.locator("input")
        field.click()
        page.keyboard.type("09385165679")
        # Typing a twelfth digit in the middle never shifts the last digit off.
        field.evaluate("el => el.setSelectionRange(4, 4)")
        page.keyboard.type("8")
        assert field.input_value() == "09385165679"
        assert field.evaluate("el => el.selectionStart") == 4
        # Deleting the 9 leaves a temporary invalid prefix (03…) so the user can fix it and re-type.
        field.evaluate("el => el.setSelectionRange(2, 2)")
        page.keyboard.press("Backspace")
        assert field.input_value() == "0385165679"
        page.keyboard.type("9")
        assert field.input_value() == "09385165679"
        # Replacing the prefix with a disallowed start restores it and shows the hint; submit hides it.
        field.evaluate("el => el.setSelectionRange(0, 2)")
        page.keyboard.type("1")
        assert field.input_value() == "09385165679"
        assert page.locator("[data-keyboard-hint]").is_visible()
        page.locator("form").evaluate("""f => {
              f.addEventListener('submit', e => e.preventDefault(), {once: true});
              f.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
            }""")
        assert page.locator("[data-keyboard-hint]").is_hidden()
        # A bad paste stays intact for the server and warns at once.
        field.evaluate("""el => {
              el.value = '1234124222222222222';
              el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertFromPaste'}));
            }""")
        assert field.input_value() == "1234124222222222222"
        assert page.locator("[data-keyboard-hint]").is_visible()
        # Clearing and starting a valid number hides the hint.
        field.evaluate("""el => {
              el.value = '';
              el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'deleteContentBackward'}));
            }""")
        assert page.locator("[data-keyboard-hint]").is_hidden()
        # A prefix with country code normalises on change.
        field.click()
        page.keyboard.type("+989385165679")
        field.dispatch_event("change")
        assert field.input_value() == "09385165679"
    finally:
        page.close()
