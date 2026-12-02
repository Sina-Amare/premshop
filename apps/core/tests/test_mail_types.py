"""The mail history names every email the shop sends, in Persian."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.core.email_log import fingerprint
from apps.core.models import MailAttempt
from apps.core.views import EMAIL_PREVIEWS
from apps.notifications.models import Notification

LABELS = dict(MailAttempt._meta.get_field("template").choices)


def test_every_email_the_shop_sends_has_a_label():
    assert set(EMAIL_PREVIEWS) <= set(LABELS), set(EMAIL_PREVIEWS) - set(LABELS)


def test_an_order_email_has_one_name_in_both_logs():
    for key, label in Notification.Template.choices:
        assert str(LABELS[key]) == str(label), key


@pytest.mark.django_db
def test_a_mail_page_is_titled_by_its_type_and_hides_what_nobody_can_act_on(client):
    client.force_login(get_user_model().objects.create_superuser("panel@example.test"))
    attempt = MailAttempt.objects.create(
        template="delivery_code",
        recipient_hash=fingerprint("buyer@example.test"),
        status=MailAttempt.Status.REJECTED,
        error_type="SMTPRecipientsRefused",
    )
    body = client.get(reverse("admin:core_mailattempt_change", args=[attempt.pk])).content
    page = body.decode()
    assert "کد دیدن اطلاعات تحویل" in page
    assert "delivery_code" not in page
    assert attempt.recipient_hash not in page and "SMTPRecipientsRefused" not in page
    listing = client.get(reverse("admin:core_mailattempt_changelist")).content.decode()
    assert "کد دیدن اطلاعات تحویل" in listing
