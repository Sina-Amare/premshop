from importlib import import_module

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection

from apps.cms.models import Page
from apps.core.content import PLACEHOLDER

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("seeded_pages")]


def test_initial_content_is_private_and_the_refund_draft_cannot_be_published():
    pages = list(Page.objects.all())
    assert {p.slug for p in pages} == set(Page.Slug.values)
    assert not any(p.is_published for p in pages)
    refund = Page.objects.get(slug="refunds")
    assert "## چه وقت مبلغ را برمی‌گردانیم" in refund.body
    assert "پیشنهاد" not in refund.body, "both rejected openings are gone"
    assert "[تصمیم مالک:" in refund.body


def test_revising_the_refund_draft_reverses_and_preserves_edits():
    migration = import_module("apps.cms.migrations.0003_revised_refund_draft")
    page = Page.objects.get(slug="refunds")
    page.body = migration.REVISED
    page.save()
    with connection.schema_editor(atomic=False) as editor:
        migration.restore(apps, editor)
    page.refresh_from_db()
    assert page.body == migration.REJECTED

    page.body = "متنی که صاحب فروشگاه ویرایش کرده است."
    page.save()
    with connection.schema_editor(atomic=False) as editor:
        migration.revise(apps, editor)
    page.refresh_from_db()
    assert page.body == "متنی که صاحب فروشگاه ویرایش کرده است."


def review_migration():
    return import_module("apps.cms.migrations.0008_refund_amounts")


def claim_refund_migration():
    return import_module("apps.cms.migrations.0009_claim_refund_policy")


def wording_migration():
    return import_module("apps.cms.migrations.0014_about_title_and_contact_wording")


def facts_migration():
    return import_module("apps.cms.migrations.0015_drafts_follow_the_shop")


def run_migration(function):
    with connection.schema_editor(atomic=False) as editor:
        function(apps, editor)


def content():
    return {
        page.slug: {
            "title": page.title,
            "body": page.body,
            "description": page.description,
        }
        for page in Page.objects.all()
    }


def test_all_five_review_drafts_have_descriptions_and_match_the_migration():
    migration = facts_migration()
    assert content() == migration.DRAFTS
    assert len(migration.DRAFTS) == 5
    for page in Page.objects.all():
        assert not page.is_published
        assert page.body.strip()
        assert 0 < len(page.description) <= 300
        page.is_published = True
        with pytest.raises(ValidationError, match="پیش از انتشار"):
            page.full_clean()


def test_review_drafts_can_be_reversed_and_reapplied_without_duplicate_or_repeated_writes():
    migration = review_migration()
    run_migration(facts_migration().restore)
    run_migration(wording_migration().restore)
    run_migration(claim_refund_migration().restore)
    run_migration(migration.restore)
    assert content() == migration.PREVIOUS
    run_migration(migration.revise)
    assert content() == migration.DRAFTS
    timestamps = list(Page.objects.values_list("pk", "updated_at"))
    run_migration(migration.revise)
    assert content() == migration.DRAFTS
    assert list(Page.objects.values_list("pk", "updated_at")) == timestamps


@pytest.mark.parametrize("direction", ["revise", "restore"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", "عنوانی که صاحب فروشگاه انتخاب کرده است"),
        ("body", "متنی که صاحب فروشگاه ویرایش کرده است."),
        ("description", "توضیحی که صاحب فروشگاه نوشته است."),
    ],
)
def test_review_migration_preserves_every_edited_field_and_the_rest_of_its_page(
    direction, field, value
):
    migration = review_migration()
    run_migration(claim_refund_migration().restore)
    if direction == "revise":
        run_migration(migration.restore)
    for page in Page.objects.all():
        setattr(page, field, value)
        page.save()
    before = content()
    timestamps = list(Page.objects.values_list("pk", "updated_at"))
    run_migration(getattr(migration, direction))
    assert content() == before
    assert list(Page.objects.values_list("pk", "updated_at")) == timestamps


def test_the_about_title_has_the_ezafe_and_the_contact_draft_names_the_services_code_plainly():
    assert Page.objects.get(slug="about").title == "درباره\u200cی ما"
    body = Page.objects.get(slug="contact").body
    assert "کدی را که سرویس برایتان می\u200cفرستد" in body
    assert "کد ورود" not in body


def test_the_drafts_say_what_the_shop_keeps_and_when_a_renewals_warranty_starts():
    privacy = Page.objects.get(slug="privacy").body
    assert "شماره‌ی موبایلتان، ایمیلتان (اگر وارد کرده باشید)" in privacy
    assert "تلگرامتان" in privacy and "ایمیل‌های سایت" not in privacy
    assert "گارانتی دوره‌ی تازه از روز شروع همان دوره" in Page.objects.get(slug="terms").body


def test_the_facts_migration_reverses_and_leaves_an_edited_or_published_page_alone():
    migration = facts_migration()
    run_migration(migration.restore)
    assert content() == migration.BEFORE
    Page.objects.filter(slug="privacy").update(is_published=True)
    Page.objects.filter(slug="terms").update(description="توضیح خود فروشگاه")
    before = content()
    run_migration(migration.revise)
    assert content() == before


def test_the_wording_migration_reverses_and_leaves_an_edited_row_alone():
    migration = wording_migration()
    run_migration(migration.restore)
    assert Page.objects.get(slug="about").title == "درباره ما"
    assert "کد ورود" in Page.objects.get(slug="contact").body
    run_migration(migration.revise)
    assert content()["about"]["title"] == "درباره\u200cی ما"
    assert content()["contact"] == migration.CONTACT
    Page.objects.filter(slug="about").update(title="درباره‌ی پرم‌شاپ")
    Page.objects.filter(slug="contact").update(body="متن اختصاصی فروشگاه.", is_published=True)
    run_migration(migration.restore)
    assert Page.objects.get(slug="about").title == "درباره‌ی پرم‌شاپ"
    assert Page.objects.get(slug="contact").body == "متن اختصاصی فروشگاه."
    run_migration(migration.revise)
    assert Page.objects.get(slug="contact").body == "متن اختصاصی فروشگاه."


