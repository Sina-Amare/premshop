"""Partition the complete pytest collection across independent CI runners."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path

import pytest

SHARD_COUNTS = {"backend": 2, "browser": 3}
SHARDS = tuple(
    f"{pool}-{number}" for pool, count in SHARD_COUNTS.items() for number in range(1, count + 1)
)


def shard_for(nodeid: str, *, browser: bool, groups: tuple[str, ...] = ()) -> str:
    """Keep explicit xdist groups together and spread the remaining tests by ID."""
    pool = "browser" if browser else "backend"
    key = "group:" + "\0".join(sorted(set(groups))) if groups else "test:" + nodeid
    number = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big")
    return f"{pool}-{number % SHARD_COUNTS[pool] + 1}"


def collection_digest(nodeids: Iterable[str]) -> str:
    """Fingerprint the exact selected node IDs, including parametrized cases."""
    payload = json.dumps(sorted(nodeids), ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("ascii")).hexdigest()


def partitions(items: list[pytest.Item]) -> dict[str, list[pytest.Item]]:
    result: dict[str, list[pytest.Item]] = {shard: [] for shard in SHARDS}
    group_pools: dict[tuple[str, ...], bool] = {}
    for item in items:
        browser = item.get_closest_marker("browser") is not None
        groups = tuple(
            sorted(
                {
                    str(mark.args[0] if mark.args else mark.kwargs.get("name", "default"))
                    for mark in item.iter_markers("xdist_group")
                }
            )
        )
        if groups and group_pools.setdefault(groups, browser) != browser:
            raise pytest.UsageError(f"xdist group {groups!r} spans backend and browser tests")
        result[shard_for(item.nodeid, browser=browser, groups=groups)].append(item)
    return result


def add_options(parser: pytest.Parser) -> None:
    group = parser.getgroup("ci-shards")
    group.addoption("--ci-plan", type=Path, help="Write the full collection's CI matrix to JSON")
    group.addoption("--ci-shard", choices=SHARDS, help="Run only the named CI shard")
    group.addoption("--ci-digest", help="Expected digest of the planned shard's test IDs")


def apply(config: pytest.Config, items: list[pytest.Item]) -> None:
    plan: Path | None = config.getoption("--ci-plan")
    shard: str | None = config.getoption("--ci-shard")
    expected: str | None = config.getoption("--ci-digest")
    if plan is None and shard is None and expected is None:
        return
    if config.option.markexpr or config.option.keyword:
        raise pytest.UsageError("CI sharding requires the complete collection, without -m or -k")
    if plan is not None and (
        shard is not None or expected is not None or not config.option.collectonly
    ):
        raise pytest.UsageError("--ci-plan requires --collect-only and cannot select a shard")
    assigned = partitions(items)
    if plan is not None:
        if any(not selected for selected in assigned.values()):
            raise pytest.UsageError("the full collection must populate every CI shard")
        matrix = {
            "include": [
                {
                    "shard": name,
                    "digest": collection_digest(item.nodeid for item in selected),
                    "tests": len(selected),
                }
                for name, selected in assigned.items()
            ]
        }
        plan.write_text(json.dumps(matrix, separators=(",", ":")), encoding="utf-8")
        return

    if shard is None or expected is None:
        raise pytest.UsageError("--ci-shard and --ci-digest must be supplied together")
    selected = assigned[shard]
    actual = collection_digest(item.nodeid for item in selected)
    if not selected or actual != expected:
        raise pytest.UsageError(f"CI shard {shard} does not match the planned collection")
    deselected = [item for name, group in assigned.items() if name != shard for item in group]
    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
