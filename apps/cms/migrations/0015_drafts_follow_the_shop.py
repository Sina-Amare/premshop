"""The privacy draft names what the shop keeps since the mobile number became the way in, and
the terms draft says when the warranty of an early renewal starts. A page changes only while
it is unpublished and still exactly the seeded draft."""

from importlib import import_module

from django.db import migrations

drafts = import_module("apps.cms.migrations.0004_legal_page_drafts")
BEFORE = import_module("apps.cms.migrations.0014_about_title_and_contact_wording").DRAFTS
CHANGES = {
    "privacy": (
        (
            "ایمیلتان، شماره‌ی موبایلتان (اگر وارد کرده باشید) و مشخصات سفارش را نگه می‌داریم.",
            "شماره‌ی موبایلتان، ایمیلتان (اگر وارد کرده باشید) و مشخصات سفارش را نگه می‌داریم."
            " اگر تلگرامتان را به پرم‌شاپ وصل کنید، شناسه‌ی آن را هم نگه می‌داریم.",
        ),
        ("فرستادن ایمیل‌های سایت", "فرستادن پیام‌های سایت"),
    ),
    "terms": (
        (
            "گارانتی هر محصول از تحویل موفق یا تکمیل فعال‌سازی شروع می‌شود.",
            "گارانتی هر محصول از تحویل موفق یا تکمیل فعال‌سازی شروع می‌شود."
            " اگر اشتراکتان را پیش از پایان آن تمدید کنید، گارانتی دوره‌ی تازه از روز شروع همان دوره"
            " حساب می‌شود.",
        ),
    ),
}


def _revised(slug):
    body = BEFORE[slug]["body"]
    for old, new in CHANGES[slug]:
        assert body.count(old) == 1, (slug, old)
        body = body.replace(old, new)
    return {**BEFORE[slug], "body": body}


PREVIOUS = {slug: BEFORE[slug] for slug in CHANGES}
REVISED = {slug: _revised(slug) for slug in CHANGES}
DRAFTS = {**BEFORE, **REVISED}


def revise(apps, schema_editor):
    drafts._replace(apps, schema_editor, PREVIOUS, REVISED)


def restore(apps, schema_editor):
    drafts._replace(apps, schema_editor, REVISED, PREVIOUS)


class Migration(migrations.Migration):
    dependencies = [("cms", "0014_about_title_and_contact_wording")]
    operations = [migrations.RunPython(revise, restore)]
