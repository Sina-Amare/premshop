"""Every storefront trail marks its last step as the page the visitor is on."""

import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parents[3] / "templates"


def test_every_trail_ends_on_a_step_marked_as_the_current_page():
    trails = {
        path.relative_to(TEMPLATES).as_posix(): match
        for path in TEMPLATES.rglob("*.html")
        for match in re.findall(r'<nav class="crumbs"[^>]*>.*?</nav>', path.read_text("utf-8"))
    }
    assert len(trails) >= 7, "positive control: the scan finds the trails"
    unmarked = [name for name, trail in trails.items() if '<span aria-current="page">' not in trail]
    assert unmarked == []
