"""The seeded About title takes the house ezafe, and the contact draft stops calling a
service's code «کد ورود», which is the shop's own sign-in code. A row changes only while it
still holds the exact seeded value, so an edit by the owner is never overwritten."""

from importlib import import_module

from django.db import migrations
from django.utils import timezone

drafts = import_module("apps.cms.migrations.0004_legal_page_drafts")
PREVIOUS = import_module("apps.cms.migrations.0009_claim_refund_policy").DRAFTS
ABOUT_TITLE = ("درباره ما", "درباره\u200cی ما")
CONTACT_LINE = (
    "رمز اکانت یا کد ورود را در پیام اول نفرستید.",
    "رمز اکانتتان یا کدی را که سرویس برایتان می\u200cفرستد، در پیام اول نفرستید.",
)
CONTACT = {
    **PREVIOUS["contact"],
    "body": PREVIOUS["contact"]["body"].replace(*CONTACT_LINE),
}
DRAFTS = {**PREVIOUS, "about": {**PREVIOUS["about"], "title": ABOUT_TITLE[1]}, "contact": CONTACT}


def _retitle(apps, schema_editor, old, new):
    pages = apps.get_model("cms", "Page").objects.using(schema_editor.connection.alias)
    pages.filter(slug="about", title=old).update(title=new, updated_at=timezone.now())


def revise(apps, schema_editor):
    _retitle(apps, schema_editor, *ABOUT_TITLE)
    drafts._replace(apps, schema_editor, {"contact": PREVIOUS["contact"]}, {"contact": CONTACT})


def restore(apps, schema_editor):
    _retitle(apps, schema_editor, *reversed(ABOUT_TITLE))
    drafts._replace(apps, schema_editor, {"contact": CONTACT}, {"contact": PREVIOUS["contact"]})


class Migration(migrations.Migration):
    dependencies = [("cms", "0013_panel_names")]
    operations = [migrations.RunPython(revise, restore)]
