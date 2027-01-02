"""The panel's two catalogues: compiled as written, and complete for English.

The Persian catalogue's header promised a test that the .mo on disk matches
the .po, and there was none: a forgotten compile would have shipped stale
wording with nothing failing. The English one is what makes the language
switch turn the whole panel English, so a Persian label added without its
English would put Persian back on the English side, silently.
"""

from __future__ import annotations

import ast
import gettext
import importlib.util
import re
from pathlib import Path

import pytest
from django.conf import settings

from apps.accounts import services

ROOT = Path(settings.BASE_DIR)
PERSIAN = re.compile(r"[\u0600-\u06ff]")
PANEL_CODE = [
    "apps/notifications/apps.py",
    "apps/notifications/models.py",
    "apps/notifications/admin.py",
    "apps/notifications/status.py",
    "apps/core/apps.py",
    "apps/core/models.py",
    "apps/core/admin.py",
    "apps/core/admin_lists.py",
    "apps/core/email_log.py",
    "apps/core/templatetags/panel_lists.py",
    "apps/core/templatetags/panel_way.py",
    "apps/core/admin_return.py",
    "apps/core/admin_site.py",
    "apps/core/form_snapshot.py",
    "apps/core/panel_dates.py",
    "apps/core/sms_log.py",
    "apps/core/quota_notices.py",
    "apps/core/errors.py",
    "apps/core/formatting.py",
    "apps/catalog/models.py",
    "apps/catalog/admin.py",
    "apps/catalog/admin_form.py",
    "apps/catalog/admin_guide.py",
    "apps/catalog/admin_lists.py",
    "apps/catalog/admin_preview.py",
    "apps/catalog/delete_page.py",
    "apps/catalog/form_layout.py",
    "apps/catalog/supplier_feed.py",
    "apps/catalog/supplier_admin.py",
    "apps/catalog/supplier_offers_admin.py",
    "apps/catalog/plan_matching.py",
    "apps/catalog/supplier_watch.py",
    "apps/catalog/supplier_watch_admin.py",
    "apps/catalog/placements.py",
    "apps/catalog/dashboard.py",
    "apps/catalog/panel_guide.py",
    "apps/accounts/admin.py",
    "apps/accounts/models.py",
    "apps/accounts/validators.py",
    "apps/cms/apps.py",
    "apps/cms/models.py",
    "apps/cms/admin.py",
    # The apps' names in the path, and the sidebar's titles.
    "apps/catalog/apps.py",
    "apps/accounts/apps.py",
    "apps/orders/apps.py",
    "apps/orders/models.py",
    "apps/orders/admin.py",
    "apps/orders/discount_admin.py",
    "apps/orders/discount_words.py",
    "apps/orders/report.py",
    "apps/orders/work.py",
    "apps/orders/order_page.py",
    "apps/orders/panel_steps.py",
    "apps/orders/supply.py",
    "apps/orders/holiday.py",
    "apps/orders/review_admin.py",
    "apps/orders/review_moderation.py",
    "apps/orders/services.py",
    "apps/payments/apps.py",
    "apps/payments/models.py",
    "apps/payments/admin.py",
    "apps/payments/forms.py",
    "apps/payments/services.py",
    "config/settings/base.py",
]
PANEL_TEMPLATES = [
    "templates/admin",
    "templates/unfold",
    # Shared with the customer's order page, which pins itself to Persian; the
    # panel's order page renders it in whatever language the panel is in.
    "templates/orders/_product_conditions.html",
]


