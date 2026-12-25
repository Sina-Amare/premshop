from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from PIL import Image

from apps.catalog.models import Banner

pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 29, 14, 30, tzinfo=UTC)
END = START + timedelta(hours=2)


def upload(size=(800, 400), name="private-original.png", colour="black"):
    image = Image.new("RGB", size, colour)
    out = BytesIO()
    image.save(out, "PNG")
    return SimpleUploadedFile(name, out.getvalue())


@pytest.fixture
def media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    return tmp_path


def add_url():
    return reverse("admin:catalog_banner_add")


def payload(**overrides):
    return {
        "placement": "top",
        "tone": "cobalt",
        "label": "دیدن ابزارهای هوش مصنوعی",
        "image_alt": "",
        "target": reverse("category", args=["ai"]),
        "starts_at_0": "2026-11-29",
        "starts_at_1": "18:00:00",
        "ends_at_0": "2026-11-29",
        "ends_at_1": "20:00:00",
        "phone_image": upload(),
        "desktop_image": upload((1600, 400)),
        "_save": "1",
        **overrides,
    }


def test_panel_stores_webp_and_uses_tehran_time(admin_client, media):
    response = admin_client.post(add_url(), payload())
    assert response.status_code == 302, response.context["adminform"].form.errors
    banner = Banner.objects.get()
    assert (banner.starts_at, banner.ends_at) == (START, END)
    assert banner.target == "/c/ai/"
    preview = admin_client.get(reverse("admin:catalog_banner_change", args=[banner.pk]))
    assert b"private-original" not in preview.content
    assert set(media.rglob("*.webp")) == {
        Path(banner.phone_image.path),
        Path(banner.desktop_image.path),
    }
    for field, size, limit in (
        (banner.phone_image, (800, 400), 120),
        (banner.desktop_image, (1600, 400), 200),
    ):
        assert field.url.encode() in preview.content
        assert "private-original" not in field.name
        assert field.size <= limit * 1024
        with Image.open(field.path) as saved:
            assert (saved.format, saved.size) == ("WEBP", size)


def test_panel_saves_a_telegram_campaign(admin_client, media):
    target = "https://t.me/premshop_announcements"
    action = "دیدن کانال"
    response = admin_client.post(add_url(), payload(target=target, action_label=action))
    assert response.status_code == 302, response.context["adminform"].form.errors
    banner = Banner.objects.get()
    assert (banner.target, banner.action_label) == (target, action)


@pytest.mark.parametrize(
    "target",
    [
        "//evil.com",
        r"/\evil.com",
        "https://evil.com",
        r"https\://evil.com",
        "javascript:alert(1)",
        "http://t.me/x",
        "//t.me/x",
        "https://t.me.evil.com/x",
        "https://t.me@evil.com/x",
        "https://evil.com/t.me/x",
        "https://user@t.me/x",
        "https://t.me:443/x",
        "https://t.me",
        r"https://t.me/\evil.com",
        "https://t.me/x\ny",
    ],
)
def test_unsafe_targets_are_refused(admin_client, media, target):
    response = admin_client.post(add_url(), payload(target=target))
    assert response.status_code == 200
    error = response.context["adminform"].form.errors["target"][0]
    assert "\u2066https://t.me/\u2069" in error
    assert not Banner.objects.exists()
    assert not list(media.rglob("*"))


@pytest.mark.parametrize(
    "target, telegram", [("https://t.me/premshop_announcements", True), ("/c/ai/", False)]
)
def test_home_colours_the_chosen_words(client, admin_client, media, monkeypatch, target, telegram):
    label = "برای اطلاع از آخرین تخفیف‌ها، کانال ما را دنبال کنید"
    response = admin_client.post(
        add_url(),
        payload(
            label=label,
            label_highlight="آخرین تخفیف‌ها",
            action_label="عضویت در کانال",
            target=target,
        ),
    )
    assert response.status_code == 302, response.context["adminform"].form.errors
    monkeypatch.setattr("apps.catalog.models.timezone.now", lambda: START)
    body = client.get(reverse("home")).content.decode()
    banner = body.split('id="home-banner"', 1)[1].split("</a>", 1)[0]
    assert (
        'برای اطلاع از <span class="v-home-banner__mark">آخرین تخفیف‌ها</span>'
        "، کانال ما را دنبال کنید"
    ) in banner
    assert ("#i-telegram" in banner) is telegram


