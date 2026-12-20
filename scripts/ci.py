"""Wait for GitHub's CI runs on a commit and print one line each. `python scripts/ci.py [sha]`.

Wait for the required CI and CodeQL workflows for the same event, then report each run's
verdict. A feature branch first needs an open pull request; pushes to main also run both.
The same runs must be complete twice in a row because GitHub may list one before the other.
Exit status: 0 every run succeeded, 1 a run did not, 2 the runs are unsettled at the deadline.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time

POLL = 30
DEADLINE = 45 * 60
FIELDS = "databaseId,event,workflowName,status,conclusion"
REQUIRED_WORKFLOWS = frozenset({"CI", "CodeQL"})


def runs(sha: str) -> list[dict]:
    command = ["gh", "run", "list", "--commit", sha, "--json", FIELDS]
    result = subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603
    return json.loads(result.stdout) if result.returncode == 0 and result.stdout.strip() else []


def settled(previous: list[dict], current: list[dict]) -> bool:
    """The same runs, all complete, two polls in a row."""
    workflows: dict[str, set[str]] = {}
    for run in current:
        workflows.setdefault(run["event"], set()).add(run["workflowName"])
    ids = {run["databaseId"] for run in current}
    return (
        any(REQUIRED_WORKFLOWS <= names for names in workflows.values())
        and ids == {run["databaseId"] for run in previous}
        and all(run["status"] == "completed" for run in previous)
        and all(run["status"] == "completed" for run in current)
    )


def main() -> int:
    revision = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    sha = subprocess.run(  # noqa: S603
        ["git", "rev-parse", "--verify", f"{revision}^{{commit}}"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    previous: list[dict] = []
    end = time.monotonic() + DEADLINE
    while time.monotonic() < end:
        current = runs(sha)
        if settled(previous, current):
            for run in current:
                print(f"CI for {sha[:7]}: {run['workflowName']} {run['event']} {run['conclusion']}")
            return 0 if all(run["conclusion"] == "success" for run in current) else 1
        previous = current
        time.sleep(POLL)
    print(f"CI for {sha[:7]}: still running after {DEADLINE // 60} minutes")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
