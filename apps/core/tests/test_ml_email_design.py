from apps.core.email import render_email
from apps.core.views import EMAIL_PREVIEWS


def test_delivery_code_is_a_whole_selectable_value_in_the_body_only():
    code = "039271"
    subject, text, html = render_email(
        "delivery_code", {**EMAIL_PREVIEWS["delivery_code"], "code": code}
    )
    assert code not in subject
    assert code in text.splitlines()
    assert "user-select:all" in html
    assert 'dir="ltr"' in html
    assert html.count(code) == 1
    assert "<script" not in html.lower()


def test_only_the_live_delivery_notice_has_a_preview():
    assert "delivery_completed" in EMAIL_PREVIEWS
    assert "item_delivered" not in EMAIL_PREVIEWS
