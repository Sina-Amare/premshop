"""The sharded CI gate covers the complete collection and fails on a missing test."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import ci_shards


def item(nodeid, *, browser=False, group=None):
    return SimpleNamespace(
        nodeid=nodeid,
        get_closest_marker=lambda name: True if name == "browser" and browser else None,
        iter_markers=lambda name: [SimpleNamespace(args=(group,), kwargs={})] if group else [],
    )


def config(*, plan=None, shard=None, digest=None, collectonly=False, marker="", keyword=""):
    omitted = []
    options = {"--ci-plan": plan, "--ci-shard": shard, "--ci-digest": digest}
    return SimpleNamespace(
        getoption=options.__getitem__,
        option=SimpleNamespace(collectonly=collectonly, markexpr=marker, keyword=keyword),
        hook=SimpleNamespace(pytest_deselected=lambda items: omitted.extend(items)),
        omitted=omitted,
    )


def test_plan_and_each_worker_cover_the_same_collection_once(tmp_path):
    import json

    original = [item(f"tests/test_backend.py::test_case[{n}]") for n in range(100)]
    original += [item(f"tests/test_browser.py::test_case[{n}]", browser=True) for n in range(100)]
    plan = tmp_path / "matrix.json"
    ci_shards.apply(config(plan=plan, collectonly=True), original)
    shards = json.loads(plan.read_text(encoding="utf-8"))["include"]
    assert {entry["shard"] for entry in shards} == set(ci_shards.SHARDS)
    assert sum(entry["tests"] for entry in shards) == len(original)

    covered = set()
    for entry in shards:
        selected = original.copy()
        worker = config(shard=entry["shard"], digest=entry["digest"])
        ci_shards.apply(worker, selected)
        ids = {test.nodeid for test in selected}
        assert len(ids) == entry["tests"]
        assert not ids & covered
        assert len(worker.omitted) + len(selected) == len(original)
        assert all(
            bool(test.get_closest_marker("browser")) == entry["shard"].startswith("browser-")
            for test in selected
        )
        covered.update(ids)
    assert covered == {test.nodeid for test in original}


def test_xdist_group_stays_together_across_files():
    first = item("tests/test_a.py::test_one", group="same-worker")
    second = item("tests/test_b.py::test_two", group="same-worker")
    assignments = ci_shards.partitions([first, second])
    assert [group for group in assignments.values() if group] == [[first, second]]
    with pytest.raises(pytest.UsageError, match="spans backend and browser"):
        ci_shards.partitions(
            [first, item("tests/test_b.py::test_ui", browser=True, group="same-worker")]
        )


def test_missing_or_changed_collection_fails_closed():
    original = [item("tests/test_a.py::test_one")]
    shard = ci_shards.shard_for(original[0].nodeid, browser=False)
    expected = ci_shards.collection_digest(test.nodeid for test in original)
    with pytest.raises(pytest.UsageError, match="does not match"):
        ci_shards.apply(config(shard=shard, digest=expected), [])
    with pytest.raises(pytest.UsageError, match="must be supplied together"):
        ci_shards.apply(config(shard=shard), original.copy())
    with pytest.raises(pytest.UsageError, match="complete collection"):
        ci_shards.apply(config(shard=shard, digest=expected, keyword="one"), original.copy())


def test_unsharded_local_collection_stays_complete():
    original = [item("tests/test_a.py::test_one"), item("tests/test_b.py::test_ui", browser=True)]
    collected = original.copy()
    ci_shards.apply(config(), collected)
    assert collected == original


def test_workflow_requires_all_test_shards_and_runs_once_for_a_pull_request():
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))  # PyYAML's YAML 1.1 spelling of `on`.
    assert triggers["push"]["branches"] == ["main"]
    assert "pull_request" in triggers
    jobs = workflow["jobs"]
    gate = jobs["test"]
    assert gate["name"] == "Tests (real PostgreSQL, real Chromium)"
    assert set(gate["needs"]) == {"changes", "test_shards"}
    assert "always()" in gate["if"]
    assert jobs["test_shards"]["strategy"]["fail-fast"] is False
    assert "needs.changes.outputs.matrix" in jobs["test_shards"]["strategy"]["matrix"]
    assert any("--ci-plan" in step.get("run", "") for step in jobs["changes"]["steps"])
    assert any(
        "--ci-shard" in step.get("run", "")
        and "--ci-digest" in step.get("run", "")
        and step["env"]["REQUIRE_BROWSER"] == "1"
        for step in jobs["test_shards"]["steps"]
    )