def test_home_reads_the_schedule_on_every_request(client, admin_client, media, monkeypatch):
    assert admin_client.post(add_url(), payload(label="Summer")).status_code == 302
    assert (
        admin_client.post(
            add_url(), payload(label="Evening", starts_at_1="19:00:00", ends_at_1="19:30:00")
        ).status_code
        == 302
    )
    moment = START - timedelta(seconds=1)
    monkeypatch.setattr("apps.catalog.models.timezone.now", lambda: moment)

    def home():
        with CaptureQueriesContext(connection) as queries:
            response = client.get(reverse("home"))
        assert sum('FROM "catalog_banner"' in query["sql"] for query in queries) == 1
        return response.content.decode()

    assert 'id="home-banner"' not in home()
    moment = START
    body = home()
    assert body.count('id="home-banner"') == 1
    assert (
        body.index('class="v-hero"') < body.index('id="home-banner"') < body.index('id="products"')
    )
    assert 'href="/c/ai/"' in body.split('id="home-banner"', 1)[1].split("</a>", 1)[0]
    assert "Summer" in body and "Evening" not in body
    moment += timedelta(hours=1)
    assert home().count('id="home-banner"') == 1
    assert "Evening" in home() and "Summer" not in home()
    moment += timedelta(minutes=30)
    assert "Summer" in home() and "Evening" not in home()
    moment = END
    assert 'id="home-banner"' not in home()


@pytest.mark.parametrize(
    "overrides, field, message",
    [
        (lambda: {"phone_image": upload((500, 400))}, "phone_image", "۸۰۰ در ۴۰۰"),
        (lambda: {"desktop_image": upload((800, 400))}, "desktop_image", "۱۶۰۰ در ۴۰۰"),
        (lambda: {"phone_image": upload((400, 200))}, "phone_image", "دست‌کم ۸۰۰ در ۴۰۰"),
        (
            lambda: {"phone_image": SimpleUploadedFile("private-original.svg", b"<svg/>")},
            "phone_image",
            "PNG",
        ),
        (
            lambda: {
                "phone_image": SimpleUploadedFile(
                    "private-original.png", upload().read().ljust(3 * 1024**2 + 1, b" ")
                )
            },
            "phone_image",
            "۳ مگابایت",
        ),
        (lambda: {"ends_at_1": "18:00:00"}, "ends_at", "بعد از شروع"),
        (lambda: {"label": "", "image_alt": "دیدن کانال"}, "label", "پر کنید"),
        (lambda: {"label_highlight": "تخفیف ویژه"}, "label_highlight", "در متن بنر نیست"),
    ],
)
def test_invalid_forms_write_no_files(admin_client, media, overrides, field, message):
    response = admin_client.post(add_url(), payload(**overrides()))
    assert response.status_code == 200
    assert message in str(response.context["adminform"].form.errors[field])
    assert b"private-original" not in response.content
    assert not list(media.rglob("*"))


@pytest.mark.parametrize("fits_at_floor", [False, True])
def test_banner_quality_steps_down_to_the_floor(admin_client, media, monkeypatch, fits_at_floor):
    original_save = Image.Image.save
    qualities = []

    def encode(image, out, format=None, **kwargs):
        if format == "WEBP":
            qualities.append(kwargs["quality"])
            if not fits_at_floor or kwargs["quality"] > 55:
                out.write(b"x" * (201 * 1024))
                return
        original_save(image, out, format, **kwargs)

    monkeypatch.setattr(Image.Image, "save", encode)
    response = admin_client.post(add_url(), payload())
    assert qualities == [85, 75, 65, 55] * 2
    if fits_at_floor:
        assert response.status_code == 302
        assert len(list(media.rglob("*.webp"))) == 2
        return
    assert response.status_code == 200
    errors = response.context["adminform"].form.errors
    assert "۱۲۰ کیلوبایت" in str(errors["phone_image"])
    assert "۲۰۰ کیلوبایت" in str(errors["desktop_image"])
    assert not list(media.rglob("*"))


def test_upload_uses_the_shared_pixel_guard(admin_client, media, monkeypatch):
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100_000)
    response = admin_client.post(add_url(), payload())
    assert response.status_code == 200
    assert "phone_image" in response.context["adminform"].form.errors
    assert not list(media.rglob("*"))


def test_staff_without_banner_permission_cannot_write(client, django_user_model, media):
    user = django_user_model.objects.create_user(
        "staff@example.com", phone="09120000009", is_staff=True
    )
    user.user_permissions.add(Permission.objects.get(codename="view_banner"))
    client.force_login(user)
    assert client.get(reverse("admin:catalog_banner_changelist")).status_code == 200
    assert client.post(add_url(), payload()).status_code == 403
    assert not list(media.rglob("*"))


