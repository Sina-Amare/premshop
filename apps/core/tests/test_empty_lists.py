"""An empty list says why it is empty: nothing recorded yet, or a search or filter that hides
what is there. The two need different next steps."""

import pytest
from django.contrib.auth.models import Permission
from django.urls import reverse

from apps.accounts.models import User
from apps.core.email_log import fingerprint
from apps.core.models import MailAttempt, SmsAttempt
from apps.core.sms_log import phone_fingerprint

pytestmark = pytest.mark.django_db

NOTHING_YET = "هنوز موردی ثبت نشده است"
HIDDEN = "چیزی پیدا نکردیم"
CLEAR = "پاک کردن جستجو و فیلترها"


@pytest.fixture
def owner(client) -> User:
    user = User.objects.create_superuser("owner@example.test")
    client.force_login(user)
    return user


@pytest.mark.parametrize(
    "name,title,explains",
    [
        ("core_mailattempt", "هنوز ایمیلی فرستاده نشده است", "هر ایمیلی که فروشگاه بفرستد"),
        ("core_smsattempt", "هنوز پیامکی فرستاده نشده است", "هر پیامکی که فروشگاه بفرستد"),
        ("notifications_notification", "هنوز پیامی فرستاده نشده است", "پیام‌های هر سفارش"),
        (
            "orders_credentialaccesslog",
            "هنوز همکاری این اطلاعات را باز نکرده است",
            "هر بار که همکاری اطلاعات فعال‌سازی یا تحویل یک مشتری را باز کند",
        ),
    ],
)
def test_an_empty_log_says_what_will_appear_in_it(client, owner, name, title, explains):
    body = client.get(reverse(f"admin:{name}_changelist")).content.decode()
    assert title in body and explains in body
    # There is no filter to clear and nothing an operator could add by hand.
    assert HIDDEN not in body and CLEAR not in body


@pytest.mark.parametrize(
    "name,filtered",
    [("core_mailattempt", "status__exact=blocked"), ("core_smsattempt", "status__exact=blocked")],
)
def test_a_filter_that_hides_everything_offers_the_way_back(client, owner, name, filtered):
    MailAttempt.objects.create(
        template="password_reset",
        recipient_hash=fingerprint("buyer@example.test"),
        status=MailAttempt.Status.ACCEPTED,
    )
    SmsAttempt.objects.create(
        kind=SmsAttempt.Kind.LOGIN_CODE,
        mode=SmsAttempt.Mode.BULK,
        recipient_hash=phone_fingerprint("09121234567"),
        status=SmsAttempt.Status.ACCEPTED,
    )
    url = reverse(f"admin:{name}_changelist")
    body = client.get(f"{url}?{filtered}").content.decode()
    assert HIDDEN in body and f'href="?">{CLEAR}</a>' in body
    # What the log says while it holds nothing at all.
    assert "فرستاده نشده است" not in body


@pytest.mark.parametrize(
    "name,recipient,words",
    [
        (
            "core_mailattempt",
            "nobody@example.test",
            "فقط ایمیل‌های همین نشانی را می‌بینید",
        ),
        ("core_smsattempt", "09129999999", "فقط پیامک‌های همین شماره را می‌بینید"),
    ],
)
def test_a_search_in_a_log_says_that_it_is_on(client, owner, name, recipient, words):
    url = reverse(f"admin:{name}_changelist")
    body = client.post(url, {"recipient": recipient}, follow=True).content.decode()
    assert words in body and HIDDEN in body
    # The address or number searched for is never printed back.
    assert recipient not in body


def test_an_empty_list_offers_adding_only_to_those_who_may(client, owner):
    url, add = reverse("admin:orders_discountcode_changelist"), reverse(
        "admin:orders_discountcode_add"
    )
    empty = client.get(url).content.decode().split('class="list-empty"', 1)[1]
    assert f'href="{add}"' in empty.split("</div>", 1)[0]
    staff = User.objects.create_user("staff@example.test", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_discountcode"))
    client.force_login(staff)
    body = client.get(url).content.decode()
    assert NOTHING_YET in body and f'href="{add}"' not in body
