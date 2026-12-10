"""Public documentation stays within its minimum-viable bounds and free of work markers."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest
from django.apps import apps as django_apps
from django.conf import settings

ROOT = Path(settings.BASE_DIR)
README = ROOT / "README.md"
DOCS = ROOT / "docs"
DECISIONS = DOCS / "decisions"
RUNBOOKS = DOCS / "runbooks"
SCREENSHOT = "docs/storefront.png"

README_MAX_WORDS = 800
PAGE_MAX_WORDS = 3_000
NON_DECISIONS_MAX_WORDS = 12_000
NEW_ADR_MAX_WORDS = 700
FROZEN_LAST_ADR = 33

ALLOWED_TOP_FILES = {
    "architecture.md",
    "design-language.md",
    "development.md",
    "order-lifecycle.md",
    "persian-voice.md",
    "storefront.png",
}
ALLOWED_TOP_DIRS = {"decisions", "runbooks"}
EXPECTED_RUNBOOKS = {"deploy.md", "restore.md", "rollback.md"}
ADR_FILENAME = re.compile(r"^(\d{4})-[a-z0-9-]+\.md$")

MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)

DATE_AND_AMENDMENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ISO or slash date", re.compile(r"\b20\d\d[-/]\d\d[-/]\d\d\b")),
    ("month-year work date", re.compile(rf"\b{MONTHS}\s+(?:\d{{1,2}},?\s+)?20\d\d\b")),
    ("day-month-year work date", re.compile(rf"\b\d{{1,2}}\s+{MONTHS}\s+20\d\d\b")),
    ("non-ADR amendment stack", re.compile(r"(?im)^\*{0,2}#*\s*amendment\b")),
)

STEP_CODE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "step code",
        re.compile(
            r"\b(?:S(?:[1-9]|1[0-2])(?:[a-d]|\.\d+[a-z]?)*"
            r"|U[0-9]"
            r"|(?:P|CL|PH|BN|CU|MT|GM|HO|R)\.\d+[a-z]?"
            r"|F[1-9][–-]F[1-9]"
            r"|PLR|CP2)\b"
        ),
    ),
    (
        "named step reference",
        re.compile(
            r"\b(?:[Ss]tep\s+(?:[۰-۹]+|F[1-9]|S\d+[A-Za-z0-9.]*"
            r"|GM|HO|PL|OW|HK|ML|SB|TB|TP|VG|IP|LA|CP|FC|PW|CAT|DOC|SEC|SHOW)"
            r"|(?:in|at|from|after|before|until|during)\s+"
            r"(?:F[1-9]|GM|HO|PL|OW|HK|ML|SB|TB|TP|VG|LA|CP|FC|PW|CAT|DOC|SEC|SHOW))(?!\.\d)\b"
        ),
    ),
)


def words(text: str) -> int:
    return len(text.split())


def strip_fences(text: str) -> str:
    return re.sub(r"```.*?```", " ", text, flags=re.S)


def strip_code(text: str) -> str:
    return re.sub(r"`[^`\n]*`", " ", strip_fences(text))


# Inline code is scanned too: a marker in backticks is still a marker.
def date_and_amendment_offences(text: str) -> list[str]:
    prose = strip_fences(text)
    return [
        f"{label}: {match.group(0)!r}"
        for label, pattern in DATE_AND_AMENDMENT_PATTERNS
        for match in pattern.finditer(prose)
    ]


def step_code_offences(text: str) -> list[str]:
    prose = strip_fences(text)
    return [
        f"{label}: {match.group(0)!r}"
        for label, pattern in STEP_CODE_PATTERNS
        for match in pattern.finditer(prose)
    ]


def check_adr_text(number: int, text: str) -> list[str]:
    if number <= FROZEN_LAST_ADR:
        return []
    problems = []
    count = words(text)
    if count > NEW_ADR_MAX_WORDS:
        problems.append(f"word count {count} > {NEW_ADR_MAX_WORDS}")
    problems.extend(step_code_offences(text))
    return problems


def non_decisions_pages() -> list[Path]:
    return sorted(
        path for path in DOCS.rglob("*.md") if DECISIONS not in path.parents and path != DECISIONS
    )


def test_docs_contains_only_the_documented_set() -> None:
    top_files = {p.name for p in DOCS.iterdir() if p.is_file()}
    top_dirs = {p.name for p in DOCS.iterdir() if p.is_dir()}
    assert top_files == ALLOWED_TOP_FILES
    assert top_dirs == ALLOWED_TOP_DIRS
    assert {p.name for p in RUNBOOKS.iterdir() if p.is_file()} == EXPECTED_RUNBOOKS

    index_text = (DECISIONS / "README.md").read_text(encoding="utf-8")
    for path in sorted(DECISIONS.iterdir()):
        if path.name == "README.md":
            continue
        assert path.is_file() and ADR_FILENAME.fullmatch(path.name), path.name
        assert f"]({path.name})" in index_text, f"{path.name} missing from decisions/README.md"


def test_readme_stays_within_word_limit_and_embeds_a_screenshot() -> None:
    text = README.read_text(encoding="utf-8")
    assert words(text) <= README_MAX_WORDS
    images = [
        target
        for target in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", strip_code(text))
        if not target.startswith(("http://", "https://"))
    ]
    assert SCREENSHOT in images, f"README.md must embed {SCREENSHOT}"
    assert (ROOT / SCREENSHOT).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), SCREENSHOT
    for target in images:
        resolved = (README.parent / target).resolve()
        assert resolved.is_relative_to(ROOT.resolve()) and resolved.is_file(), target


def test_every_public_page_and_total_stays_within_word_limits() -> None:
    pages = non_decisions_pages()
    over_page = {
        page.relative_to(ROOT).as_posix(): words(page.read_text(encoding="utf-8"))
        for page in [*pages, DECISIONS / "README.md"]
        if words(page.read_text(encoding="utf-8")) > PAGE_MAX_WORDS
    }
    assert not over_page, f"pages over {PAGE_MAX_WORDS} words: {over_page}"

    total = sum(words(page.read_text(encoding="utf-8")) for page in pages)
    assert total <= NON_DECISIONS_MAX_WORDS, f"docs/ outside decisions/ has {total} words"

    bad_adrs = {}
    for path in sorted(DECISIONS.glob("*.md")):
        match = ADR_FILENAME.fullmatch(path.name)
        if not match:
            continue
        problems = check_adr_text(int(match.group(1)), path.read_text(encoding="utf-8"))
        if problems:
            bad_adrs[path.name] = problems
    assert not bad_adrs, bad_adrs


def test_public_docs_outside_decisions_carry_no_work_dates_or_amendments() -> None:
    bad = {}
    for page in [README, *non_decisions_pages()]:
        found = date_and_amendment_offences(page.read_text(encoding="utf-8"))
        if found:
            bad[page.relative_to(ROOT).as_posix()] = found
    assert not bad, bad


def test_public_docs_and_new_adrs_carry_no_step_codes() -> None:
    scanned = [README, *non_decisions_pages(), DECISIONS / "README.md"]
    for path in sorted(DECISIONS.glob("*.md")):
        match = ADR_FILENAME.fullmatch(path.name)
        if match and int(match.group(1)) > FROZEN_LAST_ADR:
            scanned.append(path)
    bad = {}
    for page in scanned:
        found = step_code_offences(page.read_text(encoding="utf-8"))
        if found:
            bad[page.relative_to(ROOT).as_posix()] = found
    assert not bad, bad


@pytest.mark.parametrize(
    "sample",
    [
        "Decided by the owner (2026-11-11).",
        "Reviewed in November 2026 before release.",
        "Checked on 14 November 2026.",
        "**Amendment — 2026-12-01.** Changed the rule.",
        "Contact rules tightened in GM.2.",
        "Replaced the showcase in HO.2.",
        "Scheduled for S6b.2 deployment.",
        "Visual tokens settled in F1.",
        "Wording changed in step ۰.",
        "Reviewed during PLR and CP2.",
        "Replaced in `GM.2`.",
        "Reviewed on `2026-12-10`.",
    ],
)
def test_work_marker_scan_catches_dates_amendments_and_step_codes(sample: str) -> None:
    assert date_and_amendment_offences(sample) or step_code_offences(sample), sample


@pytest.mark.parametrize(
    "sample",
    [
        "Press F1 for help.",
        "For delivery on 22 November with an original 21 December end, a claim on 2 December used 10 days.",
        "Transition A10a returns the item to DELIVERED, and A12 records REFUNDED.",
        "Rate-limited per IP and per number.",
        "Go back to step 1 and repeat step 5.",
        "WCAG 2.2 AA contrast on Ubuntu 24.04 with Python 3.14 and H1 through H4 headings.",
        "Suppress Bandit with `# nosec B608` and an explanation.",
    ],
)
def test_work_marker_scan_allows_normal_technical_prose(sample: str) -> None:
    assert date_and_amendment_offences(sample) == []
    assert step_code_offences(sample) == []


APP_NAMES = "core|accounts|catalog|cms|cart|orders|payments|notifications"
DOTTED_APP_SYMBOL = re.compile(rf"`((?:apps\.)?(?:{APP_NAMES})(?:\.[A-Za-z_]\w*)+)\(?")
FILE_SUFFIXES = {"css", "py", "html", "js", "md", "po", "mo", "json", "txt"}


def _resolves_django_model(parts: list[str]) -> bool:
    if len(parts) < 2 or not parts[1][:1].isupper():
        return False
    try:
        model: object = django_apps.get_model(parts[0], parts[1])
    except LookupError:
        return False
    return all(hasattr(model, attr) for attr in parts[2:])


def unresolved_app_symbols(text: str) -> list[str]:
    without_fences = re.sub(r"```.*?```", " ", text, flags=re.S)
    missing = []
    for raw in sorted(set(DOTTED_APP_SYMBOL.findall(without_fences))):
        parts = raw.removeprefix("apps.").split(".")
        if parts[-1] in FILE_SUFFIXES or _resolves_django_model(parts):
            continue
        target: object = importlib.import_module(f"apps.{parts[0]}")
        for attr in parts[1:]:
            if hasattr(target, attr):
                target = getattr(target, attr)
                continue
            mod_name = getattr(target, "__name__", "")
            try:
                target = importlib.import_module(f"{mod_name}.{attr}") if mod_name else None
            except ModuleNotFoundError:
                target = None
            if target is None:
                missing.append(raw)
                break
    return missing


def test_every_dotted_app_symbol_in_public_docs_resolves() -> None:
    bad = {}
    for page in [README, *non_decisions_pages()]:
        missing = unresolved_app_symbols(page.read_text(encoding="utf-8"))
        if missing:
            bad[page.relative_to(ROOT).as_posix()] = missing
    assert not bad, bad
    assert unresolved_app_symbols("Calls `payments.checkout` directly.") == ["payments.checkout"]


def test_adr_dates_are_allowed_inside_decisions_while_bounds_and_step_codes_hold() -> None:
    valid_new_adr = (
        "# ADR-0034: Example decision\n\n"
        "**Status:** Accepted — 2026-12-10\n\n"
        "**Decision:** Keep one queue.\n\n"
        "**Amendment — 2026-12-11.** Added retry jitter.\n"
    )
    assert check_adr_text(34, valid_new_adr) == []
    assert check_adr_text(34, valid_new_adr + "\nFollow-up from GM.2.\n") == ["step code: 'GM.2'"]
    assert check_adr_text(34, "word " * 701) == ["word count 701 > 700"]