def test_who_may_only_look_opens_a_banner(client, admin_client, django_user_model, media):
    assert admin_client.post(add_url(), payload()).status_code == 302
    banner = Banner.objects.get()
    user = django_user_model.objects.create_user("looks@example.com", is_staff=True)
    user.user_permissions.add(Permission.objects.get(codename="view_banner"))
    client.force_login(user)

    page = client.get(reverse("admin:catalog_banner_change", args=[banner.pk]))

    assert page.status_code == 200 and banner.label in page.text
    assert 'type="file"' not in page.text


def test_panel_schedule_switches_at_the_end_without_a_restart(admin_client, media, monkeypatch):
    list_url = reverse("admin:catalog_banner_changelist")
    assert admin_client.post(add_url(), payload(label="Summer")).status_code == 302
    for label in ("Evening", "Latest"):
        assert (
            admin_client.post(
                add_url(), payload(label=label, starts_at_1="19:00:00", ends_at_1="19:30:00")
            ).status_code
            == 302
        )

    def statuses():
        changelist = admin_client.get(list_url).context["cl"]
        admin = changelist.model_admin
        return {row.label: admin.schedule_status(row) for row in changelist.result_list}

    scheduled, showing, hidden, ended = (
        "زمان‌بندی‌شده",
        "در حال نمایش",
        "بنر دیگری جایش را گرفته",
        "تمام شده",
    )
    moment = START
    monkeypatch.setattr("apps.catalog.models.timezone.now", lambda: moment)
    assert Banner.active().label == "Summer"
    assert statuses() == {"Summer": showing, "Evening": scheduled, "Latest": scheduled}
    moment += timedelta(hours=1)
    assert Banner.active().label == "Latest"
    assert statuses() == {"Summer": hidden, "Evening": hidden, "Latest": showing}
    moment += timedelta(minutes=30)
    assert Banner.active().label == "Summer"
    assert statuses() == {"Summer": showing, "Evening": ended, "Latest": ended}
    moment = END
    assert Banner.active() is None
    assert statuses() == {"Summer": ended, "Evening": ended, "Latest": ended}
    assert "no-store" in admin_client.get(list_url)["Cache-Control"]


def test_the_panel_lists_the_schedule_in_the_persian_calendar(admin_client, media):
    assert admin_client.post(add_url(), payload()).status_code == 302
    html = admin_client.get(reverse("admin:catalog_banner_changelist")).content.decode()
    assert "۸ آذر ۱۴۰۵، ۱۸:۰۰" in html
    assert "۸ آذر ۱۴۰۵، ۲۰:۰۰" in html
    assert "نوامبر" not in html


def test_the_add_form_has_no_empty_image_preview_row(admin_client, media):
    html = admin_client.get(add_url()).content.decode()
    assert "پیش‌نمایش تصاویر" not in html
    assert admin_client.post(add_url(), payload()).status_code == 302
    banner = Banner.objects.get()
    change = admin_client.get(reverse("admin:catalog_banner_change", args=[banner.pk]))
    assert "پیش‌نمایش تصاویر" in change.content.decode()


def test_the_image_fields_state_their_size_ratio_and_format(admin_client, media):
    html = admin_client.get(add_url()).content.decode()
    assert "PNG،\u200f JPEG یا WebP، دست‌کم ۸۰۰ در ۴۰۰ پیکسل، با نسبت ۲ به ۱." in html
    assert "PNG،\u200f JPEG یا WebP، دست‌کم ۱۶۰۰ در ۴۰۰ پیکسل، با نسبت ۴ به ۱." in html
    assert "پیام بنر را در کادر متن بنویسید، نه روی تصویر." in html


def test_the_charcoal_tone_is_spelled_like_the_categories(admin_client, media):
    html = admin_client.get(add_url()).content.decode()
    assert "زغالی" in html
    assert "ذغالی" not in html


def test_the_list_isolates_a_latin_name_inside_the_label(admin_client, media):
    label = "خرید ChatGPT Plus، از ما"
    assert admin_client.post(add_url(), payload(label=label)).status_code == 302
    html = admin_client.get(reverse("admin:catalog_banner_changelist")).content.decode()
    assert "<bdi>ChatGPT Plus</bdi>" in html


def test_the_list_names_the_charcoal_tone_like_the_form(admin_client, media):
    assert admin_client.post(add_url(), payload(tone="graphite")).status_code == 302
    html = admin_client.get(reverse("admin:catalog_banner_changelist")).content.decode()
    assert "زغالی" in html
    assert "ذغالی" not in html


def test_the_english_panel_states_the_image_size_in_latin_digits(admin_client, media):
    from django.conf import settings

    page = admin_client.get(add_url()).content.decode()
    assert "۸۰۰" in page, "positive control: Persian digits in the Persian panel"
    admin_client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
    page = admin_client.get(add_url()).content.decode()
    assert "at least 800 by 400 pixels, ratio 2 to 1" in page
