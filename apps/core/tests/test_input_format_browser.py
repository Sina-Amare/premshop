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
        ("amount", "-10", "-10"),
        # A panel number keeps Persian digits as Latin, and the point and minus for the server.
        ("number", "۱۲۵۰۰۰۰", "1250000"),
        ("number", "-10", "-10"),
        ("number", "150000.00", "150000.00"),
        ("number", "1,500,000", "1500000"),
        # A price with cents: a slash is a point in Iran, and a comma stays for the server to refuse.
        # Dropped, 19,99 was saved as 1999 dollars.
        ("decimal", "۱۹٫۹۹", "19.99"),
        ("decimal", "۱۹/۹۹", "19.99"),
        ("decimal", "$19.99", "19.99"),
        ("decimal", "19,99", "19,99"),
        ("decimal", "۱۹،۹۹", "19,99"),
        ("decimal", "19 99", "19 99"),
        # A valid Iranian mobile in any server-accepted spelling normalises; a bad paste stays for the server.
        ("phone", "+98 994 123 4567", "09941234567"),
        ("phone", "\u202a+98 (938) 123-45-67\u202c", "09381234567"),
        ("phone", "۰۹۹۴-۱۲۳-۴۵۶۷", "09941234567"),
        ("phone", "0098 938 123 4567", "09381234567"),
        ("phone", "0912abc3456789", "0912abc3456789"),
        ("phone", "09941234567999", "09941234567999"),
        ("phone", "09888888888", "09888888888"),
        ("phone", "+98 988 888 8888", "+98 988 888 8888"),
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


@pytest.mark.parametrize("comma", ["،", "٬", ","])
def test_a_comma_typed_in_a_price_with_cents_stays_where_it_was_typed(browser, comma):
    """The caret went before it, so 19،99 became "1999,": one comma away from 1999 dollars."""
    page = browser.new_page()
    try:
        page.set_content('<input data-format="decimal">')
        page.add_script_tag(path=str(SCRIPT))
        page.locator("input").press_sequentially(f"۱۹{comma}۹۹")
        assert page.locator("input").input_value() == "19,99"
    finally:
        page.close()


FORMAT_HINT = "شماره‌ی موبایل باید ۱۱ رقم باشد و با ۰۹ شروع شود."
PREFIX_HINT = "پیش‌شماره‌ی موبایل درست نیست."


@pytest.mark.parametrize(
    ("typed", "kept", "expected_hint"),
    [
        ("09941234567999", "09941234567", None),
        ("093812345670", "09381234567", None),
        ("090012345679", "09001234567", None),
        ("092312345679", "09231234567", None),
        ("094112345679", "09411234567", None),
        ("099812345679", "09981234567", None),
        ("099912345679", "09991234567", None),
        ("۰۹۹۴۱۲۳۴۵۶۷۹", "09941234567", None),
        ("0994-123-45679", "09941234567", None),
        ("99412345679", "9941234567", None),
        ("9899412345679", "989941234567", None),
        ("98099412345679", "9809941234567", None),
        ("+9899412345679", "+989941234567", None),
        ("+98099412345679", "+9809941234567", None),
        ("009899412345679", "00989941234567", None),
        ("0098099412345679", "009809941234567", None),
        ("1234124222222222222", "", FORMAT_HINT),
        ("02122334455", "0", FORMAT_HINT),
        ("+1234", "+", FORMAT_HINT),
        ("000123", "00", FORMAT_HINT),
        ("00994", "009", FORMAT_HINT),
        ("00981", "0098", FORMAT_HINT),
        ("09888888888", "09", PREFIX_HINT),
        ("09555555555", "09", PREFIX_HINT),
        ("09666666666", "09", PREFIX_HINT),
        ("09777777777", "09", PREFIX_HINT),
        ("0906", "090", PREFIX_HINT),
        ("0924", "092", PREFIX_HINT),
        ("0942", "094", PREFIX_HINT),
        ("0997", "099", PREFIX_HINT),
        ("+9898", "+989", PREFIX_HINT),
        ("988", "98", PREFIX_HINT),
    ],
)
def test_phone_typing_keeps_only_iranian_mobile_prefixes(browser, typed, kept, expected_hint):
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
        assert (hint.count() > 0 and hint.is_visible()) is (expected_hint is not None)
        if expected_hint is not None:
            assert hint.locator("[data-hint-body]").text_content() == expected_hint
    finally:
        page.close()


def test_a_letter_typed_into_a_phone_field_is_dropped_with_a_visible_error(browser):
    page = browser.new_page()
    try:
        page.set_content(
            '<svg><symbol id="i-alert" viewBox="0 0 24 24"><path d="M12 3.5 2.5 20h19Z"/></symbol></svg>'
            '<input type="tel" maxlength="32" data-format="phone">'
        )
        page.add_script_tag(path=str(SCRIPT))
        field = page.locator("input")
        field.click()
        page.keyboard.insert_text("0")
        page.keyboard.insert_text("ش")
        assert field.input_value() == "0"
        hint = page.locator("[data-keyboard-hint]")
        assert hint.is_visible()
        assert hint.locator("[data-hint-body]").text_content() == FORMAT_HINT
        # Colour alone is not the cue: the word «خطا» is on the page.
        assert hint.locator("[data-hint-cue]").text_content() == "خطا"
        # The outline icon keeps its stroke and no fill, as the shop's other icons do.
        icon = hint.locator(".field__format-hint__icon")
        assert icon.evaluate("e => [getComputedStyle(e).fill, getComputedStyle(e).stroke]") != [
            "rgb(0, 0, 0)",
            "none",
        ]
        page.keyboard.insert_text("9")
        assert field.input_value() == "09" and hint.is_hidden()
    finally:
        page.close()


def test_phone_typing_preserves_existing_digits_and_allows_middle_edits(browser):
    page = browser.new_page()
    try:
        page.set_content('<form><input type="tel" maxlength="32" data-format="phone"></form>')
        page.add_script_tag(path=str(SCRIPT))
        field = page.locator("input")
        field.click()
        page.keyboard.type("09381234567")
        # Typing a twelfth digit in the middle never shifts the last digit off.
        field.evaluate("el => el.setSelectionRange(4, 4)")
        page.keyboard.type("8")
        assert field.input_value() == "09381234567"
        assert field.evaluate("el => el.selectionStart") == 4
        # Deleting the 9 leaves a temporary invalid prefix (03…) so the user can fix it and re-type.
        field.evaluate("el => el.setSelectionRange(2, 2)")
        page.keyboard.press("Backspace")
        assert field.input_value() == "0381234567"
        page.keyboard.type("9")
        assert field.input_value() == "09381234567"
        # Replacing the prefix with a disallowed start restores it and shows the hint; submit hides it.
        field.evaluate("el => el.setSelectionRange(0, 2)")
        page.keyboard.type("1")
        assert field.input_value() == "09381234567"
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
        page.keyboard.type("+989381234567")
        field.dispatch_event("change")
        assert field.input_value() == "09381234567"
    finally:
        page.close()
