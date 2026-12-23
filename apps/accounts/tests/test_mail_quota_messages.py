import pytest
from django.contrib.messages import ERROR, SUCCESS
from django.contrib.messages.storage.base import Message
from django.template.loader import render_to_string


@pytest.mark.parametrize(
    "level,tone,role", [(ERROR, "error", "alert"), (SUCCESS, "success", "status")]
)
def test_account_feedback_distinguishes_refused_mail_from_success(level, tone, role):
    markup = render_to_string(
        "accounts/_account_base.html",
        {
            "messages": [Message(level, "سهمیه‌ی ارسال ایمیل تمام شده است.")],
            "csrf_token": "fixture",
        },
    )
    assert f'data-notice="{tone}" role="{role}"' in markup
    assert "سهمیه‌ی ارسال ایمیل تمام شده است." in markup
