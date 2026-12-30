from decimal import Decimal
from threading import Thread

import pytest
from django.contrib import admin
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.urls import reverse

from apps.accounts.models import User
from apps.catalog.models import Category, Plan, Product
from apps.catalog.tests.test_admin import form_of, png
from apps.orders.models import DiscountCode

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("model", list(admin.site._registry), ids=lambda model: model._meta.label)
def test_every_admin_list_and_add_page_renders_for_a_superuser(client, model):
    """An app-level admin template is used by every model in that app that has none of its own."""
    client.force_login(User.objects.create_superuser("pages@example.test"))
    name = f"admin:{model._meta.app_label}_{model._meta.model_name}"
    assert client.get(reverse(f"{name}_changelist")).status_code == 200
    # Plans are added on their product, so their old address leads to the products' list.
    expected = (302,) if model is Plan else (200, 403)
    assert client.get(reverse(f"{name}_add")).status_code in expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "model, typed, theirs",
    [
        (
            Category,
            {"name": ["آموزش زبان"], "slug": ["language"]},
            lambda: Category.objects.create(name="زبان", slug="language"),
        ),
        (
            Product,
            {
                "name": ["سرویس"],
                "slug": ["service"],
                "delivery_type": [Product.DeliveryType.values[0]],
            },
            lambda: Product.objects.create(
                category=Category.objects.get(), name="همان سرویس", slug="service"
            ),
        ),
        (
            DiscountCode,
            {"code": ["NOWRUZ"], "value": ["15"]},
            lambda: DiscountCode.objects.create(code="NOWRUZ", kind="percent", value=Decimal(10)),
        ),
        (
            User,
            {"phone": ["09121110002"], "own_password": ["pw"]},
            lambda: User.objects.create_user(phone="09121110002"),
        ),
    ],
    ids=["category", "product", "discount-code", "phone"],
)
def test_what_someone_else_saved_at_the_same_moment_is_said_to_exist(
    client, monkeypatch, settings, tmp_path, model, typed, theirs
):
    """The other save lands after this form was checked and before it is stored."""
    client.force_login(User.objects.create_superuser("moment@example.test", "pw"))
    name = f"{model._meta.app_label}_{model._meta.model_name}"
    if model is User:
        row = User.objects.create_user(phone="09121110001")
        url = reverse(f"admin:{name}_change", args=[row.pk])
    else:
        url = reverse(f"admin:{name}_add")
    data = form_of(client, url, f"{model._meta.model_name}_form") | typed
    if model is Product:
        settings.MEDIA_ROOT = tmp_path
        data["category"] = [str(Category.objects.create(name="ابزار", slug="tools").pk)]
        data["image"] = SimpleUploadedFile("logo.png", png((600, 600)), "image/png")
    panel = admin.site._registry[model]
    save = panel.save_model
    others = [theirs]

    def someone_else():
        others.pop()()
        connection.close()

    def save_a_moment_later(*args, **kwargs):
        if others:
            other = Thread(target=someone_else)
            other.start()
            other.join()
        save(*args, **kwargs)

    monkeypatch.setattr(panel, "save_model", save_a_moment_later)
    count = model.objects.count()

    refused = client.post(url, data)

    assert refused.status_code == 200
    assert not others and model.objects.count() == count + 1
    errors = dict(refused.context["adminform"].form.errors)
    if model is Product:
        assert "فایل را دوباره انتخاب کنید" in str(errors.pop("image"))
    [field] = errors
    assert field in typed
    said = "برای حساب دیگری ثبت شده است" if model is User else "از قبل موجود است"
    assert said in str(errors[field])
    assert not list(refused.context["messages"])