def test_rollback_preserves_a_published_page_even_if_its_content_matches_the_seed():
    migration = review_migration()
    run_migration(claim_refund_migration().restore)
    Page.objects.filter(slug="refunds").update(is_published=True)
    run_migration(migration.restore)
    page = Page.objects.get(slug="refunds")
    assert page.is_published
    assert page.body == migration.DRAFTS["refunds"]["body"]


def test_review_migration_does_not_recreate_a_deleted_page():
    migration = review_migration()
    Page.objects.filter(slug="refunds").delete()
    run_migration(migration.revise)
    assert not Page.objects.filter(slug="refunds").exists()


def test_the_refund_draft_pays_for_unused_days_only_after_delivery():
    refunds = review_migration().DRAFTS["refunds"]["body"]
    assert "در همه‌ی این موارد" not in refunds
    assert (
        "اگر محصول را تحویل نگرفته باشید، تمام مبلغی را که برای همان محصول پرداخت کرده‌اید"
        " برمی‌گردانیم. اگر محصول تحویل شده باشد و در مدت گارانتی نتوانیم آن را تعویض کنیم،"
        " مبلغ روزهای استفاده‌نشده را برمی‌گردانیم."
    ) in refunds


def test_each_fact_lives_on_one_page():
    drafts = review_migration().DRAFTS
    terms, refunds = drafts["terms"]["body"], drafts["refunds"]["body"]
    for fact in (
        "۴۸ ساعت",
        "بعد از تأیید پرداخت و رسیدن اطلاعات لازم",
        "گارانتی هر محصول از تحویل موفق",
    ):
        assert fact in terms and fact not in refunds
    for fact in ("۲۱ روز تقویمی", "یک روز کاری", "تا پیش از پرداخت می‌توانید سفارش را"):
        assert fact in refunds and fact not in terms
    assert "(/refunds/)" in terms and "(/terms/)" in refunds
    for slug in ("privacy", "about", "contact"):
        assert "۴۸ ساعت" not in drafts[slug]["body"] and "۲۱ روز" not in drafts[slug]["body"]


@pytest.mark.parametrize(("slug", "paragraphs"), [("privacy", 3), ("about", 1), ("contact", 1)])
def test_short_information_pages_keep_one_marker_without_sections(slug, paragraphs):
    page = Page.objects.get(slug=slug)
    assert len(PLACEHOLDER.findall(page.body)) == 1
    assert "##" not in page.body
    text = PLACEHOLDER.sub("", page.body).strip()
    assert len(text.split("\n\n")) == paragraphs
    if slug in {"about", "contact"}:
        assert text.count(".") == 2
    assert page.description.count(".") == 1


def test_privacy_draft_explains_necessary_data_without_technical_details():
    body = Page.objects.get(slug="privacy").body
    for name in ("SMTP2GO", "Sentry", "GlitchTip", "Google Fonts"):
        assert name not in body
    assert "رمزگذاری‌شده" in body
    assert "نمی‌فروشیم" in body
    assert "اگر وارد کرده باشید" in body
    assert "کوکی" in body
    assert "IP" in body


def test_contact_marker_keeps_all_unconfirmed_seller_facts():
    marker = PLACEHOLDER.search(Page.objects.get(slug="contact").body).group()
    for field in ("نام فروشنده", "نشانی", "کد پستی", "تلفن ثابت", "راه ثبت شکایت"):
        assert field in marker


def test_reapplying_initial_content_preserves_edits():
    page = Page.objects.get(slug="refunds")
    page.body = "متنی که صاحب فروشگاه ویرایش کرده است."
    page.save()
    seed = import_module("apps.cms.migrations.0002_initial_drafts").create_drafts
    with connection.schema_editor(atomic=False) as editor:
        seed(apps, editor)
    page.refresh_from_db()
    assert page.body == "متنی که صاحب فروشگاه ویرایش کرده است."


def test_claim_refund_copy_reverses_on_a_published_page_and_preserves_edits():
    migration = claim_refund_migration()
    page = Page.objects.get(slug="refunds")
    changed = {
        "body": page.body + "\n\nمتن تکمیلی فروشگاه.",
        "description": "توضیح انتخابی فروشگاه.",
        "is_published": True,
    }
    Page.objects.filter(pk=page.pk).update(**changed)
    run_migration(migration.restore)
    page.refresh_from_db()
    assert page.body == migration.PREVIOUS["refunds"]["body"] + "\n\nمتن تکمیلی فروشگاه."
    assert page.is_published and page.description == changed["description"]
    run_migration(migration.revise)
    page.refresh_from_db()
    assert page.body == changed["body"]
    assert "تا پایان اشتراک اولیه" in page.body and "از تحویل اول درست کار نکرده باشد" in page.body
    custom = page.body.replace(migration.NEW[1], "قانون اختصاصی فروشگاه.")
    Page.objects.filter(pk=page.pk).update(body=custom)
    run_migration(migration.restore)
    assert Page.objects.get(pk=page.pk).body == custom


def test_the_full_refund_for_a_product_that_never_worked_names_its_reporting_window():
    body = Page.objects.get(slug="refunds").body
    assert "مهلت گزارش این مشکل ۴۸ ساعت پس از هر تحویل یا تعویض است." in body
    assert "اگر محصول در تحویل اول تاریخ پایان نداشته باشد" in body
