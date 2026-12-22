"""`scripts/check.py --docs` stays quick only for text, and `scripts/ci.py` waits for every run."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.conf import settings


def _module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(settings.BASE_DIR) / "scripts" / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check = _module("check")
ci = _module("ci")
dependency_audit = _module("dependency_audit")


@pytest.mark.parametrize("pillow_version", ["13.0.0", "13.1.0"])
@pytest.mark.parametrize("returncode", [0, 1])
def test_dependency_audit_exception_is_version_specific(monkeypatch, pillow_version, returncode):
    commands = []
    monkeypatch.setattr(dependency_audit, "version", lambda _: pillow_version)
    monkeypatch.setattr(
        dependency_audit.subprocess,
        "run",
        lambda command, **kwargs: commands.append(command)
        or SimpleNamespace(returncode=returncode),
    )
    assert dependency_audit.main() == returncode
    expected = [sys.executable, "-m", "pip_audit", "--skip-editable"]
    if pillow_version == "13.0.0":
        expected.extend(["--ignore-vuln", "CVE-2026-137940"])
    assert commands == [expected]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["docs/development.md", "README.md"], True),
        ([], True),
        (["docs/order-lifecycle.md", "apps/catalog/models.py"], False),
        (["templates/home.html"], False),
        (None, False),
    ],
)
def test_the_quick_check_is_only_for_text(paths, expected):
    assert check.text_only(paths) is expected


def test_the_quick_check_quotes_pytests_last_line():
    output = b"....\n\n1 passed in 0.31s\n\n"

    assert check.summary(output) == "1 passed in 0.31s"


@pytest.mark.parametrize(("returncode", "expected"), [(0, 0), (1, 1)])
def test_docs_flag_runs_all_doc_guards_and_propagates_exit_code(
    monkeypatch, capsys, returncode, expected
):
    commands = []
    monkeypatch.setattr(check.sys, "argv", ["check.py", "--docs"])
    monkeypatch.setattr(check, "changed_files", lambda: ["README.md", "docs/persian-voice.md"])
    monkeypatch.setattr(
        check.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("full gate should not start for docs-only changes")
        ),
    )
    monkeypatch.setattr(
        check.subprocess,
        "run",
        lambda command, **kwargs: commands.append(command)
        or SimpleNamespace(
            returncode=returncode,
            stdout=b"5 passed in 0.12s\n" if returncode == 0 else b"1 failed in 0.12s\n",
        ),
    )

    assert check.main() == expected
    assert len(commands) == 1
    assert set(commands[0][-5:]) == {
        "apps/core/tests/test_written_voice.py",
        "apps/core/tests/test_public_docs.py",
        "apps/core/tests/test_doc_links.py",
        "apps/core/tests/test_owner_lines.py",
        "apps/core/tests/test_runbooks.py",
    }
    out = capsys.readouterr().out
    if expected == 1:
        assert "FAILED:" in out
    else:
        assert "all checks passed (text only)" in out


def _run(
    run_id: int,
    status: str = "completed",
    conclusion: str = "success",
    *,
    workflow: str = "CI",
    event: str = "pull_request",
) -> dict:
    return {
        "databaseId": run_id,
        "event": event,
        "workflowName": workflow,
        "status": status,
        "conclusion": conclusion,
    }


def _security_run(event="pull_request") -> dict:
    return _run(2, workflow="CodeQL", event=event)


@pytest.mark.parametrize(
    ("previous", "current", "expected"),
    [
        ([], [], False),
        ([], [_run(1), _security_run()], False),
        ([_run(1)], [_run(1)], False),
        ([_security_run()], [_security_run()], False),
        ([_run(1)], [_run(1), _security_run()], False),
        (
            [_run(1, "in_progress", ""), _security_run()],
            [_run(1, "in_progress", ""), _security_run()],
            False,
        ),
        ([_run(1, "in_progress", ""), _security_run()], [_run(1), _security_run()], False),
        ([_run(1), _security_run()], [_security_run(), _run(1)], True),
        ([_run(1), _security_run("push")], [_run(1), _security_run("push")], False),
        (
            [_run(1, event="push"), _security_run("push")],
            [_run(1, event="push"), _security_run("push")],
            True,
        ),
    ],
    ids=[
        "nothing yet",
        "seen once",
        "missing CodeQL",
        "missing CI",
        "a second run appeared",
        "one still running",
        "first completed observation",
        "same runs reordered",
        "different events",
        "main after merge",
    ],
)
def test_ci_waits_until_the_same_runs_are_complete_twice(previous, current, expected):
    assert ci.settled(previous, current) is expected


@pytest.mark.parametrize(("conclusion", "exit_code"), [("success", 0), ("failure", 1)])
def test_ci_reports_the_result_only_after_two_completed_polls(
    monkeypatch, capsys, conclusion, exit_code
):
    observations = iter(
        [
            [_run(1, "in_progress", ""), _security_run()],
            [_run(1, conclusion=conclusion), _security_run()],
            [_run(1, conclusion=conclusion), _security_run()],
        ]
    )
    sleeps = []
    monkeypatch.setattr(ci.sys, "argv", ["ci.py", "abc1234"])
    monkeypatch.setattr(
        ci.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout="abc1234" + "f" * 33)
    )
    monkeypatch.setattr(ci, "runs", lambda sha: next(observations))
    monkeypatch.setattr(ci.time, "sleep", sleeps.append)
    monkeypatch.setattr(ci.time, "monotonic", lambda: 0)

    assert ci.main() == exit_code
    assert sleeps == [ci.POLL, ci.POLL]
    assert capsys.readouterr().out == (
        f"CI for abc1234: CI pull_request {conclusion}\n"
        "CI for abc1234: CodeQL pull_request success\n"
    )


@pytest.mark.parametrize("revision", [None, "abc1234", "HEAD"])
def test_ci_resolves_commit_references_before_asking_for_runs(monkeypatch, revision):
    full_sha = "abc1234" + "f" * 33
    commands, requested = [], []
    monkeypatch.setattr(ci.sys, "argv", ["ci.py", *([revision] if revision else [])])
    monkeypatch.setattr(
        ci.subprocess,
        "run",
        lambda command, **kwargs: commands.append(command) or SimpleNamespace(stdout=full_sha),
    )
    monkeypatch.setattr(ci, "runs", lambda sha: requested.append(sha) or [_run(1), _security_run()])
    monkeypatch.setattr(ci.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ci.time, "monotonic", lambda: 0)

    assert ci.main() == 0
    assert requested == [full_sha, full_sha]
    assert commands == [["git", "rev-parse", "--verify", f"{revision or 'HEAD'}^{{commit}}"]]
