"""Every relative link, image and heading anchor in a public page resolves."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.conf import settings

ROOT = Path(settings.BASE_DIR)


def public_pages() -> list[Path]:
    return [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]


def anchor(heading: str) -> str:
    # GitHub's rule: lower case, punctuation dropped, spaces to hyphens.
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def headings_of(page: Path) -> set[str]:
    without_fences = re.sub(r"```.*?```", "", page.read_text(encoding="utf-8"), flags=re.S)
    return {anchor(h) for h in re.findall(r"^#{1,6} +(.+?) *#*$", without_fences, flags=re.M)}


def broken_links(page: Path, root: Path = ROOT) -> list[str]:
    without_fences = re.sub(r"```.*?```", "", page.read_text(encoding="utf-8"), flags=re.S)
    without_code = re.sub(r"`[^`\n]*`", "", without_fences)
    root_resolved = root.resolve()
    broken = []
    for target in re.findall(r"!?\[[^\]]*\]\(([^)]+)\)", without_code):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        path_part, _, fragment = target.partition("#")
        dest = (page.parent / path_part).resolve() if path_part else page.resolve()
        if not dest.is_relative_to(root_resolved) or not dest.is_file():
            broken.append(target)
        elif fragment and dest.suffix == ".md" and fragment not in headings_of(dest):
            broken.append(target)
    return broken


@pytest.mark.parametrize("page", public_pages(), ids=lambda page: page.relative_to(ROOT).as_posix())
def test_every_in_page_link_has_its_heading(page: Path) -> None:
    assert [t for t in broken_links(page) if t.startswith("#")] == []


@pytest.mark.parametrize("page", public_pages(), ids=lambda page: page.relative_to(ROOT).as_posix())
def test_every_relative_link_and_heading_anchor_resolves(page: Path) -> None:
    assert broken_links(page) == []


def test_link_check_catches_missing_files_and_anchors_and_ignores_code_spans(
    tmp_path: Path,
) -> None:
    other = tmp_path / "other.md"
    other.write_text("# Target page\n\n## Known section\n", encoding="utf-8")
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"png")
    page = tmp_path / "page.md"
    page.write_text(
        "# Main\n\n"
        "Valid: [in](#main), [section](other.md#known-section), ![shot](shot.png), `[code](/x)`.\n"
        "Broken: [missing](gone.md), [bad anchor](other.md#missing), ![no img](missing.png).\n",
        encoding="utf-8",
    )
    assert broken_links(page, root=tmp_path) == [
        "gone.md",
        "other.md#missing",
        "missing.png",
    ]
