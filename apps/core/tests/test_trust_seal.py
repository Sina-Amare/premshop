"""Enamad's trust seal: in the footer of every shop page once its id and code are set, and
nowhere before that."""

from __future__ import annotations

import re

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse

from apps.cms.models import Page
from apps.core.tests.test_content_security_policy import POLICY

SEAL = {"ENAMAD_ID": "123456", "ENAMAD_CODE": "AbC123"}
QUERY = "id=123456&amp;Code=AbC123"
HOST = "https://trustseal.enamad.ir"


@pytest.fixture
def seal(settings):
    settings.ENAMAD_ID, settings.ENAMAD_CODE = SEAL.values()


@pytest.mark.django_db
def test_without_the_settings_no_page_names_enamad(client):
    response = client.get(reverse("home"))
    assert "enamad" not in response.content.decode()
    assert response["Content-Security-Policy"] == POLICY


@pytest.mark.django_db
def test_every_shop_page_shows_the_seal_and_may_load_its_picture(client, seal, monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("forced")

    monkeypatch.setattr("apps.catalog.views.render", fails)
    client.raise_request_exception = False
    # The FAQ stands for the 500, which is rendered without a request.
    for path, status in ((reverse("login-code"), 200), ("/no-page/", 404), (reverse("faq"), 500)):
        response = client.get(path)
        assert response.status_code == status, path
        body = response.content.decode()
        found = re.search(r'(<a class="v-footer__seal"[^>]*>)(<img[^>]*>)([^<]*)</a>', body)
        link, picture, name = found.groups()
        assert f'href="{HOST}/?{QUERY}"' in link and 'rel="noopener"' in link
        assert f'src="{HOST}/logo.aspx?{QUERY}"' in picture
        assert 'alt="اینماد"' in picture and name == "نماد اعتماد الکترونیکی"
        # Enamad has to see which site asks, and prod.py's own policy sends it nothing.
        assert (
            link.count('referrerpolicy="origin"') == picture.count('referrerpolicy="origin"') == 1
        )
        assert response["Content-Security-Policy"] == POLICY.replace("data:", f"data: {HOST}")


def test_the_panels_policy_stays_as_it_is(admin_client, seal):
    assert "Content-Security-Policy" not in admin_client.get(reverse("admin:index"))
    # The one panel page with a policy: the preview of a draft.
    text, _ = Page.objects.get_or_create(slug="terms", defaults={"title": "Terms"})
    preview = admin_client.get(reverse("admin:cms_page_saved", args=[text.pk]))
    assert preview.status_code == 200
    assert preview["Content-Security-Policy"].startswith(f"{POLICY}; sandbox ")


@pytest.mark.parametrize(
    "wrong",
    [
        {"ENAMAD_CODE": ""},
        {"ENAMAD_ID": ""},
        {"ENAMAD_ID": "12a"},
        {"ENAMAD_ID": "۱۲۳"},
        {"ENAMAD_CODE": 'AbC"><script>'},
        {"ENAMAD_CODE": "AbC&id=9"},
    ],
)
def test_half_a_pair_or_a_mistyped_one_is_refused(reload_base, wrong):
    with pytest.raises(ImproperlyConfigured, match="ENAMAD_ID"):
        reload_base(**{**SEAL, **wrong})


def test_the_pair_is_read_and_may_stay_blank(reload_base):
    assert reload_base(**SEAL).ENAMAD_CODE == "AbC123"
    assert reload_base(ENAMAD_ID="", ENAMAD_CODE="").ENAMAD_ID == ""