def compile_messages():
    spec = importlib.util.spec_from_file_location(
        "compile_messages", ROOT / "scripts" / "compile_messages.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def persian_msgids() -> set[str]:
    """Every Persian string the panel's own code and templates translate, a counted one with
    its plural after a NUL, as the catalogue keys it."""
    found = set()
    texts = {"_": 1, "gettext": 1, "gettext_lazy": 1, "ngettext": 2, "ngettext_lazy": 2}
    for rel in PANEL_CODE:
        for node in ast.walk(ast.parse((ROOT / rel).read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            said = [
                arg.value
                for arg in node.args[: texts.get(node.func.id, 0)]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
            if said and len(said) == texts[node.func.id]:
                found.add("\0".join(said))
    for folder in PANEL_TEMPLATES:
        root = ROOT / folder
        for path in [root] if root.is_file() else root.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for _quote, words in re.findall(r"{%\s*(?:translate|trans)\s+([\"'])(.+?)\1", text):
                found.add(words)
            for body in re.findall(
                r"{%\s*blocktranslate[^%]*%}(.*?){%\s*endblocktranslate", text, re.S
            ):
                counted = re.sub(r"{%\s*plural\s*%}", "\0", body)
                found.add(re.sub(r"{{\s*(\w+)\s*}}", r"%(\1)s", counted))
    return {msgid for msgid in found if PERSIAN.search(msgid)}


@pytest.mark.parametrize("language", ["fa", "en"])
def test_the_compiled_catalogue_is_the_written_one(language, tmp_path):
    script = compile_messages()
    po = ROOT / "locale" / language / "LC_MESSAGES" / "django.po"
    fresh = tmp_path / "django.mo"

    script.write_mo(script.parse_po(po), fresh)

    assert (
        fresh.read_bytes() == po.with_suffix(".mo").read_bytes()
    ), f"run scripts/compile_messages.py: {po.with_suffix('.mo')} is stale"


def test_the_compiler_reads_plurals_quotes_and_contexts(tmp_path):
    """The first compiler read plain pairs only and dropped the rest without a
    word, so a plural entry was missing from the .mo while the test above,
    compiling the same way, agreed with it."""
    po = tmp_path / "django.po"
    po.write_text(
        'msgid ""\nmsgstr "Content-Type: text/plain; charset=UTF-8\\n"\n\n'
        'msgid "%(n)s result"\nmsgid_plural "%(n)s results"\n'
        'msgstr[0] "%(n)s نتیجه"\nmsgstr[1] "%(n)s نتیجه"\n\n'
        'msgid ""\n"Say \\"hi\\"\\n"\n"  twice"\nmsgstr "دو بار بگو «سلام»"\n\n'
        'msgctxt "month"\nmsgid "May"\nmsgstr "مه"\n\n'
        '#, fuzzy\nmsgid "Draft"\nmsgstr "پیش‌نویس"\n',
        encoding="utf-8",
    )
    mo = tmp_path / "django.mo"
    script = compile_messages()

    script.write_mo(script.parse_po(po), mo)

    with mo.open("rb") as handle:
        catalogue = gettext.GNUTranslations(handle)
    assert catalogue.ngettext("%(n)s result", "%(n)s results", 3) == "%(n)s نتیجه"
    assert catalogue.gettext('Say "hi"\n  twice') == "دو بار بگو «سلام»"
    assert catalogue.pgettext("month", "May") == "مه"
    assert catalogue.gettext("Draft") == "Draft", "a fuzzy entry is not a translation"


@pytest.mark.parametrize(
    "po",
    [
        'msgid "a"\nmsgstr "b"\nmsgstr_typo "c"\n',
        'msgid "a"\nmsgid_plural "as"\nmsgstr[0] "b"\nmsgstr[1] ""\n',
    ],
)
def test_the_compiler_refuses_what_it_cannot_read(tmp_path, po):
    path = tmp_path / "django.po"
    path.write_text(po, encoding="utf-8")

    with pytest.raises(ValueError):
        compile_messages().parse_po(path)


def test_every_persian_string_in_the_panel_has_its_english():
    english = compile_messages().parse_po(ROOT / "locale" / "en" / "LC_MESSAGES" / "django.po")
    wanted = persian_msgids()

    assert len(wanted) > 80 and "نامک" in wanted, "positive control: the walk found the labels"
    assert {
        "شرایط لغو و بازگشت وجه",
        "تحویل تا %(hours)s ساعت پس از تأیید پرداخت",
    } <= wanted, "positive control: the walk reached the shared conditions partial"
    assert any("\0" in msgid for msgid in wanted), "positive control: the walk found a plural"
    missing = sorted(wanted - english.keys())
    assert not missing, f"add these to locale/en/LC_MESSAGES/django.po: {missing}"


@pytest.mark.parametrize("language", ["en", "fa"])
def test_a_filled_sentence_comes_out_whole(language):
    """A bare percent sign before a letter is a fill-in code: «30% away» printed the values."""
    catalog = compile_messages().parse_po(ROOT / "locale" / language / "LC_MESSAGES" / "django.po")
    fill = re.compile(r"%\((\w+)\)[sd]")
    broken = [
        said
        for key, value in catalog.items()
        for said in value.split("\x00")
        if fill.search(key) and "%" in fill.sub("", said).replace("%%", "")
    ]
    assert broken == []


def test_the_panels_refused_sign_in_has_its_english():
    english = compile_messages().parse_po(ROOT / "locale" / "en" / "LC_MESSAGES" / "django.po")
    for message in (
        services.TOO_MANY_ATTEMPTS,
        services.TOO_MANY_FROM_NETWORK,
        services.TOO_MANY_PANEL_CODES,
    ):
        assert message in english


def test_the_english_never_carries_a_persian_word_of_its_own():
    """Quoted Persian is allowed: the aliases hint shows what customers type,
    the delivery hints quote the sentence the shop prints, and the usage notes hint
    quotes the words that leave the note out."""
    english = compile_messages().parse_po(ROOT / "locale" / "en" / "LC_MESSAGES" / "django.po")
    quoted = ("چت جی‌پی‌تی", "را می‌پرسیم", "تا … ساعت", "موضوعیت ندارد")

    leaks = [
        f"{msgid} -> {msgstr}"
        for msgid, msgstr in english.items()
        if msgid and PERSIAN.search(msgstr) and not any(q in msgstr for q in quoted)
    ]
    assert not leaks, leaks
