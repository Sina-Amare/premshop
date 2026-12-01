from apps.core.email import render_email
from apps.core.views import EMAIL_PREVIEWS


def test_delivery_code_leads_the_subject_and_is_one_selectable_value_in_the_body():
    # Gmail and iOS offer their own copy control for a code they find in the subject; the
    # code works only in the signed-in session that asked for it, for ten minutes.
    code = "039271"
    subject, text, html = render_email(
        "delivery_code", {**EMAIL_PREVIEWS["delivery_code"], "code": code}
    )
    assert subject.startswith(code + " ")
    assert code in text.splitlines()
    assert "user-select:all" in html
    assert 'dir="ltr"' in html
    assert html.count(code) == 2, "the code itself and the fill-in button's link"
    assert "<script" not in html.lower()


def test_every_email_heading_has_the_same_style():
    import re

    styles = {
        name: re.search(r"<h1 style=\"([^\"]*)\"", render_email(name, context)[2])
        for name, context in EMAIL_PREVIEWS.items()
    }
    assert all(styles.values()), [name for name, found in styles.items() if not found]
    assert len({found.group(1) for found in styles.values() if found}) == 1


def test_only_the_live_delivery_notice_has_a_preview():
    assert "delivery_completed" in EMAIL_PREVIEWS
    assert "item_delivered" not in EMAIL_PREVIEWS


def test_the_code_email_offers_a_button_that_fills_the_code_in():
    context = {**EMAIL_PREVIEWS["delivery_code"], "code": "039271"}
    _, text, html = render_email("delivery_code", context)
    link = context["order_url"] + "#code=039271"
    assert f'href="{link}"' in html and "وارد کردن کد" in html
    assert link in text
