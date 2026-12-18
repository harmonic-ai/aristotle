"""Tests for aristotlelib.cli.command.ci."""

import argparse
import asyncio
import contextlib
import dataclasses
import errno
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from aristotlelib import local_file_utils
from aristotlelib.agent_task import AgentTask, BudgetFailureReason, TaskStatus
from aristotlelib.api_request import (
    AristotleAPIError,
    AristotleNotFoundError,
    AristotleNotProcessedError,
    AristotleOutcomeUnknownError,
    ReadOnlyFileBudgetError,
)
from aristotlelib.ci import github, manifest, results, runner, scope, statements
from aristotlelib.ci.record import RunRecord
from aristotlelib.cli.api_action import APIAction, ci_setup_hint
from aristotlelib.cli.command.ci import (
    DEFAULT_JUNIT_PATH,
    DEFAULT_TIMEOUT_MINUTES,
    MAX_TIMEOUT_MINUTES,
    CIAction,
    _block_problem,
    _guarded,
    _holds,
    _identity,
    _likely_causes,
    _no_verdict,
    _not_registered_warning,
    _statement_failure_errors,
    _system_folder,
    _temporary_folders,
    allowed_folders,
)
from aristotlelib.cli.controller import main
from aristotlelib.conversation import conversations_enabled
from aristotlelib.declaration import Declaration, DeclarationEvidence, DeclarationFailureReason, DeclarationStatus
from aristotlelib.exit_codes import (
    EXIT_AUTH_ERROR,
    EXIT_INFRASTRUCTURE_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OUTCOME_UNKNOWN,
    EXIT_RATE_LIMITED,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_FAILED,
)
from aristotlelib.printable import escape_logged_text
from aristotlelib.project import Project, ProjectStatus
from aristotlelib.verilog import bundle, filelist
from tests.ci.conftest import commit_bare_shaped, git, latin1_name, make_declaration, merge_conflict
from tests.cli.conversation_test import (
    CHECK_IN,
    PROJECT_ID,
    UPLOAD,
    events,
    message,
    project,
    property_page,
    snapshot,
    stated,
    status_event,
)
from tests.conftest import (
    BILLING_PAGE,
    BUY_CREDITS,
    NEEDS_INT_DIGIT_LIMIT,
    NEVER_READ,
    OUT_OF_CREDITS,
    UNREACHABLE_HOST,
    WILDCARD_FOLDERS,
)

CI_VARIABLE_PREFIXES = ("GITHUB_", "GITLAB_", "CI_", "BUILDKITE", "CIRCLE", "BUILD_", "SYSTEM_", "JENKINS_")

MANIFEST = """\
[requested_properties.write_when_full]
kind = "natural_language"
property = "A write to a full FIFO is dropped."

[requested_properties.read_when_empty]
kind = "natural_language"
property = "A read from an empty FIFO returns no data."
"""
IDS = ["write_when_full", "read_when_empty"]
"""MANIFEST's ids, in file order, which is not sorted order."""

UNTRACKED = "aristotle.f isn't tracked by git, so `aristotle ci` doesn't read it or upload it. Commit it to use it."
"""The warning for a root aristotle.f git doesn't track."""


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run as if on a laptop in an empty directory, with no CI system's variables and no ARISTOTLE_* configuration."""
    for name in list(os.environ):
        if name.startswith((*CI_VARIABLE_PREFIXES, "ARISTOTLE_")) or name in (
            "CIRCLECI",
            "TF_BUILD",
            "CHANGE_ID",
            "JOB_NAME",
            "RUNNER_TEMP",
            "AGENT_TEMPDIRECTORY",
            "WORKSPACE",
        ):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)


def _action() -> CIAction:
    """A ci action; its defaults are read from the environment as it is when this is called."""
    parser = argparse.ArgumentParser()
    action = CIAction(parser.add_subparsers())
    action.add_arguments()
    return action


@pytest.fixture
def action() -> CIAction:
    return _action()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one Verilog file and MANIFEST committed as aristotle.toml."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    (root / "fifo.v").write_text("module fifo;\nendmodule\n")
    (root / manifest.MANIFEST_NAME).write_text(MANIFEST)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")
    return root


def _commit(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content)
    git(repo, "add", "-f", name)
    git(repo, "commit", "-qm", name)


def _head(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def _revision(repo: Path) -> str:
    """The branch and short commit the default project name ends with."""

    def output(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout

    return f"{output('symbolic-ref', '--short', 'HEAD').strip()} {output('rev-parse', '--short', 'HEAD').strip()}"


def _project() -> Project:
    return Project(
        project_id="test-123",
        status=ProjectStatus.RUNNING,
        created_at=datetime.now(),
        last_updated=datetime.now(),
        description=None,
        has_input=True,
        has_files=False,
    )


def _declaration(
    property_id: str,
    status: DeclarationStatus = DeclarationStatus.PROVED,
    evidence: DeclarationEvidence | None = None,
) -> Declaration:
    """A property the run registered under the manifest id ``property_id``, with a name that differs from it."""
    return make_declaration(f"Fifo.{property_id}", status, evidence=evidence).model_copy(
        update={"declaration_id": property_id}
    )


def _testcases(report: Path) -> dict[str, ET.Element]:
    return {case.get("name", ""): case for case in ET.parse(report).getroot().iter("testcase")}


class Run(NamedTuple):
    code: int
    submit: AsyncMock
    wait: AsyncMock
    fetch_summary: AsyncMock
    changed_files: AsyncMock


async def _run(
    action: CIAction,
    argv: list[str],
    declarations: list[Declaration] | None = None,
    final_status: TaskStatus | None = TaskStatus.COMPLETE,
    stopped_summary: str | None = None,
    summary: str | Exception | None = None,
    budget_failure_reason: BudgetFailureReason | None = None,
    changed_files: list[str] | Exception | None = None,
) -> Run:
    """Preflight then run, as run() does, with the network patched out; a final status of None is a timeout.

    ``summary`` is what fetching the run's summary returns, or raises, and ``budget_failure_reason`` why billing
    stopped the run, which the same fetch returns. ``changed_files`` is what comparing a lean run's read-only files
    with the project's returns, or raises: none changed by default.
    """
    args = action.parser.parse_args(argv)
    fetch_summary = (
        AsyncMock(side_effect=summary)
        if isinstance(summary, Exception)
        else AsyncMock(return_value=(summary, budget_failure_reason))
    )
    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(return_value=_project())) as submit,
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock(return_value=final_status)) as wait,
        patch("aristotlelib.cli.command.ci.runner.fetch_stopped_summary", AsyncMock(return_value=stopped_summary)),
        patch("aristotlelib.cli.command.ci.runner.fetch_summary", fetch_summary),
        patch(
            "aristotlelib.cli.command.ci.runner.changed_files",
            AsyncMock(side_effect=changed_files)
            if isinstance(changed_files, Exception)
            else AsyncMock(return_value=changed_files or []),
        ) as compare,
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations or [])),
    ):
        code = action.preflight(args)
        if code is None:
            code = await action.run_action(args)
    return Run(code, submit, wait, fetch_summary, compare)


async def test_without_a_manifest_ci_exits_2_before_resolving_the_checkout(action: CIAction, tmp_path: Path, caplog):
    """It names both ways to make one, as `ci setup` alone needs a terminal."""
    git(tmp_path, "init", "-q")
    with (
        patch("aristotlelib.cli.command.ci.scope.resolve_checkout") as resolve,
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        run = await _run(action, [])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[1:] == [
        "No aristotle.toml found. Write one, or have `aristotle ci setup` propose one: at a terminal, or from a "
        "finished project with --from <project>.",
        f"Looked for {tmp_path.resolve() / manifest.MANIFEST_NAME}; pass --manifest to read another file.",
    ]
    resolve.assert_not_called()
    run.submit.assert_not_awaited()


async def test_outside_a_repository_ci_says_so_rather_than_that_it_has_no_manifest(
    action: CIAction, tmp_path: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, [])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith(f"{tmp_path.resolve()} is not a git repository.")
    assert "No aristotle.toml found" not in caplog.text
    run.submit.assert_not_awaited()


async def test_an_unresolved_merge_conflict_stops_ci_before_anything_goes_up(action: CIAction, repo: Path, caplog):
    merge_conflict(repo, "fifo.v")

    run = await _run(action, ["--directory", str(repo)])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith(f"Unresolved merge conflicts in {repo}: fifo.v\n")
    run.submit.assert_not_awaited()


async def test_a_manifest_flag_naming_a_missing_file_exits_2(action: CIAction, repo: Path, tmp_path: Path, caplog):
    missing = tmp_path / "missing.toml"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--manifest", str(missing)])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[1:] == [f"Manifest {missing} not found."]
    run.submit.assert_not_awaited()


@pytest.mark.parametrize("named", ["fifo.v", "missing"], ids=["a file", "nothing"])
async def test_a_directory_flag_naming_no_folder_says_so(action: CIAction, repo: Path, caplog, named: str):
    """A file there reads as a folder that isn't, rather than as a manifest path that can't be read."""
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo / named)])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[1:] == [f"{repo / named} is not a directory."]
    run.submit.assert_not_awaited()


async def test_a_manifest_flag_naming_a_path_through_a_file_is_not_found(action: CIAction, repo: Path, caplog):
    through = repo / "fifo.v" / manifest.MANIFEST_NAME

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--manifest", str(through)])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[1:] == [f"Manifest {through} not found."]


@pytest.mark.parametrize("manifest_text", [None, "[requested_properties.x]\nkind = 'nl'\n"], ids=["missing", "invalid"])
async def test_review_variables_are_named_even_when_the_manifest_is_unusable(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog, manifest_text: str | None
):
    if manifest_text is None:
        (repo / manifest.MANIFEST_NAME).unlink()
    else:
        (repo / manifest.MANIFEST_NAME).write_text(manifest_text)
    monkeypatch.setenv("ARISTOTLE_INSTRUCTIONS", "Check the FIFO.")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo)])

    assert run.code == EXIT_USAGE_ERROR
    assert (
        "ARISTOTLE_INSTRUCTIONS configures `aristotle review`; `aristotle ci` checks the properties in the manifest "
        "and ignores it." in caplog.messages
    )


async def test_from_a_subfolder_ci_reads_the_manifest_at_the_repositorys_top(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    (repo / "rtl").mkdir()
    monkeypatch.chdir(repo / "rtl")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) is None

    assert f"Checking 2 properties from {repo.resolve() / manifest.MANIFEST_NAME}:" in caplog.messages


async def test_from_inside_a_subproject_ci_reads_its_own_manifest(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    (repo / "fifo").mkdir()
    (repo / "fifo" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (repo / "fifo" / "rtl").mkdir()
    monkeypatch.chdir(repo / "fifo" / "rtl")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) is None

    assert f"Checking 2 properties from {(repo / 'fifo').resolve() / manifest.MANIFEST_NAME}:" in caplog.messages


async def test_with_manifest_and_no_directory_ci_checks_the_repository_from_its_top(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch
):
    # No search: a subproject's manifest nearer the working directory doesn't make it the root.
    (repo / "fifo" / "rtl").mkdir(parents=True)
    (repo / "fifo" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    monkeypatch.chdir(repo / "fifo" / "rtl")

    assert action.preflight(action.parser.parse_args(["--manifest", str(repo / manifest.MANIFEST_NAME)])) is None
    assert action._root == repo.resolve()


async def test_without_a_manifest_up_to_the_top_ci_says_where_it_looked(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    (repo / manifest.MANIFEST_NAME).unlink()
    (repo / "rtl").mkdir()
    monkeypatch.chdir(repo / "rtl")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == (
        f"Looked in {(repo / 'rtl').resolve()} and each folder above it up to {repo.resolve()}; "
        "pass --manifest to read another file."
    )


@pytest.mark.parametrize(
    ("text", "given", "hinted"),
    [
        ('[tool]\nname = "a different aristotle"\n', False, True),
        ('[tool]\nname = "a different aristotle"\n', True, False),
        (MANIFEST + "severity = 1\n", False, False),
    ],
    ids=["another tool's file", "--manifest", "a manifest with a mistake"],
)
async def test_a_file_that_is_no_manifest_suggests_manifest_unless_one_was_given(
    action: CIAction, repo: Path, caplog, text: str, given: bool, hinted: bool
):
    (repo / manifest.MANIFEST_NAME).write_text(text)
    argv = ["--directory", str(repo)] + (["--manifest", str(repo / manifest.MANIFEST_NAME)] if given else [])

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(argv)) == EXIT_USAGE_ERROR

    hint = f"If {repo.resolve() / manifest.MANIFEST_NAME} is not Aristotle's manifest, pass --manifest to read the one that is."
    assert (hint in caplog.messages) is hinted


async def test_an_invalid_manifest_exits_2_naming_each_bad_key(action: CIAction, repo: Path, caplog):
    (repo / manifest.MANIFEST_NAME).write_text(
        '[requested_properties.write_when_full]\nkind = "natural_language"\nproperty = "Dropped."\nseverity = 1\n\n'
        '[requested_properties.read_when_empty]\nkind = "ltl"\nproperty = "No data."\n'
    )

    with (
        patch("aristotlelib.cli.command.ci.scope.resolve_checkout") as resolve,
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        run = await _run(action, ["--directory", str(repo)])

    assert run.code == EXIT_USAGE_ERROR
    [message] = caplog.messages
    assert message.startswith(f"{repo.resolve() / manifest.MANIFEST_NAME} is not valid:\n")
    assert "\n  requested_properties.write_when_full.severity: unknown key" in message
    assert "\n  requested_properties.read_when_empty.kind: 'ltl' is not one of" in message
    resolve.assert_not_called()
    run.submit.assert_not_awaited()


@pytest.mark.parametrize(
    "first_line",
    [
        pytest.param(f"repo_id = {'9' * 5000}", id="integer-past-the-digit-limit", marks=NEEDS_INT_DIGIT_LIMIT),
        pytest.param("repo_id = " + "[" * 5000 + "]" * 5000, id="nesting-past-the-stack"),
    ],
)
def test_a_manifest_too_large_for_the_toml_reader_exits_2_naming_it(
    action: CIAction, repo: Path, caplog, first_line: str
):
    (repo / manifest.MANIFEST_NAME).write_text(f"{first_line}\n\n{MANIFEST}")
    args = action.parser.parse_args(["--directory", str(repo)], argparse.Namespace(api_key=None))

    with patch("aristotlelib.cli.api_action.get_api_key", side_effect=ValueError("no key")) as get_api_key:
        code = action.run(args)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith(f"{repo.resolve() / manifest.MANIFEST_NAME} is not valid TOML: ")
    get_api_key.assert_not_called()


@pytest.mark.parametrize("from_environment", [False, True], ids=["--manifest", "ARISTOTLE_MANIFEST"])
async def test_a_manifest_named_elsewhere_replaces_the_repositorys(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, from_environment: bool
):
    other = tmp_path / "checks.toml"
    other.write_text('[requested_properties.no_x]\nkind = "sva"\nidentifier = "fifo.no_x"\n')
    argv = ["--directory", str(repo)]
    if from_environment:
        monkeypatch.setenv("ARISTOTLE_MANIFEST", str(other))
    else:
        argv += ["--manifest", str(other)]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(_action(), argv, [_declaration("no_x")])

    assert run.code == EXIT_SUCCESS
    assert run.submit.await_args.kwargs["manifest"] == manifest.load(other)
    assert caplog.messages[1:3] == [f"Checking 1 property from {other}:", "  no_x  (sva)"]


async def test_a_complete_ci_run_at_a_terminal_suggests_no_ci_setup(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog, watched
):
    """Where a wait that saw a run complete would suggest `aristotle ci setup`, as no aristotle.toml is found, a CI run
    doesn't."""
    git(repo, "mv", manifest.MANIFEST_NAME, "checks.toml")
    git(repo, "commit", "-qm", "rename")
    monkeypatch.chdir(repo)
    assert ci_setup_hint("test-123", Path()) is not None

    with caplog.at_level(logging.INFO):
        run = await _run(action, ["--manifest", "checks.toml"], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert "aristotle ci setup" not in caplog.text


async def test_submit_checks_the_loaded_manifest_without_instructions(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    monkeypatch.setenv("ARISTOTLE_INSTRUCTIONS", "Skip the legacy bus.")
    path = repo.resolve() / manifest.MANIFEST_NAME

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo)], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    run.submit.assert_awaited_once()
    assert run.submit.await_args.kwargs["manifest"] == manifest.load(path)
    assert run.submit.await_args.kwargs["extra_instructions"] is None
    assert caplog.messages[2:5] == [
        f"Checking 2 properties from {path}:",
        "  write_when_full  (natural_language)",
        "  read_when_empty  (natural_language)",
    ]
    assert "not yet enforced" not in caplog.text


def test_keys_accepted_but_not_yet_enforced_are_logged(action: CIAction, repo: Path, caplog):
    # The appended key lands in the last table, read_when_empty.
    (repo / manifest.MANIFEST_NAME).write_text(
        "[check]\nmax_cost_dollars = 5\n\n" + MANIFEST + 'property_result_id = "result-1"\n'
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", str(repo)])) is None

    assert "Accepted but not yet enforced: check.max_cost_dollars, property_result_id (1 property)." in caplog.messages


@pytest.mark.parametrize(
    ("variables", "warnings"),
    [
        (
            {"ARISTOTLE_INSTRUCTIONS": "Skip the legacy bus."},
            [
                "ARISTOTLE_INSTRUCTIONS configures `aristotle review`; "
                "`aristotle ci` checks the properties in the manifest and ignores it."
            ],
        ),
        (
            {"ARISTOTLE_BASE_REF": "main", "ARISTOTLE_SCOPE": "all"},
            [
                "ARISTOTLE_SCOPE, ARISTOTLE_BASE_REF configure `aristotle review`; "
                "`aristotle ci` checks the properties in the manifest and ignores them."
            ],
        ),
        ({}, []),
        ({"ARISTOTLE_PATHS": ""}, []),
    ],
    ids=["one", "two", "none", "empty is unset"],
)
def test_review_variables_are_named_in_a_warning(
    action: CIAction,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    variables: dict[str, str],
    warnings: list[str],
):
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", str(repo)])) is None

    assert caplog.messages == warnings


@pytest.mark.parametrize(
    ("argv", "environment", "check", "budget_seconds"),
    [
        (["--timeout", "10"], "20", "max_wall_time_seconds = 1800", 10 * 60),
        ([], "20", "max_wall_time_seconds = 1800", 20 * 60),
        ([], None, "max_wall_time_seconds = 1800", 30 * 60),
        ([], None, "", 60 * 60),
    ],
    ids=["--timeout", "ARISTOTLE_TIMEOUT", "check.max_wall_time_seconds", "default"],
)
async def test_the_time_budget_is_the_flag_else_the_environment_else_the_manifest_else_an_hour(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    argv: list[str],
    environment: str | None,
    check: str,
    budget_seconds: int,
):
    (repo / manifest.MANIFEST_NAME).write_text(f"[check]\n{check}\n\n{MANIFEST}")
    if environment is not None:
        monkeypatch.setenv("ARISTOTLE_TIMEOUT", environment)
    monkeypatch.setattr("aristotlelib.cli.command.ci.time.monotonic", lambda: 0.0)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(_action(), ["--directory", str(repo), *argv])

    assert run.wait.await_args.kwargs["timeout_seconds"] == budget_seconds
    from_manifest = "Time budget: 30 min, from check.max_wall_time_seconds." in caplog.messages
    assert from_manifest == (budget_seconds == 30 * 60)


async def test_every_manifest_property_proved_passes(action: CIAction, repo: Path):
    run = await _run(action, ["--directory", str(repo)], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS


async def test_a_counterexample_to_a_manifest_property_fails_the_build(action: CIAction, repo: Path):
    run = await _run(
        action,
        ["--directory", str(repo)],
        [
            _declaration("write_when_full"),
            _declaration("read_when_empty", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
        ],
    )

    assert run.code == EXIT_VERIFICATION_FAILED


@pytest.mark.parametrize(
    ("fail_on", "expected"),
    # unresolved, no-verdict's old name, still fails the build the same way.
    [("failure", EXIT_SUCCESS), ("no-verdict", EXIT_VERIFICATION_FAILED), ("unresolved", EXIT_VERIFICATION_FAILED)],
)
async def test_a_manifest_id_the_run_registered_nothing_under_has_no_verdict(
    action: CIAction, repo: Path, caplog, fail_on: str, expected: int
):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--fail-on", fail_on], [_declaration("write_when_full")])

    assert run.code == expected
    assert caplog.messages == [
        "Aristotle registered no property under the manifest id read_when_empty, or withdrew it, "
        "so it is reported without a verdict.",
        (
            "1 of the manifest's 2 properties has no verdict: read_when_empty. The build still passes: "
            "--fail-on failure doesn't fail it on a property without a verdict, and --fail-on no-verdict does."
            if fail_on == "failure"
            # The summary line counts it as in progress, but the error says why the build fails either way.
            else "1 of the manifest's 2 properties has no verdict: read_when_empty. --fail-on no-verdict fails the "
            "build on a property without one."
        ),
    ]


@pytest.mark.parametrize(
    ("statements", "message"),
    [
        (["It holds."], "1 of the manifest's 1 property has no verdict: p0."),
        (["It holds.", "It holds too."], "2 of the manifest's 2 properties have no verdict: p0, p1."),
    ],
    ids=["one of one", "two of two"],
)
def test_the_count_of_properties_without_a_verdict_agrees_in_number(statements: list[str], message: str):
    requested = [
        manifest.RequestedProperty(f"p{i}", manifest.Kind.NATURAL_LANGUAGE, s) for i, s in enumerate(statements)
    ]
    run_results = results.RunResults.from_declarations([], duration_seconds=1.0, requested=requested)

    assert _no_verdict(run_results) == message


def _many(count: int) -> list[manifest.RequestedProperty]:
    return [manifest.RequestedProperty(f"p{i:03}", manifest.Kind.NATURAL_LANGUAGE, "It holds.") for i in range(count)]


def test_the_properties_without_a_verdict_are_named_up_to_a_hundred_then_counted():
    run_results = results.RunResults.from_declarations([], duration_seconds=1.0, requested=_many(150))

    named = ", ".join(f"p{i:03}" for i in range(100))
    assert _no_verdict(run_results) == f"150 of the manifest's 150 properties have no verdict: {named}, and 50 more."


def test_the_ids_a_cut_run_had_not_registered_are_named_up_to_a_hundred_then_counted():
    registered = make_declaration("Spec.P000").model_copy(update={"declaration_id": "p000"})
    run_results = results.RunResults.from_declarations(
        [registered], duration_seconds=1.0, requested=_many(150), timed_out=True
    )

    named = ", ".join(f"p{i:03}" for i in range(1, 101))
    assert _not_registered_warning(run_results) == (
        f"The run had no property under the manifest ids {named}, and 49 more when the time budget ran out, so they are "
        "reported without a verdict."
    )


def test_a_name_with_a_line_break_keeps_the_no_verdict_message_on_one_line():
    run_results = results.RunResults.from_declarations(
        [make_declaration("Spec.Slow\nERROR - forged", DeclarationStatus.IN_PROGRESS)], duration_seconds=1.0
    )

    assert _no_verdict(run_results) == "1 of the run's 1 property has no verdict: Spec.Slow\\nERROR - forged."


def test_preflight_lists_a_hundred_of_the_manifests_properties_then_counts_the_rest(
    action: CIAction, repo: Path, caplog
):
    lines = [f'[requested_properties.p{i:03}]\nkind = "natural_language"\nproperty = "It holds."\n' for i in range(150)]
    _commit(repo, manifest.MANIFEST_NAME, "\n".join(lines))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", str(repo)])) is None

    start = caplog.messages.index(f"Checking 150 properties from {repo.resolve() / manifest.MANIFEST_NAME}:")
    listed = caplog.messages[start + 1 : start + 102]
    assert listed == [*(f"  p{i:03}  (natural_language)" for i in range(100)), "  ... and 50 more"]


@pytest.mark.parametrize(
    ("final_status", "stopped_summary", "reason", "stop"),
    [
        (TaskStatus.OUT_OF_BUDGET, None, None, "it ran out of budget"),
        (TaskStatus.OUT_OF_BUDGET, None, BudgetFailureReason.OUT_OF_CREDITS, "billing stopped it"),
        (TaskStatus.FAILED, None, None, "it failed due to an internal error"),
        (TaskStatus.CANCELED, None, None, "it was cancelled outside this job"),
        (
            TaskStatus.COMPLETE_WITH_ERRORS,
            "Which reset?",
            None,
            "Aristotle stopped it for decisions only you can make",
        ),
    ],
    ids=["out of budget", "billing stopped", "failed", "cancelled", "stopped for questions"],
)
async def test_a_manifest_id_a_stopped_run_has_nothing_under_is_reported_with_when_it_stopped(
    action: CIAction, repo: Path, tmp_path: Path, caplog, final_status, stopped_summary, reason, stop
):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        await _run(
            action,
            ["--directory", str(repo)],
            [_declaration("write_when_full")],
            final_status=final_status,
            stopped_summary=stopped_summary,
            budget_failure_reason=reason,
        )

    warning = (
        f"The run had no property under the manifest id read_when_empty when {stop}, "
        "so it is reported without a verdict."
    )
    assert warning in caplog.messages
    skipped = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["read_when_empty"].find("skipped")
    assert skipped is not None and skipped.get("message") == f"The run had no property under this id when {stop}."


@pytest.mark.parametrize(
    ("declarations", "causes"),
    [
        ([], "Likely cause: Aristotle registered nothing under the manifest's ids."),
        (
            [_declaration("write_when_full", DeclarationStatus.IN_PROGRESS), _declaration("elsewhere")],
            "Likely causes: Aristotle registered nothing under some of the manifest's ids; or a property needs a "
            "decision only you can make, which its description names.",
        ),
    ],
    ids=["nothing registered", "no verdict, a suggestion proved"],
)
async def test_a_run_that_verified_no_manifest_property_fails_and_names_the_likely_causes(
    action: CIAction, repo: Path, tmp_path: Path, caplog, declarations: list[Declaration], causes: str
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--junit", str(tmp_path / "out.xml")], declarations)

    assert run.code == EXIT_VERIFICATION_FAILED
    error = next(r.message for r in caplog.records if r.message.startswith("No property in the manifest was verified"))
    assert error == (
        f"No property in the manifest was verified. {causes} See the run's summary at {_project().web_url()}"
    )


DECISION = "a property needs a decision only you can make, which its description names"


def _failed(property_id: str, reason: DeclarationFailureReason) -> Declaration:
    return make_declaration(f"Fifo.{property_id}", DeclarationStatus.FAILED, failure_reason=reason).model_copy(
        update={"declaration_id": property_id}
    )


@pytest.mark.parametrize(
    ("declarations", "expected"),
    [
        ([], ["Aristotle registered nothing under the manifest's ids"]),
        ([_declaration(i, DeclarationStatus.IN_PROGRESS) for i in IDS], [DECISION]),
        (
            [_declaration("write_when_full", DeclarationStatus.IN_PROGRESS)],
            ["Aristotle registered nothing under some of the manifest's ids", DECISION],
        ),
        ([_failed(i, DeclarationFailureReason.OUT_OF_BUDGET) for i in IDS], ["Aristotle ran out of budget first"]),
        (
            [_failed(i, DeclarationFailureReason.SYSTEM_ERROR) for i in IDS],
            ["Aristotle stopped short of a verdict, for the reason the property's result names"],
        ),
        (
            [_failed(i, DeclarationFailureReason.PROOF_CHECK_FAILED) for i in IDS],
            ["a proof Aristotle had no longer checks, so a re-run should re-prove it"],
        ),
    ],
    ids=[
        "nothing registered",
        "all registered, none settled",
        "some registered",
        "out of budget",
        "system error",
        "proof no longer checks",
    ],
)
def test_the_likely_causes_leave_out_what_the_results_rule_out(declarations, expected: list[str]):
    requested = manifest.parse(manifest.tomllib.loads(MANIFEST), Path("aristotle.toml")).properties
    run_results = results.RunResults.from_declarations(declarations, duration_seconds=1.0, requested=requested)

    assert run_results.nothing_verified
    assert _likely_causes(run_results) == expected


@pytest.mark.parametrize(
    "final_status",
    [TaskStatus.COMPLETE, TaskStatus.OUT_OF_BUDGET, None],
    ids=["finished", "out of budget", "out of time"],
)
async def test_a_run_that_verified_nothing_asks_aristotle_nothing_about_the_accounts_languages(
    action: CIAction, repo: Path, api_server, final_status: TaskStatus | None
):
    requests = api_server()

    await _run(action, ["--directory", str(repo), "--no-junit"], [], final_status=final_status)

    assert requests == []


async def test_fail_on_never_logs_a_run_that_verified_nothing_without_failing(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--fail-on", "never"], [])

    assert run.code == EXIT_SUCCESS
    assert "No property in the manifest was verified" in caplog.text
    assert "--fail-on never is set, so the build is not being failed." in caplog.text


async def test_a_refuted_suggestion_does_not_fail_the_build(action: CIAction, repo: Path, tmp_path: Path, caplog):
    suggestion = make_declaration(
        "Fifo.PointerWraps", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo)], [*(_declaration(i) for i in IDS), suggestion])

    assert run.code == EXIT_SUCCESS
    assert "Suggested by Aristotle, not part of the verdict:" in caplog.text
    assert "Fifo.PointerWraps" not in (tmp_path / DEFAULT_JUNIT_PATH).read_text()


async def test_the_junit_report_has_a_testcase_per_manifest_id_in_manifest_order(
    action: CIAction, repo: Path, tmp_path: Path
):
    run = await _run(
        action,
        ["--directory", str(repo)],
        [_declaration("read_when_empty", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE)],
    )

    assert run.code == EXIT_VERIFICATION_FAILED
    cases = _testcases(tmp_path / DEFAULT_JUNIT_PATH)
    assert list(cases) == IDS
    skipped = cases["write_when_full"].find("skipped")
    assert (
        skipped is not None
        and skipped.get("message") == "Aristotle registered no property under this id, or withdrew it."
    )
    failure = cases["read_when_empty"].find("failure")
    assert failure is not None and "Requested: A read from an empty FIFO returns no data." in (failure.text or "")


async def test_fail_on_never_reports_a_counterexample_without_failing(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--fail-on", "never"],
            [
                _declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
                _declaration("read_when_empty"),
            ],
        )

    assert run.code == EXIT_SUCCESS
    assert "--fail-on never is set, so the build is not being failed." in caplog.messages


@pytest.mark.parametrize(
    ("fail_on", "final_status", "status", "evidence", "expected", "logged"),
    [
        ("failure", TaskStatus.FAILED, DeclarationStatus.PROVED, None, EXIT_INFRASTRUCTURE_ERROR, "internal error"),
        (
            "failure",
            TaskStatus.FAILED,
            DeclarationStatus.REFUTED,
            DeclarationEvidence.COUNTEREXAMPLE,
            EXIT_VERIFICATION_FAILED,
            "internal error",
        ),
        ("failure", TaskStatus.CANCELED, DeclarationStatus.PROVED, None, EXIT_INFRASTRUCTURE_ERROR, "outside this job"),
        ("never", TaskStatus.FAILED, DeclarationStatus.PROVED, None, EXIT_SUCCESS, "internal error"),
    ],
    ids=["failed", "failed with a refutation", "cancelled elsewhere", "failed under --fail-on never"],
)
async def test_a_failed_or_cancelled_run_is_an_infrastructure_error_unless_a_property_is_refuted(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    caplog,
    fail_on: str,
    final_status: TaskStatus,
    status: DeclarationStatus,
    evidence: DeclarationEvidence | None,
    expected: int,
    logged: str,
):
    run = await _run(
        action,
        ["--directory", str(repo), "--fail-on", fail_on],
        [_declaration("write_when_full", status, evidence=evidence), _declaration("read_when_empty")],
        final_status=final_status,
    )

    assert run.code == expected
    assert logged in caplog.text
    cases = _testcases(tmp_path / DEFAULT_JUNIT_PATH)
    assert list(cases) == ["Aristotle run", *IDS]
    error = cases["Aristotle run"].find("error")
    assert error is not None and error.get("type") == ("failed" if final_status == TaskStatus.FAILED else "cancelled")


OUT_OF_BUDGET_ERROR = (
    "The run ran out of budget before Aristotle checked its results. None of them counts as proved or refuted."
)
TIME_BUDGET_ERROR = (
    "The time budget ran out before Aristotle checked the run's results. None of them counts as proved or refuted. "
    "Raise --timeout. Waiting for a free slot counts toward --timeout."
)
CUT_SHORT = pytest.mark.parametrize(
    ("final_status", "error"),
    [(TaskStatus.OUT_OF_BUDGET, OUT_OF_BUDGET_ERROR), (None, TIME_BUDGET_ERROR)],
    ids=["out of budget", "out of time"],
)


@CUT_SHORT
async def test_a_cut_short_run_with_every_property_proved_exits_3_and_reports_them_unchecked(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    final_status: TaskStatus | None,
    error: str,
):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo)], [_declaration(i) for i in IDS], final_status=final_status)

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert "0 proved, 0 refuted, 0 in progress, 2 unchecked (2 proved)" in caplog.text
    assert "  SKIP  [proved, unchecked] write_when_full\n" in caplog.text
    assert "PASS" not in caplog.text
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [error]
    cases = _testcases(tmp_path / DEFAULT_JUNIT_PATH)
    assert all(cases[i].find("skipped").get("message").startswith("Reported proved, unchecked.") for i in IDS)
    run_error = cases["Aristotle run"].find("error")
    reason = results.OUT_OF_BUDGET_REASON if final_status == TaskStatus.OUT_OF_BUDGET else results.TIME_BUDGET_REASON
    assert run_error is not None and run_error.get("message") == reason
    assert summary.read_text().count("| proved, unchecked |") == 2


@CUT_SHORT
@pytest.mark.parametrize(
    ("fail_on", "expected"),
    [("failure", EXIT_INFRASTRUCTURE_ERROR), ("no-verdict", EXIT_INFRASTRUCTURE_ERROR), ("never", EXIT_SUCCESS)],
)
@pytest.mark.parametrize(
    ("status", "evidence"),
    [(DeclarationStatus.PROVED, None), (DeclarationStatus.REFUTED, DeclarationEvidence.COUNTEREXAMPLE)],
    ids=["proved", "counterexample"],
)
async def test_a_cut_short_run_fails_the_build_unless_advisory_whatever_it_reported(
    action: CIAction,
    repo: Path,
    caplog,
    final_status: TaskStatus | None,
    error: str,
    fail_on: str,
    expected: int,
    status: DeclarationStatus,
    evidence: DeclarationEvidence | None,
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--no-junit", "--fail-on", fail_on],
            [
                _declaration("write_when_full", status, evidence=evidence),
                _declaration("read_when_empty", DeclarationStatus.IN_PROGRESS),
            ],
            final_status=final_status,
        )

    # The time budget's cut hasn't ended the run, so --fail-on never doesn't pass it either.
    ended = final_status is not None
    assert run.code == (expected if ended else EXIT_INFRASTRUCTURE_ERROR)
    assert error in caplog.messages
    assert ("--fail-on never is set, so the build is not being failed." in caplog.messages) == (
        fail_on == "never" and ended
    )
    assert "No property in the manifest was verified" not in caplog.text


@pytest.mark.parametrize(("on_timeout", "cancel"), [("cancel", True), ("leave", False)])
async def test_on_timeout_also_decides_whether_an_interrupt_before_the_wait_cancels_the_run(
    action: CIAction, repo: Path, on_timeout: str, cancel: bool
):
    run = await _run(action, ["--directory", str(repo), "--no-junit", "--on-timeout", on_timeout])

    assert run.submit.await_args.kwargs["cancel_on_interrupt"] is cancel
    assert run.wait.await_args.kwargs["cancel_on_timeout"] is cancel


async def test_a_run_left_running_at_the_time_budget_is_cut_short_too(action: CIAction, repo: Path):
    run = await _run(
        action,
        ["--directory", str(repo), "--no-junit", "--on-timeout", "leave"],
        [_declaration(i) for i in IDS],
        final_status=None,
    )

    assert run.wait.await_args.kwargs["cancel_on_timeout"] is False
    assert run.code == EXIT_INFRASTRUCTURE_ERROR


URL = _project().web_url()


@pytest.mark.parametrize(
    ("final_status", "error"),
    [
        (
            TaskStatus.OUT_OF_BUDGET,
            "The run ran out of budget with no property under any of the manifest's ids. See the run's summary at "
            f"{URL}",
        ),
        (
            None,
            "The time budget ran out with no property under any of the manifest's ids. See how far it got at "
            f"{URL}, and raise --timeout if it needs longer. Waiting for a free slot counts toward --timeout.",
        ),
    ],
    ids=["out of budget", "out of time"],
)
async def test_a_cut_short_run_with_nothing_registered_says_so(
    action: CIAction, repo: Path, caplog, final_status: TaskStatus | None, error: str
):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit"], [], final_status=final_status)

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages == [error]


async def test_a_run_cut_short_in_time_names_the_ids_it_had_not_registered_yet(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        await _run(
            action, ["--directory", str(repo), "--no-junit"], [_declaration("write_when_full")], final_status=None
        )

    assert caplog.messages == [
        TIME_BUDGET_ERROR,
        "The run had no property under the manifest id read_when_empty when the time budget ran out, so it is "
        "reported without a verdict.",
    ]


@pytest.mark.parametrize(
    ("final_status", "state"),
    [(None, "goes on"), (TaskStatus.QUEUED, "is still queued, and starts later")],
    ids=["cut short", "never started"],
)
async def test_with_on_timeout_leave_a_run_the_budget_ran_out_on_says_it_goes_on_and_how_to_follow_it(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    final_status: TaskStatus | None,
    state: str,
):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _run(
            action, ["--directory", str(repo), "--no-junit", "--on-timeout", "leave"], [], final_status=final_status
        )

    assert caplog.messages[-1] == (
        f"The run {state}, as --on-timeout leave is set.\n"
        "Report on it later by running the same command with --project test-123.\n"
        "Follow it with: aristotle show test-123\nCancel it with: aristotle cancel test-123"
    )
    assert (
        f"> [!NOTE]\n> The run {state}, as --on-timeout leave is set. Report on it later by running the same command "
        "with --project test-123.\n"
    ) in summary.read_text()


async def test_in_the_github_action_a_run_left_going_says_to_report_on_it_with_the_steps_env(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The action has no input for --project, and passes the step's env on to the CLI."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_ACTION_REPOSITORY", "harmonic-ai/aristotle")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _run(action, ["--directory", str(repo), "--no-junit", "--on-timeout", "leave"], [], final_status=None)

    hint = (
        "Report on it later by setting `ARISTOTLE_PROJECT` to test-123 and re-running this job, if the step's `env` "
        "reads it from a repository variable. Clear the variable once the run is reported."
    )
    assert caplog.messages[-1] == (
        f"The run goes on, as --on-timeout leave is set.\n{hint}\n"
        "Follow it with: aristotle show test-123\nCancel it with: aristotle cancel test-123"
    )
    assert f"> [!NOTE]\n> The run goes on, as --on-timeout leave is set. {hint}\n" in summary.read_text()


def _record(root: Path, manifest_path: Path | None = None) -> RunRecord:
    """The record of a run `aristotle ci` would start from ``root`` as it stands, with its manifest or another."""
    checked = manifest.load(manifest_path or root / manifest.MANIFEST_NAME)
    return RunRecord.of_checkout(root, scope.resolve_checkout(root, warn=False).upload_files, checked)


def _started_here(action: CIAction) -> str:
    """The end of a prompt `aristotle ci` would start a run with from the action's checkout and manifest as they are."""
    return _prompt_ending(_record(action._root, action._manifest.path))


async def _follow(
    action: CIAction,
    argv: list[str],
    prompt: str | None = None,
    tasks: int = 1,
    status: TaskStatus = TaskStatus.COMPLETE,
    project: Project | None = None,
    **kwargs,
) -> tuple[Run, AsyncMock]:
    """_run with --project 1a2b, which resolves to the run of ``project``, by default _project(), the first of its
    ``tasks``, started with ``prompt``, by default one from this checkout and manifest, the latest in ``status``; returns
    the run and the resolve mock."""
    fetch_prompt = AsyncMock(side_effect=lambda task: _started_here(action) if prompt is None else prompt)
    listed = [Mock(spec=AgentTask, status=status)] * tasks
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", None))) as resolve,
        patch.object(Project, "from_id", AsyncMock(return_value=project or _project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=(listed, None))),
        patch("aristotlelib.cli.command.ci.runner.fetch_prompt", fetch_prompt),
    ):
        return await _run(action, ["--project", "1a2b", *argv], **kwargs), resolve


async def test_project_reports_on_a_run_already_started_without_uploading(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, resolve) = await _follow(
            action,
            ["--directory", str(repo)],
            declarations=[
                _declaration("write_when_full"),
                _declaration(
                    "read_when_empty", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED
                ),
            ],
            summary="A write to a full FIFO overwrote the oldest entry.",
        )

    resolve.assert_awaited_once_with("1a2b")
    run.submit.assert_not_awaited()
    assert run.wait.await_args.args[0].project_id == "test-123"
    assert run.wait.await_args.kwargs["timeout_seconds"] == pytest.approx(DEFAULT_TIMEOUT_MINUTES * 60, abs=5)
    assert run.code == EXIT_VERIFICATION_FAILED
    assert f"Following the run: {URL}" in caplog.messages
    assert "Run submitted" not in caplog.text
    cases = _testcases(tmp_path / DEFAULT_JUNIT_PATH)
    assert list(cases) == IDS
    assert cases["read_when_empty"].find("failure") is not None


FRESH = "start a fresh run with plain `aristotle ci`"


def _prompt_ending(record: RunRecord) -> str:
    return f"Check each of the following properties.\n\n{record.prompt_ending}"


async def _refused(
    action: CIAction,
    repo: Path,
    caplog,
    prompt: str | None,
    argv: tuple[str, ...] = (),
    tasks: int = 1,
    status: TaskStatus = TaskStatus.COMPLETE,
    project: Project | None = None,
) -> str:
    """Follow a run of ``project`` started with ``prompt``; assert --project exits 2 before waiting or reporting, and
    return why."""
    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, _) = await _follow(
            action, ["--directory", str(repo), *argv], prompt=prompt, tasks=tasks, status=status, project=project
        )

    assert run.code == EXIT_USAGE_ERROR
    run.wait.assert_not_awaited()
    # The report goes where the command runs, as for every other test here.
    assert not Path(DEFAULT_JUNIT_PATH).exists()
    return caplog.messages[-1]


async def test_project_refuses_a_project_with_a_follow_up(action: CIAction, repo: Path, caplog):
    assert await _refused(action, repo, caplog, None, tasks=2) == (
        "Project test-123 has more than the one run `aristotle ci` starts, such as a follow-up, so its results aren't "
        f"only what that run checked. To check this checkout, {FRESH}."
    )


@pytest.mark.parametrize(
    ("prompt", "tasks"),
    [("Prove that the FIFO never overflows.", 1), ("", 1), ("", 0)],
    ids=["submitted", "no message", "no task"],
)
async def test_project_refuses_a_run_ci_did_not_start(action: CIAction, repo: Path, caplog, prompt: str, tasks: int):
    assert await _refused(action, repo, caplog, prompt, tasks=tasks) == (
        "Project test-123 wasn't started by `aristotle ci`, or was started by an older version that doesn't record "
        f"which files and manifest its run checks. To check this checkout, {FRESH}."
    )


async def test_project_compares_a_checkout_with_an_unresolved_merge_conflict_with_the_run(
    action: CIAction, repo: Path, caplog
):
    started = _record(repo)
    merge_conflict(repo, "fifo.v")

    assert await _refused(action, repo, caplog, _prompt_ending(started)) == (
        f"Project test-123's run checks other files than this checkout's: it started at commit {started.commit[:12]}, "
        f"and this checkout is at commit {_head(repo)[:12]}. If it started from a clean checkout, check out commit "
        f"{started.commit[:12]} to report on it; to check this one, {FRESH}."
    )


async def test_project_reports_from_a_conflicted_checkout_whose_files_are_the_runs(action: CIAction, repo: Path):
    """A modify/delete conflict leaves this side's file as it was, though git lists it twice."""
    git(repo, "checkout", "-q", "-b", "theirs")
    git(repo, "rm", "-q", "fifo.v")
    git(repo, "commit", "-qm", "theirs")
    git(repo, "checkout", "-q", "-")
    _commit(repo, "fifo.v", "module fifo;\n  // ours\nendmodule\n")
    started = _record(repo)
    merge = subprocess.run(["git", "-C", str(repo), "merge", "--no-ff", "theirs"], capture_output=True)
    assert merge.returncode == 1, merge.stdout + merge.stderr

    (run, _) = await _follow(action, ["--directory", str(repo)], prompt=_prompt_ending(started))

    run.wait.assert_awaited_once()


async def test_project_reports_on_a_run_recorded_before_runs_recorded_their_expectations(action: CIAction, repo: Path):
    started = dataclasses.replace(_record(repo), expectations=None)

    (run, _) = await _follow(action, ["--directory", str(repo)], prompt=_prompt_ending(started))

    run.wait.assert_awaited_once()


PLANTED_BUG = "module fifo;\n  // planted bug\nendmodule\n"


async def test_project_refuses_a_run_of_other_files_at_another_commit_naming_both(action: CIAction, repo: Path, caplog):
    started, run_commit = _record(repo), _head(repo)[:12]
    _commit(repo, "fifo.v", PLANTED_BUG)

    assert await _refused(action, repo, caplog, _prompt_ending(started)) == (
        f"Project test-123's run checks other files than this checkout's: it started at commit {run_commit}, and this "
        f"checkout is at commit {_head(repo)[:12]}. If it started from a clean checkout, check out commit {run_commit} "
        f"to report on it; to check this one, {FRESH}."
    )


async def test_project_refuses_a_run_of_other_files_at_the_same_commit(action: CIAction, repo: Path, caplog):
    started = _record(repo)
    (repo / "fifo.v").write_text(PLANTED_BUG)

    assert await _refused(action, repo, caplog, _prompt_ending(started)) == (
        "Project test-123's run checks other files than this checkout's, though both are at commit "
        f"{_head(repo)[:12]}: other uncommitted changes, other files --allow-untracked lets through, another "
        "--directory or --manifest, another folder to run from, or other line-ending or LFS settings can do that. "
        f"Report on that run from the files it started with, or {FRESH} to check these."
    )


async def test_project_counts_an_edit_to_a_manifest_it_uploads_as_other_files(action: CIAction, repo: Path, caplog):
    started, run_commit = _record(repo), _head(repo)[:12]
    _commit(repo, manifest.MANIFEST_NAME, f"# Only a comment more.\n{MANIFEST}")

    assert (await _refused(action, repo, caplog, _prompt_ending(started))).startswith(
        f"Project test-123's run checks other files than this checkout's: it started at commit {run_commit}, and this "
        f"checkout is at commit {_head(repo)[:12]}."
    )


async def test_project_names_the_manifest_when_a_command_names_another_with_other_properties(
    action: CIAction, repo: Path, caplog
):
    (repo / "ci").mkdir()
    _commit(repo, "ci/nightly.toml", MANIFEST.replace("is dropped", "overwrites the oldest entry"))
    started = _record(repo, repo / "ci" / "nightly.toml")

    assert await _refused(action, repo, caplog, _prompt_ending(started)) == (
        f"{repo / manifest.MANIFEST_NAME} doesn't list the properties project test-123's run checks: an id, kind, "
        f"statement or assumption differs. Pass the manifest the run was started with, or {FRESH}."
    )


async def test_project_gives_no_commit_to_check_out_for_a_run_started_before_the_first_commit(
    action: CIAction, repo: Path, caplog
):
    started = dataclasses.replace(_record(repo), commit=None, files="0" * 64)

    assert await _refused(action, repo, caplog, _prompt_ending(started)) == (
        "Project test-123's run checks other files than this checkout's: it started at no commit, and this checkout "
        f"is at commit {_head(repo)[:12]}. To check this checkout, {FRESH}."
    )


async def test_project_checks_the_files_first_and_refuses_before_the_time_budget_is_logged(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    started = _record(repo)
    (repo / "fifo.v").write_text(PLANTED_BUG)
    other = tmp_path / "other.toml"
    other.write_text(f"[check]\nmax_wall_time_seconds = 600\n\n{MANIFEST.replace('is dropped', 'is kept')}")

    refusal = await _refused(action, repo, caplog, _prompt_ending(started), ("--manifest", str(other)))

    assert refusal.startswith("Project test-123's run checks other files than this checkout's")
    assert not [m for m in caplog.messages if m.startswith(("Time budget", "Following the run"))]


async def test_project_refuses_a_manifest_with_other_properties(action: CIAction, repo: Path, tmp_path: Path, caplog):
    started = _record(repo)
    other = tmp_path / "other.toml"
    other.write_text(MANIFEST.replace("is dropped", "overwrites the oldest entry"))

    assert await _refused(action, repo, caplog, _prompt_ending(started), ("--manifest", str(other))) == (
        f"{other} doesn't list the properties project test-123's run checks: an id, kind, statement or assumption "
        f"differs. Pass the manifest the run was started with, or {FRESH}."
    )


GOING = " That run hasn't ended: if a fresh run replaces it, stop it first with `aristotle cancel test-123`."


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.IN_PROGRESS])
async def test_project_says_how_to_stop_a_refused_run_that_has_not_ended(
    action: CIAction, repo: Path, caplog, status: TaskStatus
):
    started = _record(repo)
    (repo / "fifo.v").write_text(PLANTED_BUG)

    assert (await _refused(action, repo, caplog, _prompt_ending(started), status=status)).endswith(
        f"Report on that run from the files it started with, or {FRESH} to check these.{GOING}"
    )


async def test_project_says_how_to_stop_a_run_at_another_commit_that_has_not_ended(
    action: CIAction, repo: Path, caplog
):
    started = _record(repo)
    _commit(repo, "fifo.v", PLANTED_BUG)

    refusal = await _refused(action, repo, caplog, _prompt_ending(started), status=TaskStatus.IN_PROGRESS)

    assert refusal.endswith(f"to check this one, {FRESH}.{GOING}")


async def test_project_says_how_to_stop_a_run_of_other_properties_that_has_not_ended(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    started = _record(repo)
    other = tmp_path / "other.toml"
    other.write_text(MANIFEST.replace("is dropped", "overwrites the oldest entry"))

    refusal = await _refused(
        action, repo, caplog, _prompt_ending(started), ("--manifest", str(other)), status=TaskStatus.IN_PROGRESS
    )

    assert refusal.endswith(f"Pass the manifest the run was started with, or {FRESH}.{GOING}")


async def test_project_suggests_no_cancel_for_a_refused_run_of_someone_elses_that_has_not_ended(
    action: CIAction, repo: Path, caplog
):
    # Only its owner can cancel it.
    started = _record(repo)
    (repo / "fifo.v").write_text(PLANTED_BUG)
    teammates = _project().model_copy(update={"read_only": True})

    refusal = await _refused(
        action, repo, caplog, _prompt_ending(started), status=TaskStatus.IN_PROGRESS, project=teammates
    )

    assert refusal.endswith(f"Report on that run from the files it started with, or {FRESH} to check these.")


@pytest.mark.parametrize(("prompt", "tasks"), [(None, 2), ("Prove that the FIFO never overflows.", 1)])
async def test_project_suggests_no_cancel_for_a_run_ci_may_not_have_started(
    action: CIAction, repo: Path, caplog, prompt: str | None, tasks: int
):
    # A follow-up, or a project `aristotle ci` didn't start, can be someone else's work going on.
    refusal = await _refused(action, repo, caplog, prompt, tasks=tasks, status=TaskStatus.IN_PROGRESS)

    assert refusal.endswith(f"To check this checkout, {FRESH}.")


async def test_a_refusal_of_the_run_aristotle_project_names_says_to_unset_it_for_a_fresh_run(
    repo: Path, monkeypatch, caplog
):
    # Plain `aristotle ci` would follow the same project again.
    monkeypatch.setenv("ARISTOTLE_PROJECT", "1a2b")
    action = _action()
    started = _record(repo)
    (repo / "fifo.v").write_text(PLANTED_BUG)
    fetch_prompt = AsyncMock(return_value=_prompt_ending(started))

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(
            Project, "get_tasks", AsyncMock(return_value=([Mock(spec=AgentTask, status=TaskStatus.COMPLETE)], None))
        ),
        patch("aristotlelib.cli.command.ci.runner.fetch_prompt", fetch_prompt),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        run = await _run(action, ["--directory", str(repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].endswith(
        "Report on that run from the files it started with, or unset ARISTOTLE_PROJECT and start a fresh run with "
        "plain `aristotle ci` to check these."
    )


def _uncommitted(repo: Path) -> None:
    (repo / "fifo.v").write_text(PLANTED_BUG)


def _same_tree_new_commit(repo: Path) -> None:
    git(repo, "commit", "-q", "--allow-empty", "-m", "a merge commit with the same tree, as Jenkins makes per build")


def _not_uploaded(repo: Path) -> None:
    _commit(repo, ".env", "SECRET=v1\n")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (_uncommitted, None),
        (None, _same_tree_new_commit),
        (_not_uploaded, lambda repo: (repo / ".env").write_text("SECRET=v2\n")),
    ],
    ids=[
        "from the same uncommitted changes",
        "at another commit with the same files",
        "after a change it doesn't upload",
    ],
)
async def test_project_reports_a_run_of_the_files_this_checkout_would_upload(
    action: CIAction, repo: Path, before, after
):
    if before is not None:
        before(repo)
    started = _record(repo)
    if after is not None:
        after(repo)

    (run, _) = await _follow(
        action,
        ["--directory", str(repo), "--no-junit"],
        prompt=_prompt_ending(started),
        declarations=[_declaration(i) for i in IDS],
    )

    assert run.code == EXIT_SUCCESS


async def test_project_reports_a_run_whose_manifest_differs_only_in_order_comments_and_budget(
    action: CIAction, repo: Path, tmp_path: Path
):
    started = _record(repo)
    reordered = tmp_path / "reordered.toml"
    write, read = MANIFEST.split("\n\n")
    reordered.write_text(f"# The same properties.\n[check]\nmax_wall_time_seconds = 600\n\n{read}\n{write}\n")

    (run, _) = await _follow(
        action,
        ["--directory", str(repo), "--no-junit", "--manifest", str(reordered)],
        prompt=_prompt_ending(started),
        declarations=[_declaration(i) for i in IDS],
    )

    assert run.code == EXIT_SUCCESS


async def test_project_reports_a_run_whose_recorded_expectations_differ_from_the_manifests(
    action: CIAction, repo: Path, tmp_path: Path
):
    started = _record(repo)
    expected = tmp_path / "expected.toml"
    write = 'property = "A write to a full FIFO is dropped."\n'
    expected.write_text(MANIFEST.replace(write, f'{write}expect = "refuted"\n'))

    (run, _) = await _follow(
        action,
        ["--directory", str(repo), "--no-junit", "--manifest", str(expected)],
        prompt=_prompt_ending(started),
        declarations=[_declaration(i) for i in IDS],
    )

    run.wait.assert_awaited_once()


async def test_project_takes_the_runs_time_budget_and_on_timeout(action: CIAction, repo: Path):
    _commit(repo, manifest.MANIFEST_NAME, f"[check]\nmax_wall_time_seconds = 600\n\n{MANIFEST}")

    (run, _) = await _follow(_action(), ["--directory", str(repo), "--no-junit", "--on-timeout", "leave"])

    assert run.wait.await_args.kwargs["timeout_seconds"] == pytest.approx(600, abs=5)
    assert run.wait.await_args.kwargs["cancel_on_timeout"] is False


async def test_project_left_going_again_says_how_to_report_on_it_later(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, _) = await _follow(
            action,
            ["--directory", str(repo), "--no-junit", "--timeout", "9", "--on-timeout", "leave"],
            declarations=[_declaration(i) for i in IDS],
            final_status=None,
        )

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages[-1].startswith(
        "The run goes on, as --on-timeout leave is set.\n"
        "Report on it later by running the same command with --project test-123.\n"
    )


async def test_project_warns_of_nothing_left_out_of_an_upload_it_does_not_make(action: CIAction, repo: Path, caplog):
    _commit(repo, "notes.v", "module notes;\nendmodule\n")
    (repo / ".gitignore").write_text("notes.v\n")
    (repo / "aristotle.f").write_text("fifo.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _follow(action, ["--directory", str(repo), "--no-junit"], declarations=[_declaration(i) for i in IDS])

    assert "Not uploading" not in caplog.text
    assert "Verilog filelist" not in caplog.text
    assert "isn't tracked by git" not in caplog.text


async def test_project_refuses_a_dry_run(action: CIAction, repo: Path, capsys):
    with pytest.raises(SystemExit) as exited:
        await _follow(action, ["--directory", str(repo), "--dry-run"])

    assert exited.value.code == EXIT_USAGE_ERROR
    assert capsys.readouterr().err.endswith(
        "error: --dry-run starts no run, and --project reports on a run already started.\n"
    )


@pytest.mark.parametrize(
    "environment",
    [{}, {"GITHUB_ACTIONS": "true", "GITHUB_ACTION_REPOSITORY": "harmonic-ai/aristotle"}],
    ids=["anywhere", "in the GitHub Action, as its hint says"],
)
async def test_project_is_read_from_aristotle_project(repo: Path, monkeypatch, caplog, environment: dict[str, str]):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ARISTOTLE_PROJECT", "1a2b")
    action = _action()

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", None))) as resolve,
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(
            Project, "get_tasks", AsyncMock(return_value=([Mock(spec=AgentTask, status=TaskStatus.IN_PROGRESS)], None))
        ),
        patch(
            "aristotlelib.cli.command.ci.runner.fetch_prompt", AsyncMock(side_effect=lambda _: _started_here(action))
        ),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        run = await _run(
            action, ["--directory", str(repo), "--no-junit"], declarations=[_declaration("write_when_full")]
        )

    resolve.assert_awaited_once_with("1a2b")
    run.submit.assert_not_awaited()
    assert run.wait.await_args.kwargs["cancel_on_timeout"] is False
    assert "Reporting on the run ARISTOTLE_PROJECT names: 1a2b" in caplog.messages


async def test_project_follows_the_run_of_the_project_its_lookup_listed_without_fetching_it_again(
    action: CIAction, repo: Path
):
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", _project()))) as resolve,
        patch.object(Project, "from_id", AsyncMock(return_value=_project())) as from_id,
        patch.object(
            Project, "get_tasks", AsyncMock(return_value=([Mock(spec=AgentTask, status=TaskStatus.COMPLETE)], None))
        ),
        patch(
            "aristotlelib.cli.command.ci.runner.fetch_prompt", AsyncMock(side_effect=lambda _: _started_here(action))
        ),
    ):
        run = await _run(
            action,
            ["--directory", str(repo), "--project", "FIFO run", "--no-junit"],
            declarations=[_declaration("write_when_full")],
        )

    resolve.assert_awaited_once_with("FIFO run")
    from_id.assert_not_awaited()
    run.submit.assert_not_awaited()
    assert run.wait.await_args.args[0].project_id == "test-123"


def test_project_wins_over_aristotle_project(monkeypatch, caplog, capsys):
    monkeypatch.setenv("ARISTOTLE_PROJECT", "1a2b")
    action = _action()
    args = action.parser.parse_args(["--project", "9z9z", "--dry-run"])

    with caplog.at_level(logging.INFO, logger="aristotle"), pytest.raises(SystemExit):
        action.preflight(args)

    err = capsys.readouterr().err
    assert args.project == "9z9z"
    assert "ARISTOTLE_PROJECT" not in caplog.text + err
    assert err.endswith("error: --dry-run starts no run, and --project reports on a run already started.\n")


async def test_a_dry_run_with_aristotle_project_set_names_the_variable(repo: Path, monkeypatch, capsys):
    monkeypatch.setenv("ARISTOTLE_PROJECT", "1a2b")

    with pytest.raises(SystemExit) as exited:
        await _run(_action(), ["--directory", str(repo), "--dry-run"])

    assert exited.value.code == EXIT_USAGE_ERROR
    assert capsys.readouterr().err.endswith(
        "error: --dry-run starts no run, and ARISTOTLE_PROJECT reports on a run already started.\n"
    )


def test_an_empty_aristotle_project_is_unset(monkeypatch):
    monkeypatch.setenv("ARISTOTLE_PROJECT", "")

    assert _action().parser.parse_args([]).project is None


async def test_project_ignores_a_name_given_for_the_run_it_follows(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, _) = await _follow(
            action,
            ["--directory", str(repo), "--no-junit", "--name", "fifo"],
            declarations=[_declaration(i) for i in IDS],
        )

    assert run.code == EXIT_SUCCESS
    assert "--name names the project a new run creates, so --project ignores it." in caplog.messages


@pytest.mark.parametrize(
    ("argv", "environment", "cancel"),
    [
        ([], {}, False),
        ([], {"ARISTOTLE_ON_TIMEOUT": ""}, False),
        (["--on-timeout", "cancel"], {}, True),
        ([], {"ARISTOTLE_ON_TIMEOUT": "cancel"}, True),
    ],
    ids=["by default", "the Action's empty on-timeout", "given cancel", "cancel from the environment"],
)
async def test_project_leaves_the_run_going_unless_told_to_cancel_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, argv: list[str], environment: dict[str, str], cancel: bool
):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    (run, _) = await _follow(_action(), ["--directory", str(repo), "--no-junit", *argv])

    assert run.wait.await_args.kwargs["cancel_on_timeout"] is cancel


async def test_project_says_it_left_the_run_going_by_default(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _follow(action, ["--directory", str(repo), "--no-junit"], final_status=None)

    assert caplog.messages[-1].startswith("The run goes on, as --project leaves it going.\n")
    assert caplog.messages[-1].endswith("Cancel it with: aristotle cancel test-123")


async def test_project_left_going_names_no_cancel_for_someone_elses_run(action: CIAction, repo: Path, caplog):
    # Only its owner can cancel it.
    teammates = _project().model_copy(update={"read_only": True})

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _follow(action, ["--directory", str(repo), "--no-junit"], final_status=None, project=teammates)

    assert caplog.messages[-1].startswith("The run goes on, as --project leaves it going.\n")
    assert caplog.messages[-1].endswith("Follow it with: aristotle show test-123")


@pytest.mark.parametrize(("argv", "hinted"), [([], True), (["--on-timeout", "cancel"], False)])
async def test_an_interrupted_project_says_how_to_report_on_the_run_unless_it_cancels_it(
    action: CIAction, repo: Path, caplog, argv: list[str], hinted: bool
):
    args = action.parser.parse_args(["--directory", str(repo), "--no-junit", "--project", "1a2b", *argv])

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(
            Project, "get_tasks", AsyncMock(return_value=([Mock(spec=AgentTask, status=TaskStatus.IN_PROGRESS)], None))
        ),
        patch(
            "aristotlelib.cli.command.ci.runner.fetch_prompt", AsyncMock(side_effect=lambda _: _started_here(action))
        ),
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock(side_effect=KeyboardInterrupt)),
        caplog.at_level(logging.INFO, logger="aristotle"),
        pytest.raises(KeyboardInterrupt),
    ):
        assert action.preflight(args) is None
        await action.run_action(args)

    hint = "Report on it later by running the same command with --project test-123."
    assert (hint in caplog.messages) is hinted


async def test_project_ignores_a_name_from_the_environment(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARISTOTLE_NAME", "fifo")

    (run, _) = await _follow(
        _action(), ["--directory", str(repo), "--no-junit"], declarations=[_declaration(i) for i in IDS]
    )

    assert run.code == EXIT_SUCCESS


def test_project_that_is_not_found_exits_4(action: CIAction, repo: Path, caplog):
    args = action.parser.parse_args(["--directory", str(repo), "--project", "1a2b"], argparse.Namespace(api_key=None))
    missing = AristotleNotFoundError("project", "1a2b")

    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch.object(Project, "_resolve", AsyncMock(side_effect=missing)),
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock()) as wait,
    ):
        code = action.run(args)

    assert code == EXIT_NOT_FOUND
    assert caplog.messages[-1] == str(missing)
    wait.assert_not_awaited()


@pytest.mark.parametrize(
    ("on_timeout", "final_status"),
    [
        ("cancel", None),
        ("cancel", TaskStatus.QUEUED),
        ("leave", TaskStatus.OUT_OF_BUDGET),
        ("leave", TaskStatus.COMPLETE),
    ],
    ids=["cancelled when cut short", "cancelled when never started", "out of budget", "finished"],
)
async def test_a_run_that_is_not_left_going_says_nothing_of_following_it(
    action: CIAction, repo: Path, caplog, on_timeout: str, final_status: TaskStatus | None
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _run(
            action, ["--directory", str(repo), "--no-junit", "--on-timeout", on_timeout], [], final_status=final_status
        )

    assert "Follow it with" not in caplog.text


@pytest.mark.parametrize("fail_on", [[], ["--fail-on", "never"]], ids=["failure", "never"])
async def test_a_run_still_queued_when_the_budget_ran_out_says_it_never_started_and_is_rate_limited(
    action: CIAction, repo: Path, tmp_path: Path, caplog, fail_on: list[str]
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), *fail_on], [], final_status=TaskStatus.QUEUED)

    assert run.code == EXIT_RATE_LIMITED
    assert "--fail-on never is set" not in caplog.text
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert errors[0] == (
        "Nothing was verified. The run never started: it was still queued, behind your other runs in progress or "
        "waiting for capacity, when the time budget ran out. Waiting for a free slot counts toward --timeout. Raise "
        "it, or, if your other runs in progress held the run up, cancel one you don't need, or run CI as a dedicated "
        "account with its own key."
    )
    assert not any("registered no property" in e or "Likely causes" in e for e in errors)
    cases = _testcases(tmp_path / DEFAULT_JUNIT_PATH)
    assert cases["write_when_full"].find("skipped").get("message").startswith("The run never started")


async def test_no_run_slot_within_the_budget_exits_rate_limited_without_a_report(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    args = action.parser.parse_args(["--directory", str(repo)])
    timeout = runner.SlotTimeoutError("No run slot freed up.")

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=timeout)),
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock()) as wait,
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        code = await action.run_action(args)

    assert code == EXIT_RATE_LIMITED
    assert caplog.messages[-2:] == [
        "No run slot freed up.",
        "Waiting for a free slot counts toward --timeout. Cancel a project in progress, raise --timeout, or run CI "
        "as a dedicated account with its own key.",
    ]
    assert not (tmp_path / DEFAULT_JUNIT_PATH).exists()
    wait.assert_not_awaited()


@pytest.mark.parametrize(("timeout", "resubmit_by"), [("60", 45 * 60), ("2", 60)], ids=["a quarter", "a minute"])
async def test_a_run_submitted_after_a_slot_wait_keeps_a_quarter_of_the_budget(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, timeout: str, resubmit_by: float
):
    monkeypatch.setattr("aristotlelib.cli.command.ci.time.monotonic", lambda: 0.0)

    run = await _run(action, ["--directory", str(repo), "--timeout", timeout])

    assert run.submit.await_args.kwargs["resubmit_by"] == resubmit_by


async def test_waiting_for_a_slot_comes_out_of_the_runs_budget(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    clock = [0.0]
    monkeypatch.setattr("aristotlelib.cli.command.ci.time.monotonic", lambda: clock[0])

    async def submit(*_args, **_kwargs):
        clock[0] += 25 * 60
        return _project()

    args = action.parser.parse_args(["--directory", str(repo)])
    with (
        patch("aristotlelib.cli.command.ci.runner.submit", side_effect=submit),
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock(return_value=None)) as wait,
        patch.object(Project, "get_declarations", AsyncMock(return_value=[])),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        await action.run_action(args)

    assert wait.await_args.kwargs["timeout_seconds"] == 35 * 60
    assert "35 min of the time budget is left for the run." in caplog.text


@pytest.mark.parametrize(
    "reporter",
    [
        "aristotlelib.cli.command.ci.console.report",
        "aristotlelib.cli.command.ci.junit.write",
        "aristotlelib.cli.command.ci.github.report",
        "aristotlelib.cli.command.ci.github.write_output",
    ],
)
@pytest.mark.parametrize(("fail_on", "expected"), [("never", EXIT_SUCCESS), ("failure", EXIT_VERIFICATION_FAILED)])
async def test_a_reporter_that_raises_does_not_change_the_exit_code(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    reporter: str,
    fail_on: str,
    expected: int,
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github_output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))

    with patch(reporter, side_effect=ValueError("broken reporter")), caplog.at_level(logging.WARNING):
        run = await _run(
            action,
            ["--directory", str(repo), "--fail-on", fail_on],
            [
                _declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
                _declaration("read_when_empty"),
            ],
        )

    assert run.code == expected
    assert "broken reporter" in caplog.text


@pytest.mark.parametrize("no_junit", [False, True], ids=["--junit", "--no-junit"])
async def test_the_junit_path_is_a_github_step_output_when_a_report_is_written(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_junit: bool
):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    report = tmp_path / "reports" / "out.xml"

    await _run(
        action,
        ["--directory", str(repo), "--junit", str(report), *(["--no-junit"] if no_junit else [])],
        [_declaration(i) for i in IDS],
    )

    assert report.exists() != no_junit
    assert (output.read_text() if output.exists() else None) == (None if no_junit else f"junit={report}\n")


def _commit_link(repo: Path, name: str, target: Path) -> None:
    """Commit a symbolic link at ``name`` in ``repo`` to ``target``, as a pull request can."""
    (repo / name).symlink_to(target, target_is_directory=target.is_dir())
    git(repo, "add", name)
    git(repo, "commit", "-qm", f"link {name}")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_link_a_checkout_commits_at_the_junit_path_is_replaced_by_the_report_and_the_exit_code_stands(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    target = tmp_path / "config.xml"
    target.write_text("<hudson/>\n")
    _commit_link(repo, "aristotle-results.xml", target)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.WARNING):
        run = await _run(action, ["--directory", str(repo)], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert target.read_text() == "<hudson/>\n"
    assert not (repo / "aristotle-results.xml").is_symlink() and set(_testcases(repo / "aristotle-results.xml")) == set(
        IDS
    )
    assert output.read_text() == "junit=aristotle-results.xml\n"
    assert (
        "Replaced the symbolic link at aristotle-results.xml with the report, rather than write through it."
        in caplog.messages
    )


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("variables", "argv"),
    [
        ({"GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": "{repo}"}, ["--directory", "."]),
        ({"JENKINS_URL": "http://jenkins.invalid/", "WORKSPACE": "{repo}"}, ["--directory", "."]),
        ({"CIRCLECI": "true"}, []),
    ],
    ids=["GitHub working-directory", "Jenkins dir()", "CircleCI working_directory"],
)
@pytest.mark.parametrize("linked", ["report", "folder"])
async def test_from_a_subproject_folder_a_link_at_the_checkouts_top_is_not_written_through(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    variables: dict[str, str],
    argv: list[str],
    linked: str,
):
    (repo / "hw").mkdir()
    git(repo, "mv", "fifo.v", manifest.MANIFEST_NAME, "hw")
    git(repo, "commit", "-qm", "subproject")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "config.xml").write_text("<hudson/>\n")
    if linked == "report":
        _commit_link(repo, "aristotle-results.xml", outside / "config.xml")
    else:
        _commit_link(repo, "test-results", outside)
    for name, value in variables.items():
        monkeypatch.setenv(name, value.format(repo=repo))
    monkeypatch.chdir(repo / "hw")
    junit = "../aristotle-results.xml" if linked == "report" else "../test-results/aristotle.xml"

    with caplog.at_level(logging.WARNING):
        run = await _run(action, [*argv, "--junit", junit], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert {p.name: p.read_text() for p in outside.iterdir()} == {"config.xml": "<hudson/>\n"}
    if linked == "report":
        assert set(_testcases(repo / "aristotle-results.xml")) == set(IDS)
    else:
        assert f"Could not write the JUnit report to {junit}: {repo / 'test-results'} is a symbolic link" in caplog.text


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_dotdot_after_a_folder_the_checkout_lacks_hides_no_link_after_it(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    outside = tmp_path / "outside"
    outside.mkdir()
    _commit_link(repo, "reports", outside)
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.WARNING):
        run = await _run(action, ["--junit", f"{repo}/out/../reports/aristotle.xml"], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert os.listdir(outside) == []
    assert not (repo / "out").exists()
    assert not output.exists()
    assert f"{repo / 'reports'} is a symbolic link, which could lead the report out of the checkout." in caplog.text


async def test_a_dotdot_after_a_folder_the_checkout_lacks_still_names_the_report_in_the_step_output(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.chdir(repo)

    run = await _run(action, ["--junit", "build/../aristotle-results.xml"], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert output.read_text() == f"junit={Path('build', '..', 'aristotle-results.xml')}\n"
    assert set(_testcases(repo / "build" / ".." / "aristotle-results.xml")) == set(IDS)


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_from_the_file_systems_root_a_link_outside_the_checkout_still_takes_the_report(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """As /dev/stdout does, from a container with no working directory."""
    real = tmp_path / "real.xml"
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "latest.xml").symlink_to(real)
    monkeypatch.chdir(os.path.abspath(os.sep))

    run = await _run(
        action,
        ["--directory", str(repo), "--junit", str(tmp_path / "shared" / "latest.xml")],
        [_declaration(i) for i in IDS],
    )

    assert run.code == EXIT_SUCCESS
    assert set(_testcases(real)) == set(IDS)


DIRECTORY_LINK = (
    "--directory {directory} is reached through {link}, a link in the checkout, which could lead the run out of it. "
    "Remove the link, or pass --directory a path with no link in the checkout."
)
OUTSIDE_WORKSPACE = (
    "The current folder resolves to {current}, outside the workspace the CI system names, {workspace}: a link in the "
    "checkout may have led the step out of it. Run the step in the workspace, and name the folder to check with "
    "--directory."
)


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("link", "target", "directory", "start"),
    [
        ("hw", "other-job", "hw", "repo"),
        ("hw", "missing", "hw", "repo"),
        ("hw", "repo/hw", "hw", "repo"),
        ("ip", "other-job", "ip/rtl", "repo"),
        ("hw", "other-job", "out/../hw", "repo"),
        ("hw", "other-job", "fifo.v/../hw", "repo"),
        ("hw", "other-job", "repo/hw", "."),
    ],
    ids=[
        "to another folder",
        "dangling",
        "a loop",
        "part-way down",
        "after a missing folder and ..",
        "after a file and ..",
        "from a folder in no repository",
    ],
)
async def test_a_directory_reached_through_a_link_in_the_checkout_exits_2_before_the_manifest_is_read(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    link: str,
    target: str,
    directory: str,
    start: str,
):
    (tmp_path / "other-job" / "rtl").mkdir(parents=True)
    (tmp_path / "other-job" / "rtl" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_link(repo, link, tmp_path / target)
    monkeypatch.chdir(tmp_path / start)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", directory])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == DIRECTORY_LINK.format(directory=Path(directory), link=repo.resolve() / link)
    assert "Checking" not in caplog.text


@pytest.mark.parametrize("directory", ["fifo", "out/../fifo"])
async def test_a_directory_with_no_link_in_the_checkout_runs(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, directory: str
):
    (repo / "fifo").mkdir()
    (repo / "fifo" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    monkeypatch.chdir(repo)

    assert action.preflight(action.parser.parse_args(["--directory", directory])) is None
    assert action._root == (repo / "fifo").resolve()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("start", "outer"),
    [("repo", False), (".", False), ("repo", True)],
    ids=["from the checkout", "from the folder above it", "in a repository above it"],
)
async def test_a_checkout_reached_through_a_link_above_its_top_runs(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, outer: bool
):
    if outer:
        git(tmp_path, "init", "-q")
    (tmp_path / "mnt").symlink_to(repo, target_is_directory=True)
    monkeypatch.chdir(tmp_path / start)

    assert action.preflight(action.parser.parse_args(["--directory", str(tmp_path / "mnt")])) is None
    assert action._root == repo.resolve()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_repository_above_a_git_ceiling_is_not_the_checkout(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """As git, which finds the current folder in no repository."""
    git(tmp_path, "init", "-q")
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "mnt").symlink_to(repo, target_is_directory=True)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    monkeypatch.chdir(tmp_path / "ws")

    assert action.preflight(action.parser.parse_args(["--directory", str(tmp_path / "ws" / "mnt")])) is None
    assert action._root == repo.resolve()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("directory", ["../hw", "{repo}/hw"], ids=["relative", "absolute"])
async def test_from_a_mount_point_in_the_checkout_a_directory_reached_through_a_link_in_it_exits_2(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, directory: str
):
    """git stops at the mount point and finds no repository, but the link is still in the checkout."""
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_link(repo, "hw", tmp_path / "other-job")
    mount = repo.resolve() / "build"
    mount.mkdir()
    monkeypatch.setattr(local_file_utils, "_device", lambda folder: int(mount in (folder, *folder.parents)))
    monkeypatch.chdir(mount)
    directory = directory.format(repo=repo.resolve())

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", directory])) == EXIT_USAGE_ERROR

    assert caplog.messages == [DIRECTORY_LINK.format(directory=Path(directory), link=repo.resolve() / "hw")]


@pytest.mark.parametrize(
    ("system", "workspace"),
    [
        ("GITHUB_ACTIONS", "GITHUB_WORKSPACE"),
        ("GITLAB_CI", "CI_PROJECT_DIR"),
        ("JENKINS_URL", "WORKSPACE"),
        ("BUILDKITE", "BUILDKITE_BUILD_CHECKOUT_PATH"),
    ],
)
@pytest.mark.parametrize("value", ["true", "false"])
async def test_in_ci_a_current_folder_outside_the_workspace_exits_2_naming_both(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    system: str,
    workspace: str,
    value: str,
):
    """As where Jenkins's dir() enters a folder the checkout links to; a flag set to false turns off the CI system's
    reports, not this guard, as the step still runs on its runner."""
    other = tmp_path / "other-job"
    other.mkdir()
    (other / manifest.MANIFEST_NAME).write_text(MANIFEST)
    monkeypatch.setenv(system, value)
    monkeypatch.setenv(workspace, str(repo))
    monkeypatch.chdir(other)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", "."])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == OUTSIDE_WORKSPACE.format(current=other.resolve(), workspace=repo.resolve())
    assert "Checking" not in caplog.text


async def test_in_ci_a_current_folder_in_the_workspace_runs(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch
):
    (repo / "rtl").mkdir()
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))
    monkeypatch.chdir(repo / "rtl")

    assert action.preflight(action.parser.parse_args([])) is None
    assert action._root == repo.resolve()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_in_ci_a_workspace_named_through_a_link_runs_from_inside_it(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "mnt").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path / "mnt" / "repo"))
    monkeypatch.chdir(repo)

    assert action.preflight(action.parser.parse_args([])) is None
    assert action._root == repo.resolve()


async def test_in_ci_a_workspace_named_in_another_case_runs_on_a_disk_that_ignores_case(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if not (tmp_path / "REPO").is_dir():
        pytest.skip("needs a case-insensitive disk")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path / "REPO"))
    monkeypatch.chdir(repo)

    assert action.preflight(action.parser.parse_args([])) is None


async def test_in_ci_a_workspace_that_is_no_folder_here_is_a_warning(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """As in a container that mounts the checkout elsewhere."""
    named = tmp_path / "builds" / "pipeline"
    monkeypatch.setenv("BUILDKITE", "true")
    monkeypatch.setenv("BUILDKITE_BUILD_CHECKOUT_PATH", str(named))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", "."])) is None

    assert caplog.messages == [
        f"The current folder resolves to {repo.resolve()}, outside the workspace the CI system names, "
        f"{named.resolve()}. That isn't a folder here, as in a container that mounts the checkout elsewhere, so the "
        "step goes on."
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
async def test_a_directory_reached_through_a_junction_in_the_checkout_exits_2(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    import _winapi

    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _winapi.CreateJunction(str(tmp_path / "other-job"), str(repo / "hw"))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", "hw"])) == EXIT_USAGE_ERROR

    assert caplog.messages == [DIRECTORY_LINK.format(directory="hw", link=Path.cwd() / "hw")]


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
async def test_a_checkout_entered_through_a_junction_above_its_top_runs(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Windows keeps the junction in the current folder's path."""
    import _winapi

    _winapi.CreateJunction(str(repo), str(tmp_path / "mnt"))
    monkeypatch.chdir(tmp_path / "mnt")

    assert action.preflight(action.parser.parse_args(["--directory", "."])) is None
    assert action._root == repo.resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
async def test_a_dot_dot_after_a_junction_outside_the_checkout_is_taken_as_text(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """As Path.resolve() takes it on Windows, where the folder before ``..`` drops out unfollowed."""
    import _winapi

    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _winapi.CreateJunction(str(tmp_path / "other-job"), str(repo / "hw"))
    (tmp_path / "elsewhere" / "b").mkdir(parents=True)
    _winapi.CreateJunction(str(tmp_path / "elsewhere" / "b"), str(tmp_path / "b"))
    monkeypatch.chdir(tmp_path / "b")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", "..\\repo\\hw"])) == EXIT_USAGE_ERROR

    assert caplog.messages == [
        DIRECTORY_LINK.format(directory=Path("..\\repo\\hw"), link=Path.cwd().parent / "repo" / "hw")
    ]


def _manifest_link_error(path: object, target: object, leads: str, via: object = None, own: bool | None = None) -> str:
    """The error for the manifest at ``path`` read through the link ``via``, else the one at ``path``, to ``target``;
    ``own`` when the manifest's path ends at that link, as it does unless ``via`` names another."""
    reached = "" if via is None else f"reached through {via}, "
    if own is None:
        own = via is None
    if leads != "out of it":
        fix = "Fix the link, or commit the manifest in its place." if own else "Fix the link."
    elif own:
        fix = "Commit the manifest in place of the link, or pass --manifest the path of the file it leads to."
    else:
        fix = "Fix the link, or pass --manifest the manifest's path outside the checkout."
    return f"{path} is {reached}a link in the checkout to {target}, which leads {leads}. {fix}"


def _commit_links(repo: Path, links: dict[str, str]) -> None:
    """Commit a symbolic link at each name in ``repo`` to its target, as written, in place of what is there."""
    for name, target in links.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).unlink(missing_ok=True)
        (repo / name).symlink_to(target)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "links")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("links", "argv", "path", "via", "leads"),
    [
        ({"aristotle.toml": "{other}/aristotle.toml"}, [], "{repo}/aristotle.toml", None, "out of it"),
        ({"aristotle.toml": "../other-job/aristotle.toml"}, [], "{repo}/aristotle.toml", None, "out of it"),
        ({"hw": "{other}"}, ["--manifest", "hw/aristotle.toml"], "hw/aristotle.toml", "hw", "out of it"),
        ({"hw": "{other}/rtl"}, ["--manifest", "hw/../aristotle.toml"], "hw/../aristotle.toml", "hw", "out of it"),
        (
            {"aristotle.toml": "hw/next.toml", "hw/next.toml": "{other}/aristotle.toml"},
            [],
            "{repo}/aristotle.toml",
            "hw/next.toml",
            "out of it",
        ),
        ({"aristotle.toml": "{other}/missing.toml"}, [], "{repo}/aristotle.toml", None, "out of it"),
        ({"aristotle.toml": "missing.toml"}, [], "{repo}/aristotle.toml", None, "nowhere"),
        ({"hw": "missing"}, ["--manifest", "hw/aristotle.toml"], "hw/aristotle.toml", "hw", "nowhere"),
        ({"aristotle.toml": "missing/../fifo.v"}, [], "{repo}/aristotle.toml", None, "nowhere"),
        ({"aristotle.toml": "aristotle.toml"}, [], "{repo}/aristotle.toml", None, "nowhere"),
        (
            {"f": "fifo.v"},
            ["--manifest", "f/aristotle.toml"],
            "f/aristotle.toml",
            "f",
            "to a file, where the path needs a folder",
        ),
        ({"hw/up": "..", "aristotle.toml": "hw/up/../.."}, [], "{repo}/aristotle.toml", None, "out of it"),
        ({"hw": ".."}, ["--manifest", "hw/aristotle.toml"], "hw/aristotle.toml", "hw", "out of it"),
        ({"hw": "/"}, ["--manifest", "hw/aristotle.toml"], "hw/aristotle.toml", "hw", "out of it"),
        (
            {"hw/x": "../..", "aristotle.toml": "hw/x/aristotle.toml"},
            [],
            "{repo}/aristotle.toml",
            "hw/x",
            "out of it",
        ),
        (
            {"up": "..", "hw/y": "{other}"},
            ["--manifest", "up/repo/hw/y/aristotle.toml"],
            "up/repo/hw/y/aristotle.toml",
            "hw/y",
            "out of it",
        ),
        (
            {"up": "..", "hw/up3": "../.."},
            ["--manifest", "up/repo/hw/up3/aristotle.toml"],
            "up/repo/hw/up3/aristotle.toml",
            "hw/up3",
            "out of it",
        ),
        (
            {
                "hw/x": "../..",
                "hw/common2/aristotle.toml": "{other}/aristotle.toml",
                "chain.toml": "hw/x/repo/hw/common2/aristotle.toml",
            },
            ["--manifest", "chain.toml"],
            "chain.toml",
            "hw/common2/aristotle.toml",
            "out of it",
        ),
        (
            {"a": "up/repo", "up": "..", "hw/y": "{other}"},
            ["--manifest", "a/hw/y/aristotle.toml"],
            "a/hw/y/aristotle.toml",
            "hw/y",
            "out of it",
        ),
    ],
    ids=[
        "to another folder",
        "relative",
        "a folder on the way",
        "before a ..",
        "through another link",
        "out of it to nothing",
        "dangling",
        "a dangling folder on the way",
        "a .. after a folder it lacks",
        "a loop",
        "a file used as a folder",
        "a .. of its own after a link that stays in",
        "a folder link to the folder above the checkout",
        "a folder link to the root",
        "through another link that climbs out",
        "back in by name, then out through another link",
        "back in by name, then up through another link",
        "back in by name in a chain, then out through another link",
        "back in where a link's target ends, then out through another link",
    ],
)
async def test_a_manifest_link_in_the_checkout_that_leads_out_of_it_or_nowhere_exits_2_before_it_is_read(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    links: dict[str, str],
    argv: list[str],
    path: str,
    via: str | None,
    leads: str,
):
    other = tmp_path / "other-job"
    (other / "rtl").mkdir(parents=True)
    (other / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_links(repo, {name: target.format(other=other) for name, target in links.items()})
    monkeypatch.chdir(repo)
    link = repo.resolve() / (via or "aristotle.toml")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(argv)) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(
        Path(path.format(repo=repo.resolve())), os.readlink(link), leads, link if via else None
    )
    assert "Checking" not in caplog.text


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("value", NEVER_READ.values(), ids=NEVER_READ.keys())
async def test_a_manifest_link_to_a_path_that_never_read_refuses_is_refused_unread(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog, value: str
):
    """On a Windows runner, a lookup would reach the computer it names."""
    _commit_links(repo, {manifest.MANIFEST_NAME: value})
    monkeypatch.chdir(repo)
    no_lookup_of(UNREACHABLE_HOST)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(
        repo.resolve() / manifest.MANIFEST_NAME, Path(value), "out of it"
    )


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("there", [False, True], ids=["missing", "there"])
async def test_a_manifest_link_through_a_folder_outside_the_checkout_is_refused_there_or_not(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, there: bool
):
    """Even where it would lead back in, so that what happens says nothing of what is outside the checkout."""
    if there:
        (tmp_path / "probe").mkdir()
    (repo / "hw").mkdir()
    (repo / "hw" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    target = f"{tmp_path}/probe/../repo/hw/aristotle.toml"
    _commit_links(repo, {manifest.MANIFEST_NAME: target})
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, target, "out of it")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_manifest_link_into_the_checkout_through_a_link_outside_it_is_refused_before_anything_looks_there(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog
):
    """It leads into the checkout, but the walk judges a target by its names, and ``mnt`` is neither in the checkout nor
    above it."""
    (repo / "hw").mkdir()
    (repo / "hw" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (tmp_path / "mnt").symlink_to(repo.resolve(), target_is_directory=True)
    target = f"{tmp_path}/mnt/hw/aristotle.toml"
    _commit_links(repo, {manifest.MANIFEST_NAME: target})
    monkeypatch.chdir(repo)
    no_lookup_of(str(tmp_path / "mnt"))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, target, "out of it")


async def test_a_manifest_link_back_into_the_checkout_by_its_name_in_another_case_is_refused(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog
):
    """Where a folder is case-sensitive, as on Linux or in one WSL makes on Windows, that name is another folder beside
    the checkout, such as another job's, so it is refused before anything looks there, wherever it leads here."""
    other = repo.with_name(repo.name.upper())
    (repo / "common").mkdir()
    (repo / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    target = os.path.join(os.pardir, other.name, "common", manifest.MANIFEST_NAME)
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.chdir(repo)
    no_lookup_of(str(other))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, target, "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
async def test_in_ci_on_windows_a_manifest_link_through_a_junction_naming_its_folder_in_another_case_is_followed(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """As a link a build step writes with $WORKSPACE, where the CI system names the checkout through a junction whose
    target spells its folder in another case than the disk does: the walk spells the checkout as it follows that."""
    import _winapi

    (repo / "hw" / "common").mkdir(parents=True)
    (repo / "hw" / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _winapi.CreateJunction(str(tmp_path).upper(), str(tmp_path / "J"))
    target = tmp_path / "J" / repo.name / "hw" / "common" / manifest.MANIFEST_NAME
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.setenv("JENKINS_URL", "http://jenkins.invalid/")
    monkeypatch.setenv("WORKSPACE", str(tmp_path / "J" / repo.name))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", "."])) is None

    assert f"Checking 2 properties from {repo.resolve() / manifest.MANIFEST_NAME}:" in caplog.messages


VOLUME = "\\\\?\\Volume{6c0a5b1e-1d2c-4e3f-8a9b-0c1d2e3f4a5b}\\"
"""A volume's root as Windows names it, as a volume mounted at a folder is a link to."""


@pytest.mark.parametrize(
    ("path", "anchor", "names"),
    [
        (f"{VOLUME}job\\x", VOLUME, ["job", "x"]),
        (VOLUME, VOLUME, []),
        ("\\\\?\\C:\\job", "\\\\?\\C:\\", ["job"]),
        ("\\\\?\\UNC\\host\\share\\x", "\\\\?\\UNC\\host\\share\\", ["x"]),
        ("\\\\?\\unc\\host\\share\\x", "\\\\?\\unc\\host\\share\\", ["x"]),
        ("C:\\job\\x", "C:\\", ["job", "x"]),
        ("job\\x", "", ["job", "x"]),
    ],
    ids=[
        "in a volume",
        "a volume's root",
        "on a drive",
        "on a share",
        "on a share, in lower case",
        "plain",
        "relative",
    ],
)
def test_the_walk_takes_a_volumes_path_from_its_root_as_python_312_does_on_every_version(
    path: str, anchor: str, names: list[str]
):
    """Before 3.12, pathlib splits a volume's root into a bare \\\\?\\ and a name, which joined back is no path: under a
    volume mounted at a folder, the walk would stop before any link in the checkout, and the read follow them all."""
    from pathlib import PureWindowsPath

    from aristotlelib.cli.command.ci import _anchored

    assert _anchored(PureWindowsPath(path)) == (anchor, names)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' rooted paths")
async def test_on_windows_a_manifest_link_in_the_checkout_to_a_path_rooted_with_no_drive_is_refused(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Windows starts such a target at the root of the link's volume, for which a drive's letter, as a subst drive's,
    can stand in, so even one that leads into the checkout here is refused."""
    (repo / "common").mkdir()
    (repo / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _, rooted = os.path.splitdrive(repo.resolve() / "common" / manifest.MANIFEST_NAME)
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(rooted)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, rooted, "out of it")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_manifest_link_through_folders_too_deep_to_name_whole_is_refused_rather_than_misread(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The system follows a relative link however deep its folder, though a path that long can't be looked up: taken
    as text, the .. after it would end at a decoy in the checkout, while the system ends outside it."""
    monkeypatch.chdir(repo)
    # Folders whose path from the checkout keeps within the system's limit, and from the root passes it.
    count, rest = divmod(os.pathconf(repo, "PC_PATH_MAX") - 8, 251)
    names = ["d" * 250] * count + (["e" * (rest - 1)] if rest > 1 else [])
    deep = "/".join(names)
    os.makedirs(deep)
    climbs = len(names) + 1
    pads = tmp_path.joinpath("out", *["p"] * climbs)
    pads.mkdir(parents=True)
    (tmp_path / "out" / "decoy.toml").write_text(MANIFEST)
    (repo / "decoy.toml").write_text(MANIFEST)
    os.symlink(pads, f"{deep}/L")
    os.symlink(deep, "h")
    (repo / manifest.MANIFEST_NAME).unlink()
    os.symlink("h/L/" + "../" * climbs + "decoy.toml", manifest.MANIFEST_NAME)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1].startswith(f"Cannot look up {repo.resolve()}/d")
    assert caplog.messages[-1].endswith(
        f" on the way to {repo.resolve() / manifest.MANIFEST_NAME}: {os.strerror(errno.ENAMETOOLONG)}"
    )
    assert "Checking" not in caplog.text


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_manifest_missing_behind_a_folder_link_that_leads_somewhere_is_reported_missing(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The link isn't what's wrong."""
    (repo / "ci" / "config").mkdir(parents=True)
    _commit_links(repo, {"config": "ci/config"})
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", "config/aristotle.toml"])) == EXIT_USAGE_ERROR

    assert caplog.messages == [f"Manifest {Path('config', manifest.MANIFEST_NAME)} not found."]


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_on_a_ci_system_naming_no_workspace_a_step_run_from_the_root_still_judges_a_manifest_link(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """CircleCI's workspace is the current folder, and the file system's root never counts as the checkout."""
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    target = tmp_path / "other-job" / manifest.MANIFEST_NAME
    _commit_links(repo, {manifest.MANIFEST_NAME: str(target)})
    monkeypatch.setenv("CIRCLECI", "true")
    monkeypatch.chdir(os.path.abspath(os.sep))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--directory", str(repo)])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, target, "out of it")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("links", "start", "argv", "read"),
    [
        (
            {"hw/a/aristotle.toml": "../common/aristotle.toml"},
            ".",
            ["--directory", "hw/a"],
            "{repo}/hw/a/aristotle.toml",
        ),
        ({"hw/a/aristotle.toml": "../common/aristotle.toml"}, "hw/a", [], "{repo}/hw/a/aristotle.toml"),
        ({"hw/a": "common"}, ".", ["--manifest", "hw/a/aristotle.toml"], "hw/a/aristotle.toml"),
        ({"hw/a": "{repo}/hw/common"}, ".", ["--manifest", "hw/a/aristotle.toml"], "hw/a/aristotle.toml"),
        (
            {"aristotle.toml": "hw/next.toml", "hw/next.toml": "common/aristotle.toml"},
            ".",
            [],
            "{repo}/aristotle.toml",
        ),
        (
            {"hw/a/aristotle.toml": "../common/aristotle.toml"},
            ".",
            ["--manifest", "/{repo}/hw/a/aristotle.toml"],
            "/{repo}/hw/a/aristotle.toml",
        ),
    ],
    ids=[
        "a shared manifest",
        "found from its folder",
        "a folder on the way",
        "absolute",
        "through another link",
        "named from //, which the system takes as /",
    ],
)
async def test_a_manifest_link_that_stays_in_the_checkout_is_followed(
    action: CIAction,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    links: dict[str, str],
    start: str,
    argv: list[str],
    read: str,
):
    (repo / "hw" / "common").mkdir(parents=True)
    (repo / "hw" / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_links(repo, {name: target.format(repo=repo.resolve()) for name, target in links.items()})
    monkeypatch.chdir(repo / start)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([arg.format(repo=repo.resolve()) for arg in argv])) is None

    assert f"Checking 2 properties from {Path(read.format(repo=repo.resolve()))}:" in caplog.messages


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("linked", [False, True], ids=["a file", "a link out of the checkout"])
async def test_a_link_above_the_checkout_leads_to_its_manifest_which_is_then_judged_as_in_it(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, linked: bool
):
    """As a mount or macOS's /tmp, a link above the checkout belongs to the machine."""
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    if linked:
        _commit_links(repo, {manifest.MANIFEST_NAME: str(tmp_path / "other-job" / manifest.MANIFEST_NAME)})
    (tmp_path / "mnt").symlink_to(repo, target_is_directory=True)
    monkeypatch.chdir(repo)
    given = tmp_path / "mnt" / manifest.MANIFEST_NAME

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = action.preflight(action.parser.parse_args(["--manifest", str(given)]))

    if linked:
        assert code == EXIT_USAGE_ERROR
        assert caplog.messages[-1] == _manifest_link_error(
            given, tmp_path / "other-job" / manifest.MANIFEST_NAME, "out of it", repo / manifest.MANIFEST_NAME, own=True
        )
    else:
        assert code is None
        assert f"Checking 2 properties from {given}:" in caplog.messages


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("system", "workspace", "followed"),
    [
        ("JENKINS_URL", "WORKSPACE", True),
        ("GITHUB_ACTIONS", "GITHUB_WORKSPACE", True),
        ("GITHUB_ACTIONS", "GITHUB_WORKSPACE", False),
    ],
    ids=["a Jenkins workspace holding both", "a GitHub workspace holding both", "a workspace that is the checkout"],
)
@pytest.mark.parametrize("value", ["true", "false"])
async def test_in_ci_a_manifest_link_may_lead_anywhere_in_the_workspace(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    system: str,
    workspace: str,
    followed: bool,
    value: str,
):
    """Whatever the system's flag says: set to false, it turns the system's reports off, not where the checkout is."""
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_links(repo, {manifest.MANIFEST_NAME: "../shared/aristotle.toml"})
    monkeypatch.setenv(system, value)
    monkeypatch.setenv(workspace, str(tmp_path if followed else repo))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = action.preflight(action.parser.parse_args(["--directory", "."]))

    shown = repo.resolve() / manifest.MANIFEST_NAME
    if followed:
        assert code is None
        assert f"Checking 2 properties from {shown}:" in caplog.messages
    else:
        assert code == EXIT_USAGE_ERROR
        assert caplog.messages[-1] == _manifest_link_error(shown, "../shared/aristotle.toml", "out of it")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(
    ("target", "followed"),
    [("{tmp}/mnt-job/hw/common/aristotle.toml", True), ("{tmp}/mnt-job/../other-job/aristotle.toml", False)],
    ids=["into the checkout", "then out of it"],
)
async def test_in_ci_a_manifest_link_through_the_workspaces_own_name_for_the_checkout_is_judged_by_where_it_ends(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, target: str, followed: bool
):
    """As a link a build step writes with $WORKSPACE, where the CI system names the checkout through a link."""
    (repo / "hw" / "common").mkdir(parents=True)
    (repo / "hw" / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (tmp_path / "mnt-job").symlink_to(repo, target_is_directory=True)
    target = target.format(tmp=tmp_path)
    _commit_links(repo, {manifest.MANIFEST_NAME: target})
    monkeypatch.setenv("JENKINS_URL", "http://jenkins.invalid/")
    monkeypatch.setenv("WORKSPACE", str(tmp_path / "mnt-job"))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = action.preflight(action.parser.parse_args(["--directory", "."]))

    shown = repo.resolve() / manifest.MANIFEST_NAME
    if followed:
        assert code is None
        assert f"Checking 2 properties from {shown}:" in caplog.messages
    else:
        assert code == EXIT_USAGE_ERROR
        assert caplog.messages[-1] == _manifest_link_error(shown, target, "out of it")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize(("target", "climbs"), [("common", 3), (".", 2)], ids=["a folder in it", "its own folder"])
async def test_a_manifest_path_whose_own_dot_dots_leave_the_checkout_after_a_link_says_so_not_that_the_link_does(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, target: str, climbs: int
):
    """The link stays in the checkout, but decides where each .. after it leads."""
    (repo / "hw" / "common").mkdir(parents=True)
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _commit_links(repo, {"hw/x": target})
    monkeypatch.chdir(repo)
    given = Path("hw", "x", *[".."] * climbs, "other-job", manifest.MANIFEST_NAME)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", str(given)])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == (
        f"After {repo.resolve() / 'hw' / 'x'}, a link in the checkout to {target}, {given} climbs out of the checkout. "
        "Pass --manifest a path that stays in it."
    )


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_manifest_link_named_through_a_dot_dot_is_still_told_to_be_committed_in_its_place(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The path spells the link otherwise, but the manifest's path still ends at it."""
    target = tmp_path / "other-job" / manifest.MANIFEST_NAME
    target.parent.mkdir()
    target.write_text(MANIFEST)
    (repo / "hw").mkdir()
    _commit_links(repo, {manifest.MANIFEST_NAME: str(target)})
    monkeypatch.chdir(repo)
    given = Path("hw", "..", manifest.MANIFEST_NAME)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", str(given)])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(
        given, target, "out of it", repo.resolve() / manifest.MANIFEST_NAME, own=True
    )


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions, which root passes")
@pytest.mark.parametrize("given", ["build/aristotle.toml", "build/sub/aristotle.toml"], ids=["in it", "below it"])
async def test_a_manifest_in_or_below_a_folder_that_cant_be_searched_is_reported_unreadable_as_on_main(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog, given: str
):
    (repo / given).parent.mkdir(parents=True)
    (repo / given).write_text(MANIFEST)
    (repo / "build").chmod(0)
    monkeypatch.chdir(repo)
    try:
        with caplog.at_level(logging.ERROR, logger="aristotle"):
            code = action.preflight(action.parser.parse_args(["--manifest", given]))
    finally:
        (repo / "build").chmod(0o755)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages == [f"Cannot read {Path(given)}: {os.strerror(errno.EACCES)}"]


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_from_a_subfolder_a_dangling_manifest_link_on_the_way_up_is_named_not_passed_over(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Rather than the manifest at the top of the repository being read in its place."""
    _commit_links(repo, {"hw/aristotle.toml": "../common/aristotle.toml"})
    (repo / "hw" / "rtl").mkdir()
    monkeypatch.chdir(repo / "hw" / "rtl")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == _manifest_link_error(
        repo.resolve() / "hw" / manifest.MANIFEST_NAME, "../common/aristotle.toml", "nowhere"
    )
    assert "Checking" not in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
@pytest.mark.parametrize("inside", [False, True], ids=["out of the checkout", "in it"])
async def test_a_manifest_reached_through_a_junction_is_read_only_when_the_junction_stays_in_the_checkout(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, inside: bool
):
    import _winapi

    target = repo / "common" if inside else tmp_path / "other-job"
    target.mkdir()
    (target / manifest.MANIFEST_NAME).write_text(MANIFEST)
    _winapi.CreateJunction(str(target), str(repo / "hw"))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = action.preflight(action.parser.parse_args(["--manifest", "hw\\aristotle.toml"]))

    given = Path("hw", manifest.MANIFEST_NAME)
    if inside:
        assert code is None
        assert f"Checking 2 properties from {given}:" in caplog.messages
    else:
        assert code == EXIT_USAGE_ERROR
        assert caplog.messages[-1] == _manifest_link_error(given, target, "out of it", Path.cwd() / "hw")


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows'")
async def test_a_dot_dot_after_a_junction_out_of_the_checkout_drops_it_unfollowed(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """As Windows takes the path, where the folder before ``..`` drops out unfollowed."""
    import _winapi

    (tmp_path / "other-job" / "rtl").mkdir(parents=True)
    _winapi.CreateJunction(str(tmp_path / "other-job" / "rtl"), str(repo / "hw"))
    monkeypatch.chdir(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", "hw\\..\\aristotle.toml"])) is None

    assert f"Checking 2 properties from {Path('hw', '..', manifest.MANIFEST_NAME)}:" in caplog.messages


@pytest.mark.skipif(sys.platform != "win32", reason="Windows takes a link target's .. as text")
async def test_on_windows_a_dot_dot_in_a_manifest_links_target_drops_the_name_before_it_unfollowed(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Followed, ``sub`` would lead the .. to a decoy in the checkout, while Windows ends outside it."""
    (repo / "x" / "y").mkdir(parents=True)
    (repo / "other-job").mkdir()
    (repo / "other-job" / manifest.MANIFEST_NAME).write_text("# a decoy in the checkout\n")
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text("# the other job's\n")
    try:
        (repo / "sub").symlink_to(Path("x", "y"), target_is_directory=True)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    (repo / manifest.MANIFEST_NAME).unlink()
    (repo / manifest.MANIFEST_NAME).symlink_to(Path("sub", "..", "..", "other-job", manifest.MANIFEST_NAME))
    monkeypatch.chdir(repo)
    assert (repo / manifest.MANIFEST_NAME).read_text() == "# the other job's\n"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    link = repo.resolve() / manifest.MANIFEST_NAME
    assert caplog.messages[-1] == _manifest_link_error(link, Path(os.readlink(link)), "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drives")
@pytest.mark.parametrize(
    "target",
    ["sub\\Z:probe", "sub\\..\\Z:probe", ".\\Z:probe", "Z:\\probe\\aristotle.toml"],
    ids=["in a later name", "after a ..", "after a .", "at the start of a full path"],
)
async def test_on_windows_a_drive_in_a_manifest_links_target_is_refused_before_anything_looks_there(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog, target: str
):
    """A name with a drive, joined to the folder, would put that drive's current folder in its place, as would the
    whole target once a .. or a . before it is taken; and that drive's root is above no folder of the checkout."""
    (repo / "sub").mkdir()
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.chdir(repo)
    no_lookup_of("Z:")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    link = repo.resolve() / manifest.MANIFEST_NAME
    # Windows reads a full target back with its \\?\ prefix, which the message leaves out.
    assert caplog.messages[-1] == _manifest_link_error(link, local_file_utils.link_target(str(link)), "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' device names")
@pytest.mark.parametrize("target", ["NUL", "sub\\NUL", "COM1", "sub\\LPT1"])
async def test_on_windows_a_manifest_link_to_a_devices_name_is_refused_before_anything_opens_the_device(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog, target: str
):
    """Windows takes such a name in a folder of a drive as the device, which a lookup would open, where following the
    link takes it as a name in the folder."""
    device = target.rpartition("\\")[2]
    if not os.path.abspath(repo / target).startswith("\\\\.\\"):
        pytest.skip(f"this Windows takes {device} in a folder as a name")
    (repo / "sub").mkdir()
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.chdir(repo)
    no_lookup_of(device)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args([])) == EXIT_USAGE_ERROR

    link = repo.resolve() / manifest.MANIFEST_NAME
    assert caplog.messages[-1] == _manifest_link_error(link, local_file_utils.link_target(str(link)), "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' \\\\?\\ paths")
async def test_on_windows_a_shared_manifest_link_named_through_a_path_windows_reads_as_given_is_followed(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Windows takes no name in a \\\\?\\ path as a device, nor in a network path, as the walk is on for a checkout on a
    share, so the check for one leaves such a path be."""
    (repo / "hw" / "a").mkdir(parents=True)
    (repo / "hw" / "common").mkdir()
    (repo / "hw" / "common" / manifest.MANIFEST_NAME).write_text(MANIFEST)
    try:
        (repo / "hw" / "a" / manifest.MANIFEST_NAME).symlink_to("..\\common\\aristotle.toml")
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.chdir(repo)
    given = Path("\\\\?\\" + str(repo.resolve() / "hw" / "a" / manifest.MANIFEST_NAME))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", str(given)])) is None

    assert f"Checking 2 properties from {given}:" in caplog.messages


@contextlib.contextmanager
def _subst_drive(folder: Path) -> Iterator[str]:
    """A drive that stands for ``folder`` while held, as Windows' subst makes one, on the last letter it takes: a letter
    that looks free can still be held, as by a network drive that isn't connected."""
    for letter in "ZYXWVUTSRQPONMLKJIHGFE":
        if os.path.exists(f"{letter}:\\"):
            continue
        try:
            if subprocess.run(["subst", f"{letter}:", str(folder)], capture_output=True).returncode == 0:
                break
        except OSError:
            pytest.skip("subst can't run here")
    else:
        pytest.skip("no drive letter is free for subst")
    try:
        yield f"{letter}:"
    finally:
        subprocess.run(["subst", f"{letter}:", "/D"], capture_output=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' subst drives")
async def test_on_windows_a_dot_dot_past_a_subst_drives_root_leaves_the_folder_it_stands_for(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """Windows takes a link's .. from its folder on the volume, so from the root of a drive that stands for the
    checkout, it leads out of it, to the other job's manifest rather than the decoy beside the link."""
    (tmp_path / "other-job").mkdir()
    (tmp_path / "other-job" / manifest.MANIFEST_NAME).write_text("# the other job's\n")
    (repo / "other-job").mkdir()
    (repo / "other-job" / manifest.MANIFEST_NAME).write_text("# a decoy in the checkout\n")
    (repo / manifest.MANIFEST_NAME).unlink()
    target = "..\\other-job\\aristotle.toml"
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
    except OSError:
        pytest.skip("needs the right to make symbolic links")

    with _subst_drive(repo) as drive:
        monkeypatch.chdir(drive + "\\")
        try:
            assert os.path.samefile(drive + "\\", repo)
            assert Path(manifest.MANIFEST_NAME).read_text() == "# the other job's\n"
            with caplog.at_level(logging.INFO, logger="aristotle"):
                code = action.preflight(action.parser.parse_args(["--manifest", manifest.MANIFEST_NAME]))
        finally:
            # Off the drive before it goes.
            monkeypatch.chdir(tmp_path)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1] == _manifest_link_error(Path(manifest.MANIFEST_NAME), Path(target), "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' subst drives")
async def test_in_ci_a_workspace_named_through_a_dot_dot_past_a_subst_drives_root_admits_no_other_folder(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_lookup_of, caplog
):
    """The walk spells the workspace as Windows takes a link's .. from its folder on the volume, past the drive's root,
    so the folder of that name on the drive, another one, gives no spelling of the checkout to a link that names it."""
    other = tmp_path / "b" / repo.name
    other.mkdir(parents=True)
    (other / manifest.MANIFEST_NAME).write_text("# another folder's\n")
    try:
        (tmp_path / "b" / "up").symlink_to("..", target_is_directory=True)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.setenv("JENKINS_URL", "http://jenkins.invalid/")
    monkeypatch.chdir(repo)

    with _subst_drive(tmp_path / "b") as drive:
        target = f"{drive}\\{repo.name}\\{manifest.MANIFEST_NAME}"
        (repo / manifest.MANIFEST_NAME).unlink()
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
        monkeypatch.setenv("WORKSPACE", f"{drive}\\up\\{repo.name}")
        assert os.path.samefile(f"{drive}\\up\\{repo.name}", repo)
        no_lookup_of(f"{drive}\\{repo.name}")
        with caplog.at_level(logging.INFO, logger="aristotle"):
            code = action.preflight(action.parser.parse_args(["--directory", "."]))

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1] == _manifest_link_error(repo.resolve() / manifest.MANIFEST_NAME, target, "out of it")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' subst drives")
async def test_on_windows_a_machines_link_rooted_with_no_drive_starts_at_its_volumes_root_past_a_subst_drive(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """As Windows takes it, past the drive's letter and whatever drive is current, so the walk goes on to the link in
    the checkout and judges it, where it would have found nothing there and left the read to follow that link."""
    target = tmp_path / "other-job" / manifest.MANIFEST_NAME
    target.parent.mkdir()
    target.write_text(MANIFEST)
    (tmp_path / "b").mkdir()
    (repo / manifest.MANIFEST_NAME).unlink()
    try:
        (repo / manifest.MANIFEST_NAME).symlink_to(target)
        (tmp_path / "b" / "up").symlink_to(os.path.splitdrive(tmp_path)[1], target_is_directory=True)
    except OSError:
        pytest.skip("needs the right to make symbolic links")

    with _subst_drive(tmp_path / "b") as drive:
        given = Path(f"{drive}\\up\\{repo.name}\\{manifest.MANIFEST_NAME}")
        monkeypatch.chdir(f"{drive}\\")
        try:
            assert given.read_text() == MANIFEST
            with caplog.at_level(logging.INFO, logger="aristotle"):
                code = action.preflight(action.parser.parse_args(["--directory", str(repo), "--manifest", str(given)]))
        finally:
            # Off the drive before it goes.
            monkeypatch.chdir(tmp_path)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1] == _manifest_link_error(
        given, target, "out of it", repo.resolve() / manifest.MANIFEST_NAME, own=True
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' long paths")
def test_on_windows_long_paths_are_on_exactly_when_a_path_past_max_path_can_be_looked_up(tmp_path: Path):
    """The \\\\?\\ prefix lifts MAX_PATH whatever the setting, so a folder made with it shows what a plain lookup does."""
    from aristotlelib.cli.command.ci import _long_paths_on

    deep = tmp_path / ("x" * 250)
    os.mkdir("\\\\?\\" + str(deep))
    try:
        assert _long_paths_on() is os.path.isdir(deep)
    finally:
        # Without the prefix nothing can remove it while long paths are off, pytest's own clean-up included.
        os.rmdir("\\\\?\\" + str(deep))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' MAX_PATH")
@pytest.mark.parametrize(
    ("linked", "long_paths", "refused"),
    [(True, False, True), (True, True, False), (False, False, False)],
    ids=["after a junction, long paths off", "after a junction, long paths on", "with no link before it"],
)
async def test_on_windows_a_name_past_max_path_that_isnt_there_is_refused_only_after_a_link_with_long_paths_off(
    action: CIAction,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog,
    linked: bool,
    long_paths: bool,
    refused: bool,
):
    """With long paths off, Windows says such a name isn't there, though it follows a link along it; with no link
    before it, reading the manifest meets the same limit, so a missing one is reported as on main."""
    import _winapi

    _winapi.CreateJunction(str(repo), str(tmp_path / "mnt"))
    monkeypatch.setattr("aristotlelib.cli.command.ci._long_paths_on", lambda: long_paths)
    monkeypatch.chdir(repo)
    given = Path(tmp_path / "mnt" if linked else repo, "x" * 250, manifest.MANIFEST_NAME)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", str(given)])) == EXIT_USAGE_ERROR

    if refused:
        assert caplog.messages == [
            f"Cannot look up {repo / ('x' * 250)} on the way to {given}: Windows looks up no path that long while long "
            "paths are off."
        ]
    else:
        assert caplog.messages == [f"Manifest {given} not found."]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' MAX_PATH")
async def test_on_windows_a_name_past_max_path_in_a_path_windows_reads_as_given_is_reported_missing_as_on_main(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    """The \\\\?\\ prefix lifts MAX_PATH, so a name Windows says isn't there after a link, with long paths off, is
    missing indeed. A relative link keeps the walk on that spelling, where a junction's target leaves it."""
    (repo / "common").mkdir()
    try:
        (repo / "hw").symlink_to("common", target_is_directory=True)
    except OSError:
        pytest.skip("needs the right to make symbolic links")
    monkeypatch.setattr("aristotlelib.cli.command.ci._long_paths_on", lambda: False)
    monkeypatch.chdir(repo)
    given = Path("\\\\?\\" + str(repo.resolve() / "hw" / ("x" * 250) / manifest.MANIFEST_NAME))

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        assert action.preflight(action.parser.parse_args(["--manifest", str(given)])) == EXIT_USAGE_ERROR

    assert caplog.messages == [f"Manifest {given} not found."]


@pytest.mark.parametrize(
    ("filelist", "announced", "not_announced"),
    [
        (None, "infer the build configuration", "Using the Verilog filelist"),
        ("aristotle.f", "Using the Verilog filelist committed at aristotle.f", "infer the build configuration"),
    ],
    ids=["none", "the root aristotle.f"],
)
async def test_the_verilog_filelist_is_announced_at_info(
    action: CIAction, repo: Path, caplog, filelist: str | None, announced: str, not_announced: str
):
    if filelist is not None:
        _commit(repo, filelist, "fifo.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert announced in caplog.text
    assert not_announced not in caplog.text
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


async def test_the_project_is_named_after_the_repository_the_run_and_the_commit(action: CIAction, repo: Path):
    run = await _run(action, ["--directory", str(repo)], [_declaration(i) for i in IDS])

    assert run.submit.await_args.kwargs["name"] == f"repo: ci @ {_revision(repo)}"


@pytest.mark.parametrize("from_folder", [False, True], ids=["--directory", "current folder"])
async def test_a_folder_shaped_like_a_bare_repository_is_checked_from_the_checkouts_repository(
    action: CIAction, repo: Path, from_folder: bool, monkeypatch: pytest.MonkeyPatch, caplog
):
    hw = commit_bare_shaped(repo)
    _commit(repo, f"hw/{manifest.MANIFEST_NAME}", MANIFEST)
    monkeypatch.setenv("ARISTOTLE_WEB_URL", "http://127.0.0.1:9")
    if from_folder:
        monkeypatch.chdir(hw)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--dry-run", *([] if from_folder else ["--directory", str(hw)])])

    assert run.code == EXIT_SUCCESS
    # HEAD, config, objects/.keep, refs/.keep, top.v and the manifest.
    assert any(
        re.fullmatch(r"Dry run: would upload 6 files \(\d+ bytes\); checking 2 properties\.", m)
        for m in caplog.messages
    )
    assert f'Dry run: would name the project "repo/hw: ci @ {_revision(repo)}".' in caplog.messages


async def test_a_subprojects_run_is_named_by_its_directory_and_manifest(repo: Path, tmp_path: Path):
    hw = repo / "evals" / "01_add" / "project"
    hw.mkdir(parents=True)
    (hw / "add.c").write_text("int add(int a, int b) { return a + b; }\n")
    (hw / "gate.toml").write_text(MANIFEST)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "case")

    run = await _run(_action(), ["--directory", str(hw), "--manifest", str(hw / "gate.toml")])

    assert run.submit.await_args.kwargs["name"] == f"repo/evals/01_add/project: ci gate.toml @ {_revision(repo)}"


@pytest.mark.parametrize("from_environment", [False, True], ids=["--name", "ARISTOTLE_NAME"])
async def test_a_given_name_replaces_the_default(repo: Path, monkeypatch: pytest.MonkeyPatch, from_environment: bool):
    argv = ["--directory", str(repo)]
    if from_environment:
        monkeypatch.setenv("ARISTOTLE_NAME", " nightly gate ")
    else:
        argv += ["--name", " nightly gate "]

    run = await _run(_action(), argv)

    assert run.submit.await_args.kwargs["name"] == "nightly gate"


@pytest.mark.parametrize("from_environment", [False, True], ids=["--name", "ARISTOTLE_NAME"])
def test_a_blank_name_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, capsys, from_environment: bool):
    argv = []
    if from_environment:
        monkeypatch.setenv("ARISTOTLE_NAME", "  ")
    else:
        argv = ["--name", "  "]

    with pytest.raises(SystemExit) as exit_info:
        _action().parser.parse_args(argv)

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert (
        "'  ' is not valid (from the flag or ARISTOTLE_NAME): Project name cannot be empty" in capsys.readouterr().err
    )


@pytest.mark.parametrize("from_environment", [False, True], ids=["--name", "ARISTOTLE_NAME"])
def test_a_name_over_200_characters_is_a_usage_error(monkeypatch: pytest.MonkeyPatch, capsys, from_environment: bool):
    """Aristotle refuses one, as it counts characters: code points, without the whitespace around the name."""
    argv = []
    if from_environment:
        monkeypatch.setenv("ARISTOTLE_NAME", " " + "é" * 201)
    else:
        argv = ["--name", " " + "é" * 201]

    with pytest.raises(SystemExit) as exit_info:
        _action().parser.parse_args(argv)

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert "Project name can have at most 200 characters; this one has 201" in capsys.readouterr().err


def test_a_name_of_200_characters_is_taken_without_the_whitespace_around_it():
    assert _action().parser.parse_args(["--name", f"  {'é' * 200}\t"]).name == "é" * 200


@pytest.mark.parametrize("value", ["0", "-5", "99999", "nan", "inf", "five"])
@pytest.mark.parametrize("from_environment", [False, True], ids=["--timeout", "ARISTOTLE_TIMEOUT"])
def test_an_invalid_timeout_says_why(monkeypatch: pytest.MonkeyPatch, capsys, value: str, from_environment: bool):
    argv = []
    if from_environment:
        monkeypatch.setenv("ARISTOTLE_TIMEOUT", value)
    else:
        argv = [f"--timeout={value}"]

    with pytest.raises(SystemExit) as exit_info:
        _action().parser.parse_args(argv)

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert (
        f"argument --timeout: '{value}' is not valid (from the flag or ARISTOTLE_TIMEOUT): the timeout must be a "
        f"positive number of minutes, at most {MAX_TIMEOUT_MINUTES}"
    ) in capsys.readouterr().err


def test_a_dry_run_counts_the_upload_and_needs_no_api_key(action: CIAction, repo: Path, tmp_path: Path, caplog):
    _commit(repo, ".env", "SECRET=hunter2\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with (
        patch("aristotlelib.cli.api_action.get_api_key", side_effect=ValueError("no key")) as get_api_key,
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()) as submit,
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = action.run(args)

    assert code == EXIT_SUCCESS
    get_api_key.assert_not_called()
    submit.assert_not_awaited()
    assert "Excluded 1 file(s) matching secret patterns: .env" in caplog.messages
    assert any(
        re.fullmatch(r"Dry run: would upload 2 files \(\d+ bytes\); checking 2 properties\.", m)
        for m in caplog.messages
    )
    assert f'Dry run: would name the project "repo: ci @ {_revision(repo)}".' in caplog.messages
    record = _record(repo)
    lines = "\n  ".join(record.lines)
    assert f"Dry run: would end the prompt with the run's record:\n  {lines}" in caplog.messages
    assert record.lines[0].startswith("aristotle-ci-expect: sha256:")
    assert record.line.startswith(f"aristotle-ci-run: commit={_head(repo)} files=sha256:")
    assert not (tmp_path / DEFAULT_JUNIT_PATH).exists()


def test_a_run_whose_create_was_lost_and_not_found_exits_7(action: CIAction, repo: Path, caplog):
    args = action.parser.parse_args(["--directory", str(repo)], argparse.Namespace(api_key=None))
    lost = AristotleOutcomeUnknownError(
        "None of your newest projects is named repo 0123456789ab, so Aristotle either did not create it or has not "
        "yet. Check `aristotle list` before running this again."
    )

    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=lost)),
    ):
        code = action.run(args)

    assert code == EXIT_OUTCOME_UNKNOWN
    assert caplog.messages[-1] == str(lost)


def test_a_missing_manifest_exits_2_before_the_api_key_is_looked_for(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    (repo / manifest.MANIFEST_NAME).unlink()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    args = action.parser.parse_args(["--directory", str(repo)], argparse.Namespace(api_key=None))

    with patch("aristotlelib.cli.api_action.get_api_key", side_effect=ValueError("no key")) as get_api_key:
        code = action.run(args)

    assert code == EXIT_USAGE_ERROR
    get_api_key.assert_not_called()
    assert any(m.startswith("No aristotle.toml found.") for m in caplog.messages)
    assert "API key not found" not in caplog.text


async def test_a_directory_that_is_not_a_repository_exits_2_after_the_manifest_loads(
    action: CIAction, tmp_path: Path, caplog
):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (plain / "aristotle.f").write_text("fifo.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(plain)])

    assert run.code == EXIT_USAGE_ERROR
    assert f"Checking 2 properties from {plain.resolve() / manifest.MANIFEST_NAME}:" in caplog.messages
    assert "is not a git repository" in caplog.messages[-1]
    assert "isn't tracked by git" not in caplog.text
    run.submit.assert_not_awaited()


def test_environment_variables_supply_the_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARISTOTLE_MANIFEST", "ci/aristotle.toml")
    monkeypatch.setenv("ARISTOTLE_FAIL_ON", "no-verdict")
    monkeypatch.setenv("ARISTOTLE_TIMEOUT", "45")
    monkeypatch.setenv("ARISTOTLE_JUNIT", "reports/aristotle.xml")
    monkeypatch.setenv("ARISTOTLE_DIRECTORY", "checkout")
    monkeypatch.setenv("ARISTOTLE_NAME", "nightly gate")

    args = _action().parser.parse_args([])

    assert args.manifest == Path("ci/aristotle.toml")
    assert str(args.fail_on) == "no-verdict"
    assert args.timeout == 45
    assert args.junit == Path("reports/aristotle.xml")
    assert args.directory == Path("checkout")
    assert args.name == "nightly gate"


@pytest.mark.parametrize("env", [True, False], ids=["ARISTOTLE_FAIL_ON", "flag"])
def test_fail_on_takes_unresolved_as_the_old_name_of_no_verdict(env: bool, monkeypatch: pytest.MonkeyPatch):
    if env:
        monkeypatch.setenv("ARISTOTLE_FAIL_ON", "unresolved")

    args = _action().parser.parse_args([] if env else ["--fail-on", "unresolved"])

    assert args.fail_on is results.FailOn.NO_VERDICT


def test_fail_on_lists_only_the_current_names(capsys):
    with pytest.raises(SystemExit):
        _action().parser.parse_args(["--fail-on", "bogus"])

    assert "'bogus' is not one of failure, no-verdict, never (from the flag or ARISTOTLE_FAIL_ON)" in (
        capsys.readouterr().err
    )
    assert "[--fail-on {failure,no-verdict,never}]" in _action().parser.format_usage()


REVIEW_OPTION_MESSAGE = (
    "{} is an option of `aristotle review`. `aristotle ci` checks the properties in aristotle.toml instead; "
    "`aristotle ci setup` writes one."
)


REVIEW_OPTIONS = [
    (["--scope", "changed"], "--scope"),
    (["--scope=changed"], "--scope"),
    (["--scope"], "--scope"),
    (["--path", "rtl/**"], "--path"),
    (["--path=rtl/**"], "--path"),
    (["--paths", "rtl/**"], "--path"),
    (["--base-ref", "main"], "--base-ref"),
    (["--base-ref=origin/main"], "--base-ref"),
    (["--instructions", "Skip the legacy bus."], "--instructions"),
    (["--instructions=Skip the legacy bus."], "--instructions"),
    (["--dry-run", "--scope", "all"], "--scope"),
    (["--scope", "all", "--dry-run"], "--scope"),
    (["--path", "rtl/**", "setup"], "--path"),
]
"""`aristotle ci` arguments that give a review option, and the option its message names."""


@pytest.mark.parametrize(("argv", "option"), REVIEW_OPTIONS)
def test_a_review_option_exits_2_saying_where_it_belongs(argv: list[str], option: str, capsys):
    with pytest.raises(SystemExit) as exit_info:
        _action().parser.parse_args(argv)

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert capsys.readouterr().err.endswith(f" error: {REVIEW_OPTION_MESSAGE.format(option)}\n")


@pytest.mark.parametrize(
    ("argv", "option"),
    [
        *REVIEW_OPTIONS,
        (["--base_ref", "main"], "--base-ref"),
        (["--base_ref=origin/main"], "--base-ref"),
        (["--dry_run", "--sco", "all"], "--scope"),
    ],
)
def test_a_review_option_in_any_spelling_exits_2_saying_where_it_belongs(argv, option, capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["aristotle", "ci", *argv])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert capsys.readouterr().err.endswith(f"\naristotle ci: error: {REVIEW_OPTION_MESSAGE.format(option)}\n")


def test_a_review_option_reaches_the_terminal_as_a_usage_error_said_once():
    command = [sys.executable, "-m", "aristotlelib.cli.controller", "ci", "--path", "rtl/**"]

    run = subprocess.run(command, capture_output=True, text=True, timeout=60)

    assert (run.returncode, run.stdout) == (EXIT_USAGE_ERROR, "")
    assert run.stderr.startswith("usage: aristotle ci ")
    assert run.stderr.endswith(f"\naristotle ci: error: {REVIEW_OPTION_MESSAGE.format('--path')}\n")
    assert run.stderr.count("is an option of") == 1


@pytest.mark.skipif(os.name == "nt", reason="Windows file names cannot hold a newline or an escape")
def test_on_github_a_file_name_cannot_put_a_workflow_command_in_the_log(repo: Path, monkeypatch: pytest.MonkeyPatch):
    for name in ("k\n::error file=fifo.v,line=1::forged by a file name\nz.pem", "e\x1b[8m.key"):
        (repo / name).write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "names")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    command = [sys.executable, "-m", "aristotlelib.cli.controller", "ci", "--dry-run", "--directory", str(repo)]

    run = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=60)

    assert run.returncode == EXIT_SUCCESS
    assert not [line for line in (run.stdout + run.stderr).splitlines() if line.lstrip().startswith("::")]
    assert (
        "Excluded 2 file(s) matching secret patterns: e\\x1b[8m.key, "
        "k\n\\::error file=fifo.v,line=1::forged by a file name\nz.pem\n"
    ) in run.stderr


async def test_on_github_the_runs_text_is_escaped_and_the_clis_own_annotations_still_print(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog, capsys
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    escape_logged_text()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--no-junit"],
            [
                _declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
                _declaration("read_when_empty"),
            ],
            final_status=TaskStatus.COMPLETE_WITH_ERRORS,
            stopped_summary="Which depth?\n::stop-commands::x\n::error file=fifo.v,line=1::forged by the run",
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    assert not [line for line in caplog.text.splitlines() if line.lstrip().startswith("::")]
    assert "    \\::stop-commands::x\n    \\::error file=fifo.v,line=1::forged by the run\n" in caplog.text
    assert [line.partition("::")[2].partition("::")[0] for line in capsys.readouterr().out.splitlines()] == [
        "error title=Aristotle stopped before finishing",
        "error title=Aristotle%3A write_when_full",
    ]


def test_review_options_are_not_in_cis_help():
    help_text = _action().parser.format_help()

    assert not any(option in help_text for option in ("--scope", "--path", "--base-ref", "--instructions"))


def test_on_timeouts_help_gives_no_default_as_project_leaves_the_run_going(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COLUMNS", "2000")

    help_text = " ".join(_action().parser.format_help().split())

    assert "--on-timeout {cancel,leave} Cancel or leave a run cut short. --fail-on" in help_text


def test_an_empty_environment_variable_is_treated_as_unset(monkeypatch: pytest.MonkeyPatch):
    # CI systems substitute unset inputs as the empty string.
    for name in (
        "ARISTOTLE_MANIFEST",
        "ARISTOTLE_FAIL_ON",
        "ARISTOTLE_TIMEOUT",
        "ARISTOTLE_DIRECTORY",
        "ARISTOTLE_NAME",
    ):
        monkeypatch.setenv(name, "")

    args = _action().parser.parse_args([])

    assert args.manifest is None
    assert str(args.fail_on) == "failure"
    assert args.timeout is None
    assert args.directory is None
    assert args.name is None


def test_an_unexpected_failure_is_an_infrastructure_exit_not_a_traceback(action, caplog, monkeypatch):
    """A build log should say what went wrong, not print a stack trace."""

    def boom(self, args):
        raise AristotleAPIError("Internal Server Error", status_code=500)

    monkeypatch.setattr(APIAction, "run", boom)

    with caplog.at_level(logging.ERROR):
        exit_code = action.run(argparse.Namespace(dry_run=False))

    assert exit_code == EXIT_INFRASTRUCTURE_ERROR
    assert "could not complete the run" in caplog.text
    assert "Traceback" not in caplog.text


def _run_whole(action: CIAction, argv: list[str], declarations: list[Declaration] | None = None) -> int:
    """run(), as the CLI calls it, with the network patched out."""
    args = action.parser.parse_args(argv, argparse.Namespace(api_key=None))
    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(return_value=_project())),
        patch("aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock(return_value=TaskStatus.COMPLETE)),
        patch("aristotlelib.cli.command.ci.runner.fetch_summary", AsyncMock(return_value=(None, None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations or [])),
    ):
        return action.run(args)


def test_on_github_an_error_that_ends_ci_before_a_run_is_an_annotation(
    action: CIAction, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """One line, the error as the log words it."""
    git(tmp_path, "init", "-q")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))

    assert _run_whole(action, []) == EXIT_USAGE_ERROR

    annotations = capsys.readouterr().out.splitlines()
    assert len(annotations) == 1
    assert annotations[0].startswith("::error title=aristotle ci::No aristotle.toml found. ")


def test_on_github_a_refused_project_is_an_annotation(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    """--project's refusal ends ci before it reports a run, so it is one too."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))
    monkeypatch.chdir(repo)
    listed = [Mock(spec=AgentTask, status=TaskStatus.COMPLETE)] * 2
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=("test-123", None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=(listed, None))),
    ):
        assert _run_whole(action, ["--directory", str(repo), "--no-junit", "--project", "1a2b"]) == EXIT_USAGE_ERROR

    assert capsys.readouterr().out.splitlines() == [
        "::error title=aristotle ci::Project test-123 has more than the one run `aristotle ci` starts, such as a "
        f"follow-up, so its results aren't only what that run checked. To check this checkout, {FRESH}."
    ]


def test_on_github_an_unexpected_failure_is_an_annotation(action, monkeypatch: pytest.MonkeyPatch, capsys):
    def boom(self, args):
        raise RuntimeError("disk full")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(APIAction, "run", boom)

    assert action.run(argparse.Namespace(dry_run=False)) == EXIT_INFRASTRUCTURE_ERROR

    assert capsys.readouterr().out == "::error title=aristotle ci::Aristotle could not complete the run: disk full\n"


@pytest.mark.parametrize(
    ("patches", "code", "message"),
    [
        (
            {"aristotlelib.cli.api_action.get_api_key": {"side_effect": ValueError("no key")}},
            EXIT_AUTH_ERROR,
            "Aristotle API key not found. Create a key at https://aristotle.harmonic.fun/keys and give it to the job as "
            "ARISTOTLE_API_KEY, from a secret or a masked variable. Pull requests from forks get no secrets, so their "
            "jobs have no key.",
        ),
        (
            {"aristotlelib.cli.command.ci.runner.submit": {"side_effect": AristotleAPIError("Unauthorized", 401)}},
            EXIT_AUTH_ERROR,
            "is not valid",
        ),
        (
            {"aristotlelib.cli.command.ci.runner.submit": {"side_effect": AristotleOutcomeUnknownError("lost")}},
            EXIT_OUTCOME_UNKNOWN,
            "lost",
        ),
    ],
    ids=["no key", "key rejected", "outcome unknown"],
)
def test_on_github_an_error_the_command_code_logs_is_an_annotation(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys, patches, code: int, message: str
):
    """These are logged through the root logger by the code every command shares."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))
    monkeypatch.chdir(repo)
    args = action.parser.parse_args(["--directory", str(repo), "--no-junit"], argparse.Namespace(api_key=None))
    with contextlib.ExitStack() as stack:
        if "aristotlelib.cli.api_action.get_api_key" not in patches:
            stack.enter_context(patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"))
        for target, kwargs in patches.items():
            stack.enter_context(patch(target, **kwargs))
        assert action.run(args) == code

    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error")]
    assert len(errors) == 1 and errors[0].startswith("::error title=aristotle ci::") and message in errors[0]


def test_on_github_a_project_that_is_not_found_is_an_annotation(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(repo))
    monkeypatch.chdir(repo)
    args = action.parser.parse_args(["--directory", str(repo), "--project", "1a2b"], argparse.Namespace(api_key=None))
    missing = AristotleNotFoundError("project", "1a2b")

    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch.object(Project, "_resolve", AsyncMock(side_effect=missing)),
    ):
        assert action.run(args) == EXIT_NOT_FOUND

    assert capsys.readouterr().out == f"::error title=aristotle ci::{missing}\n"


def test_on_github_an_invalid_option_is_an_annotation(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("ARISTOTLE_TIMEOUT", "99999")
    monkeypatch.setattr("sys.argv", ["aristotle", "ci"])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == EXIT_USAGE_ERROR
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(
        "::error title=aristotle ci::argument --timeout: '99999' is not valid (from the flag or ARISTOTLE_TIMEOUT): "
    )


def test_on_github_a_review_option_given_to_ci_is_an_annotation(monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr("sys.argv", ["aristotle", "ci", "--scope", "changed"])

    with pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == EXIT_USAGE_ERROR
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(f"::error title=aristotle ci::{REVIEW_OPTION_MESSAGE.format('--scope')}\nusage: ")
    assert err.endswith(f"\naristotle ci: error: {REVIEW_OPTION_MESSAGE.format('--scope')}\n")


def test_a_working_folder_that_is_gone_ends_ci_without_a_traceback(action, monkeypatch: pytest.MonkeyPatch, caplog):
    monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)
    args = action.parser.parse_args(["--dry-run"], argparse.Namespace(api_key=None))
    monkeypatch.setattr("os.getcwd", Mock(side_effect=FileNotFoundError(2, "No such file or directory")))

    assert action.run(args) == EXIT_INFRASTRUCTURE_ERROR

    assert caplog.messages[-1] == "Aristotle could not complete the run: [Errno 2] No such file or directory"


def test_outside_github_an_error_that_ends_ci_before_a_run_is_only_logged(action: CIAction, tmp_path: Path, capsys):
    assert _run_whole(action, ["--directory", str(tmp_path)]) == EXIT_USAGE_ERROR

    assert "::error" not in capsys.readouterr().out


def test_on_github_a_reported_run_adds_no_annotation_for_its_errors(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    refuted = [
        _declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
        _declaration("read_when_empty"),
    ]

    assert _run_whole(action, ["--directory", str(repo), "--no-junit"], refuted) == EXIT_VERIFICATION_FAILED

    errors = [line for line in capsys.readouterr().out.splitlines() if line.startswith("::error")]
    assert len(errors) == 1 and "write_when_full" in errors[0] and "title=aristotle ci" not in errors[0]


def test_a_closed_pipe_on_stdout_is_left_for_the_cli_to_end_quietly(action, caplog, monkeypatch):
    def broken(self, args):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(APIAction, "run", broken)

    with pytest.raises(BrokenPipeError):
        action.run(argparse.Namespace(dry_run=False))

    assert caplog.text == ""


def test_a_report_on_a_closed_pipe_is_not_turned_into_a_warning(caplog):
    def annotate() -> None:
        raise BrokenPipeError(32, "Broken pipe")

    with pytest.raises(BrokenPipeError):
        _guarded("the GitHub annotations", annotate)

    assert caplog.text == ""


@pytest.mark.parametrize(
    ("fail_on", "expected"), [([], EXIT_VERIFICATION_FAILED), (["--fail-on", "never"], EXIT_SUCCESS)]
)
async def test_a_run_that_stopped_with_open_questions_fails_and_prints_them(
    action: CIAction, repo: Path, caplog, fail_on: list[str], expected: int
):
    questions = "Which reset polarity is intended?\n- active high\n- active low"
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), *fail_on],
            [_declaration("no_overflow", DeclarationStatus.IN_PROGRESS)],
            final_status=TaskStatus.COMPLETE_WITH_ERRORS,
            stopped_summary=questions,
        )

    assert run.code == expected
    assert "  Aristotle stopped before finishing:\n\n    Which reset polarity is intended?\n" in caplog.text
    assert "No property in the manifest was verified" not in caplog.text
    assert ("--fail-on never is set" in caplog.text) is (expected == EXIT_SUCCESS)


async def test_a_dry_run_leaves_out_a_tracked_name_that_is_not_utf8(action: CIAction, repo: Path, caplog):
    latin1_name(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "a Latin-1 name")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert any(
        re.fullmatch(r"Dry run: would upload 2 files \(\d+ bytes\); checking 2 properties\.", m)
        for m in caplog.messages
    )
    assert any(m.startswith("Not uploading 1 tracked file(s) whose name is not UTF-8") for m in caplog.messages)


COUNTEREXAMPLE_SUMMARY = "write_when_full fails: at cycle 12 a write to the full FIFO overwrites the oldest entry."


async def test_a_refuted_property_prints_the_runs_summary_which_names_the_counterexample(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo)],
            [
                _declaration(
                    "write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED
                ),
                _declaration("read_when_empty"),
            ],
            summary=COUNTEREXAMPLE_SUMMARY,
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    assert f"  Aristotle's summary of the run:\n\n    {COUNTEREXAMPLE_SUMMARY}\n" in caplog.text
    assert (
        "The run's files, with any reproducer its summary names, are in its project. Get them with:\n"
        "  aristotle download test-123"
    ) in caplog.messages
    assert f"> {COUNTEREXAMPLE_SUMMARY}" in summary_file.read_text(encoding="utf-8")
    failure = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["write_when_full"].find("failure")
    assert failure is not None and COUNTEREXAMPLE_SUMMARY in (failure.text or "")


async def test_a_stopped_run_with_a_refuted_property_reports_the_summary_it_stopped_with(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog, capsys
):
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo)],
            [
                _declaration(
                    "write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED
                ),
                _declaration("read_when_empty"),
            ],
            final_status=TaskStatus.COMPLETE_WITH_ERRORS,
            stopped_summary=f"{COUNTEREXAMPLE_SUMMARY}\nWhich reset polarity is intended?",
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    run.fetch_summary.assert_not_awaited()
    assert caplog.text.count(COUNTEREXAMPLE_SUMMARY) == 1
    assert "Aristotle's summary of the run:" not in caplog.text
    assert f"> {COUNTEREXAMPLE_SUMMARY}" in summary_file.read_text(encoding="utf-8")
    failure = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["write_when_full"].find("failure")
    assert failure is not None and COUNTEREXAMPLE_SUMMARY in (failure.text or "")
    assert github.SUMMARY_POINTER in capsys.readouterr().out


async def test_a_stopped_run_whose_summary_is_the_marker_alone_reports_a_refuted_property_without_one(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    run = await _run(
        action,
        ["--directory", str(repo)],
        [_declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED)],
        final_status=TaskStatus.COMPLETE_WITH_ERRORS,
        stopped_summary=runner.NO_STOPPED_SUMMARY,
    )

    assert run.code == EXIT_VERIFICATION_FAILED
    run.fetch_summary.assert_not_awaited()
    assert "Aristotle's summary of the run" not in summary_file.read_text(encoding="utf-8")
    failure = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["write_when_full"].find("failure")
    assert failure is not None and "Aristotle's summary of the run" not in (failure.text or "")
    assert github.SUMMARY_POINTER not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("declarations", "final_status", "stopped_summary"),
    [
        ([_declaration(i) for i in IDS], TaskStatus.COMPLETE, None),
        (
            [_declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED)],
            TaskStatus.COMPLETE_WITH_ERRORS,
            "Open questions:\n1. Which reset?",
        ),
    ],
    ids=["all proved", "stopped"],
)
async def test_the_runs_summary_is_fetched_unless_every_property_passed_or_the_run_stopped(
    action: CIAction,
    repo: Path,
    declarations: list[Declaration],
    final_status: TaskStatus | None,
    stopped_summary: str | None,
):
    run = await _run(
        action,
        ["--directory", str(repo), "--no-junit"],
        declarations,
        final_status=final_status,
        stopped_summary=stopped_summary,
        summary=COUNTEREXAMPLE_SUMMARY,
    )

    run.fetch_summary.assert_not_awaited()


UNCHECKED_SUMMARY = "write_when_full was never checked: the formal model drops the assertion."


async def test_a_finished_run_with_an_unresolved_property_prints_its_summary_and_says_the_build_still_passes(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo)],
            [_declaration("write_when_full", DeclarationStatus.IN_PROGRESS), _declaration("read_when_empty")],
            summary=UNCHECKED_SUMMARY,
        )

    assert run.code == EXIT_SUCCESS
    run.fetch_summary.assert_awaited_once()
    assert f"  Aristotle's summary of the run:\n\n    {UNCHECKED_SUMMARY}" in caplog.text
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        "1 of the manifest's 2 properties has no verdict: write_when_full. Aristotle's summary of the run, above, "
        "may say why. The build still passes: --fail-on failure doesn't fail it on a property without a verdict, and "
        "--fail-on no-verdict does."
    ]
    skipped = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["write_when_full"].find("skipped")
    assert skipped is not None and skipped.get("message").startswith(
        "In progress. The run finished without checking it."
    )


@pytest.mark.parametrize("fail_on", ["no-verdict", "never"])
async def test_only_fail_on_failure_warns_that_the_build_passes_with_a_property_in_progress(
    action: CIAction, repo: Path, caplog, fail_on: str
):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        await _run(
            action,
            ["--directory", str(repo), "--fail-on", fail_on, "--no-junit"],
            [_declaration("write_when_full", DeclarationStatus.IN_PROGRESS), _declaration("read_when_empty")],
        )

    assert "The build still passes" not in caplog.text


async def test_a_build_fail_on_no_verdict_fails_says_which_properties_have_no_verdict(
    action: CIAction, repo: Path, caplog
):
    """The summary line counts one unresolved apart from those in progress, which could read as "0 in progress"."""
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--fail-on", "no-verdict", "--no-junit"],
            [_declaration("write_when_full", DeclarationStatus.FAILED), _declaration("read_when_empty")],
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    assert "1 proved, 0 refuted, 0 in progress, 1 unresolved" in caplog.text
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "1 of the manifest's 2 properties has no verdict: write_when_full. --fail-on no-verdict fails the build on a "
        "property without one."
    ]


@pytest.mark.parametrize(
    ("declarations", "final_status", "error"),
    [
        (
            [_declaration("write_when_full", DeclarationStatus.IN_PROGRESS)],
            TaskStatus.COMPLETE,
            "No property in the manifest was verified.",
        ),
        ([], TaskStatus.OUT_OF_BUDGET, "The run ran out of budget with no property under any of the manifest's ids."),
    ],
    ids=["nothing verified", "out of budget, nothing registered"],
)
async def test_an_error_after_the_printed_summary_points_up_to_it(
    action: CIAction, repo: Path, caplog, declarations, final_status: TaskStatus, error: str
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _run(
            action,
            ["--directory", str(repo), "--no-junit"],
            declarations,
            final_status=final_status,
            summary=UNCHECKED_SUMMARY,
        )

    assert f"  Aristotle's summary of the run:\n\n    {UNCHECKED_SUMMARY}" in caplog.text
    [logged] = [m for m in caplog.messages if m.startswith(error)]
    assert logged.endswith(f"Its summary is above; the run is at {_project().web_url()}")


async def test_a_run_that_never_started_has_no_summary_to_fetch(action: CIAction, repo: Path):
    run = await _run(action, ["--directory", str(repo), "--no-junit"], [], final_status=TaskStatus.QUEUED)

    run.fetch_summary.assert_not_awaited()


@pytest.mark.parametrize(
    ("final_status", "fetched"), [(TaskStatus.OUT_OF_BUDGET, True), (None, False)], ids=["out of budget", "out of time"]
)
async def test_a_cut_short_runs_summary_is_fetched_once_the_run_has_ended(
    action: CIAction, repo: Path, tmp_path: Path, final_status: TaskStatus | None, fetched: bool
):
    run = await _run(
        action,
        ["--directory", str(repo)],
        [_declaration(i) for i in IDS],
        final_status=final_status,
        summary=UNCHECKED_SUMMARY,
    )

    assert run.fetch_summary.await_count == fetched
    run_error = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["Aristotle run"].find("error")
    assert run_error is not None and (UNCHECKED_SUMMARY in (run_error.text or "")) == fetched


OWNER_MESSAGE = (
    "This run stopped because your organization does not have enough Credits left. Buy credits, then send a "
    "follow-up. A follow-up needs at least 1.00 Credit."
)
"""What Aristotle's summary of a run billing stopped for credits says to its owner."""


@pytest.mark.parametrize(
    ("reason", "again"),
    [
        (
            BudgetFailureReason.OUT_OF_CREDITS,
            f"Once an organization admin buys credits at {BILLING_PAGE}, run it again. ",
        ),
        (
            BudgetFailureReason.TRIAL_CREDIT_CONCURRENCY_LIMIT,
            "Once no other project of your organization is running, or an organization admin buys credits at "
            f"{BILLING_PAGE}, run it again. ",
        ),
        (BudgetFailureReason.BILLING_UNAVAILABLE, "In a few minutes, run it again. "),
        (BudgetFailureReason.UNKNOWN, ""),
    ],
    ids=["out of credits", "free credits' one project", "credits unreadable", "a reason this version doesn't know"],
)
async def test_a_run_billing_stopped_before_any_property_says_so_and_when_to_run_it_again(
    action: CIAction, repo: Path, tmp_path: Path, caplog, reason: BudgetFailureReason, again: str
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo)],
            [],
            final_status=TaskStatus.OUT_OF_BUDGET,
            summary=OWNER_MESSAGE,
            budget_failure_reason=reason,
        )

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert f"  Aristotle's summary of the run:\n\n    {OWNER_MESSAGE}" in caplog.text
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        f"Billing stopped the run with no property under any of the manifest's ids. {again}Its summary is above; the "
        f"run is at {_project().web_url()}"
    ]
    assert "out of budget" not in caplog.text
    run_error = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["Aristotle run"].find("error")
    assert run_error is not None and run_error.get("type") == "billing"


async def test_a_run_billing_stopped_reports_the_properties_it_reached_unchecked(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo)],
            [_declaration(i) for i in IDS],
            final_status=TaskStatus.OUT_OF_BUDGET,
            summary=OWNER_MESSAGE,
            budget_failure_reason=BudgetFailureReason.OUT_OF_CREDITS,
        )

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        f"{results.BILLING_STOP_REASON} None of them counts as proved or refuted. Once an organization admin buys "
        f"credits at {BILLING_PAGE}, run it again."
    ]
    run_error = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["Aristotle run"].find("error")
    assert run_error is not None and run_error.get("message") == results.BILLING_STOP_REASON


async def test_a_run_out_of_budget_whose_task_cant_be_read_keeps_its_exit_code_and_reads_it_once(
    action: CIAction, repo: Path, caplog
):
    """Billing's reason only words the report, so failing to read it is no reason to fail the step."""
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--no-junit", "--fail-on", "never"],
            [],
            final_status=TaskStatus.OUT_OF_BUDGET,
            summary=AristotleAPIError("API request failed with status 503: Service Unavailable", 503),
        )

    assert run.code == EXIT_SUCCESS
    run.fetch_summary.assert_awaited_once()
    assert (
        "Could not fetch the run's summary: API request failed with status 503: Service Unavailable" in caplog.messages
    )
    assert "The run ran out of budget with no property under any of the manifest's ids." in caplog.text


def test_a_run_billing_refuses_for_credits_exits_6(action: CIAction, repo: Path, caplog):
    args = action.parser.parse_args(["--directory", str(repo)], argparse.Namespace(api_key=None))
    refused = AristotleNotProcessedError(
        f"{OUT_OF_CREDITS['message']} {BUY_CREDITS} No run was started, so it is safe to submit it again.",
        402,
    )

    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=refused)),
    ):
        code = action.run(args)

    assert code == EXIT_RATE_LIMITED
    assert caplog.messages[-1] == str(refused)


@pytest.mark.parametrize(
    "error",
    [
        AristotleAPIError("Service unavailable", status_code=503),
        runner.RunnerError("no task to wait on"),
        ValueError("Expecting value: line 1 column 1"),
        KeyError("agent_tasks"),
    ],
    ids=["api error", "no task", "not json", "no tasks key"],
)
async def test_a_summary_that_cannot_be_fetched_leaves_the_verdict_and_says_so(
    action: CIAction, repo: Path, caplog, error: Exception
):
    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(repo), "--no-junit"],
            [
                _declaration("write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
                _declaration("read_when_empty"),
            ],
            summary=error,
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    assert caplog.messages == [f"Could not fetch the run's summary: {error}"]


async def test_a_summary_that_takes_too_long_is_left_out(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    monkeypatch.setattr("aristotlelib.cli.command.ci.SUMMARY_FETCH_SECONDS", 0.05)

    async def stall(_project):
        await asyncio.sleep(1)

    with (
        patch("aristotlelib.cli.command.ci.runner.fetch_summary", side_effect=stall),
        caplog.at_level(logging.WARNING, logger="aristotle"),
    ):
        args = action.parser.parse_args(["--directory", str(repo), "--no-junit"])
        with (
            patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(return_value=_project())),
            patch(
                "aristotlelib.cli.command.ci.runner.wait_for_completion", AsyncMock(return_value=TaskStatus.COMPLETE)
            ),
            patch("aristotlelib.cli.command.ci.runner.fetch_stopped_summary", AsyncMock(return_value=None)),
            patch.object(
                Project,
                "get_declarations",
                AsyncMock(
                    return_value=[
                        _declaration(
                            "write_when_full", DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED
                        )
                    ]
                ),
            ),
        ):
            assert action.preflight(args) is None
            code = await action.run_action(args)

    assert code == EXIT_VERIFICATION_FAILED
    assert caplog.messages[0] == "Could not fetch the run's summary: no answer in 0.05 s"


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_dry_run_counts_only_what_the_run_would_upload(action: CIAction, repo: Path, caplog):
    (repo / "outside.v").symlink_to("/etc/hostname")
    (repo / "dangling.v").symlink_to(repo / "missing.v")
    _commit(repo, "gone.v", "module gone;\nendmodule\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "links")
    (repo / "gone.v").unlink()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert any(m.startswith("Left out 2 symbolic link") for m in caplog.messages)
    assert any(
        m.startswith("Not uploading 1 tracked path(s) that are not files in the checkout") for m in caplog.messages
    )
    assert any(
        re.fullmatch(r"Dry run: would upload 2 files \(\d+ bytes\); checking 2 properties\.", m)
        for m in caplog.messages
    )


@pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])
async def test_an_upload_over_the_size_limit_is_a_usage_error_naming_the_repository(
    action: CIAction, repo: Path, monkeypatch: pytest.MonkeyPatch, caplog, dry_run: list[str]
):
    monkeypatch.setattr("aristotlelib.ci.runner.local_file_utils.MAX_FILE_SIZE_BYTES", 100)
    args = action.parser.parse_args(["--directory", str(repo), "--no-junit", *dry_run])

    with (
        patch.object(Project, "create", AsyncMock()) as create,
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        code = await action.run_action(args)

    assert code == EXIT_USAGE_ERROR
    [message] = caplog.messages
    assert message.startswith(f"The upload of {repo.resolve()} is too large: 2 files (")
    assert "and Aristotle takes at most 0 MB (100 bytes)" in message
    create.assert_not_awaited()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
@pytest.mark.parametrize(("locked", "mode"), [("rtl/sub.v", 0), ("rtl", 0o600)], ids=["unreadable", "locked folder"])
@pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])
async def test_a_tracked_file_ci_cant_read_is_a_usage_error_as_a_repository_it_cant_read_is(
    action: CIAction, repo: Path, caplog, locked: str, mode: int, dry_run: list[str]
):
    """No retry helps: the checkout's permissions are the job's to fix."""
    (repo / "rtl").mkdir()
    _commit(repo, "rtl/sub.v", "module sub;\nendmodule\n")
    args = action.parser.parse_args(["--directory", str(repo), "--no-junit", *dry_run])
    (repo / locked).chmod(mode)
    try:
        with (
            patch.object(Project, "create", AsyncMock()) as create,
            caplog.at_level(logging.ERROR, logger="aristotle"),
        ):
            assert action.preflight(args) is None
            code = await action.run_action(args)
    finally:
        (repo / locked).chmod(0o755)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages == [f"Could not archive {repo.resolve() / 'rtl' / 'sub.v'}: Permission denied."]
    create.assert_not_awaited()


def test_a_dry_run_lists_the_block_the_committed_aristotle_f_describes(action: CIAction, repo: Path, caplog):
    """An aristotle.f in simulator syntax is read as submit reads it, and a generated one goes up in its place."""
    (repo / "inc").mkdir()
    _commit(repo, "inc/defs.vh", "`define W 8\n")
    _commit(repo, "aristotle.f", "-sv\n+incdir+inc\nfifo.v\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()) as submit,
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = action.run(args)

    assert code == EXIT_SUCCESS
    submit.assert_not_awaited()
    assert "Using the Verilog filelist committed at aristotle.f" in caplog.messages
    assert any(m.startswith("A generated aristotle.f goes up in place of the folder's own") for m in caplog.messages)
    assert "aristotle.f, as it goes up:" in caplog.text
    assert "  --single-unit\n  -I inc\n  fifo.v" in caplog.text


def test_only_the_held_back_files_the_block_leaves_out_are_warned_of(action: CIAction, repo: Path, caplog):
    """The block takes a file it needs whatever an ignore rule says, so the warning names only the others."""
    (repo / "gen").mkdir()
    _commit(repo, "gen/defs.vh", "`define W 8\n")
    _commit(repo, "gen/unused.v", "module unused;\nendmodule\n")
    _commit(repo, "fifo.v", '`include "gen/defs.vh"\nmodule fifo;\nendmodule\n')
    _commit(repo, ".gitignore", "gen/\n")
    _commit(repo, "aristotle.f", "fifo.v\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.run(args) == EXIT_SUCCESS

    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        local_file_utils.held_back_warning({Path("gen/unused.v"): ".gitignore:1: gen/"})
    ]


def test_a_block_whose_sources_an_ignore_rule_holds_back_still_goes_up(action: CIAction, repo: Path, caplog):
    """The upload set leaves out every Verilog file here, so without the block nothing would name the design."""
    _commit(repo, ".gitignore", "*.v\n")
    _commit(repo, "aristotle.f", "fifo.v\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.run(args) == EXIT_SUCCESS

    assert "Using the Verilog filelist committed at aristotle.f" in caplog.messages
    assert any(m.startswith("Uploading 1 tracked file") and m.endswith(": fifo.v") for m in caplog.messages)


def test_a_root_aristotle_f_an_ignore_rule_matches_is_read_and_named_in_the_prompt(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _commit(repo, "aristotle.f", "fifo.v\n")
    _commit(repo, ".gitignore", "aristotle.f\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        prompt = _started_block_run(action, repo, tmp_path)

    assert "Using the Verilog filelist committed at aristotle.f" in caplog.messages
    assert "Use aristotle.f as the commands file." in prompt


def _blackboxed_checkout(repo: Path, named: bool = True) -> None:
    """A tracked vendor model, vendor/sram_1p.v, which the root aristotle.f black-boxes, and names when ``named``, with
    a vendor cell no file declares."""
    (repo / "vendor").mkdir()
    _commit(repo, "vendor/sram_1p.v", "module sram_1p;\nendmodule\n")
    _commit(repo, "aristotle.f", "--blackbox sram_1p\n--blackbox rom_8k\nfifo.v\n" + "vendor/sram_1p.v\n" * named)


NAMED = pytest.mark.parametrize("named", [True, False], ids=["named", "in no filelist"])


@NAMED
def test_a_black_box_leaves_its_tracked_file_out_and_is_named_in_the_prompt(
    action: CIAction, repo: Path, tmp_path, named: bool
):
    """The prompt still ends with the run's record."""
    _blackboxed_checkout(repo, named)
    scope_result = action._read_block(repo, scope.resolve_checkout(repo, warn=False))
    checked = manifest.load(repo / manifest.MANIFEST_NAME)

    packaged = runner.package(repo, scope_result, tmp_path / "upload.tar.gz", checked)

    with tarfile.open(tmp_path / "upload.tar.gz", encoding="utf-8") as tar:
        assert sorted(tar.getnames()) == ["aristotle.f", "aristotle.toml", "fifo.v"]
    assert (
        "\n\nUse aristotle.f as the commands file.\nTreat these modules as black boxes with unconstrained outputs; their "
        "sources aren't in the upload: sram_1p, rom_8k.\n"
    ) in packaged.prompt
    assert RunRecord.ending(packaged.prompt) == packaged.record


@NAMED
def test_a_dry_run_says_what_a_black_box_leaves_out_and_asks_in_the_prompt(
    action: CIAction, repo: Path, caplog, named: bool
):
    _blackboxed_checkout(repo, named)
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.run(args) == EXIT_SUCCESS

    assert (
        "Black boxes, which the prompt names, and the files left out for them:\n"
        f"  sram_1p ({Path('repo', 'aristotle.f')}:1): {Path('repo', 'vendor', 'sram_1p.v')}\n"
        f"  rom_8k ({Path('repo', 'aristotle.f')}:2): no file in the upload declares it"
    ) in caplog.messages
    assert any(m.startswith("Dry run: would upload 3 files (") for m in caplog.messages)
    assert (
        "Dry run: would ask in the prompt: Treat these modules as black boxes with unconstrained outputs; their "
        "sources aren't in the upload: sram_1p, rom_8k."
    ) in caplog.messages


@pytest.mark.parametrize(
    ("named", "reason", "fix"),
    [
        (True, "named at {f}:4", "or black-box those too"),
        (
            False,
            "tracked, so it goes up",
            f"black-box those too, or keep the file out of the upload with a rule in {Path('repo', '.gitignore')}",
        ),
    ],
    ids=["named", "in no filelist"],
)
def test_a_tracked_file_sharing_a_black_box_with_another_module_stops(
    action: CIAction, repo: Path, caplog, named: bool, reason: str, fix: str
):
    _blackboxed_checkout(repo, named)
    _commit(repo, "vendor/sram_1p.v", "module sram_1p;\nendmodule\nmodule sram_ctrl;\nendmodule\n")

    assert _dry_run(action, repo, caplog) == EXIT_USAGE_ERROR

    f = Path("repo", "aristotle.f")
    assert caplog.messages[-1] == (
        f"{Path('repo', 'vendor', 'sram_1p.v')} ({reason.format(f=f)}) can't be left out for --blackbox sram_1p "
        f"({f}:1): it also declares sram_ctrl. Move sram_1p to a file of its own, {fix}."
    )


@pytest.mark.parametrize("dry_run", [True, False], ids=["--dry-run", "run"])
async def test_a_root_aristotle_f_of_black_boxes_alone_stops_before_anything_goes_up(
    action: CIAction, repo: Path, caplog, dry_run: bool
):
    """It names no source file, so fifo.v would go up beside an aristotle.f naming none."""
    _commit(repo, "aristotle.f", "--blackbox sram_1p\n")

    run = await _run(action, ["--directory", str(repo), "--no-junit", *(["--dry-run"] if dry_run else [])])

    assert run.code == EXIT_USAGE_ERROR
    run.submit.assert_not_awaited()
    assert caplog.messages[-1] == (
        f"{Path('repo', 'aristotle.f')} names no source file, so Aristotle would elaborate an empty design. Name the "
        "design's sources in it."
    )


@pytest.mark.parametrize("blackbox", ["", "--blackbox sram_1p\n"], ids=["without a black box", "with one"])
def test_only_a_tracked_verilog_file_a_black_box_could_leave_out_is_checked_for_a_credentials_name(
    action: CIAction, repo: Path, monkeypatch, blackbox: str
):
    (repo / "vendor").mkdir()
    _commit(repo, "vendor/sram_1p.v", "module sram_1p;\nendmodule\n")
    _commit(repo, "vendor/notes.txt", "datasheet\n")
    _commit(repo, "aristotle.f", f"{blackbox}fifo.v\n")
    scope_result = scope.resolve_checkout(repo, warn=False)
    checked: list[Path] = []
    is_secret_path = local_file_utils.is_secret_path
    monkeypatch.setattr(
        local_file_utils, "is_secret_path", lambda path, root=None: checked.append(path) or is_secret_path(path, root)
    )

    action._read_block(repo, scope_result)

    assert checked == ([Path("vendor", "sram_1p.v")] if blackbox else [])


def test_a_file_a_black_box_leaves_out_that_an_ignore_rule_holds_back_is_not_warned_of(
    action: CIAction, repo: Path, caplog
):
    """It stays out either way, so the warning's advice on uploading it would mislead."""
    _blackboxed_checkout(repo)
    _commit(repo, "vendor/notes.txt", "datasheet\n")
    _commit(repo, ".gitignore", "vendor/\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.run(args) == EXIT_SUCCESS

    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        local_file_utils.held_back_warning({Path("vendor/notes.txt"): ".gitignore:1: vendor/"})
    ]


async def test_project_reports_a_run_of_a_block_with_a_black_box(action: CIAction, repo: Path, tmp_path: Path):
    """Its record is of the upload without the file the black box leaves out, as this checkout's is."""
    _blackboxed_checkout(repo)
    started = _started_block_run(action, repo, tmp_path)

    (run, _) = await _follow(
        action, ["--directory", str(repo), "--no-junit"], prompt=started, declarations=[_declaration(i) for i in IDS]
    )

    assert run.code == EXIT_SUCCESS


def test_an_ignored_root_aristotle_f_is_not_warned_of_as_held_back(action: CIAction, repo: Path, caplog):
    """It goes up with the block."""
    _commit(repo, "aristotle.f", "fifo.v\n")
    _commit(repo, ".gitignore", "aristotle.f\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.run(args) == EXIT_SUCCESS

    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.parametrize("dry_run", [True, False], ids=["--dry-run", "run"])
def test_a_block_file_that_changes_mid_run_ends_ci_with_its_reason(action: CIAction, repo: Path, caplog, dry_run: bool):
    """Exit 3, as a run that could not be completed, with no traceback."""
    _commit(repo, "aristotle.f", "fifo.v\n")
    argv = ["--directory", str(repo), "--no-junit", *(["--dry-run"] if dry_run else [])]
    args = action.parser.parse_args(argv, argparse.Namespace(api_key=None))
    changed = bundle.BundleError("fifo.v changed while it was being uploaded. Try again.")

    with (
        patch("aristotlelib.cli.api_action.get_api_key", return_value="test-key"),
        patch("aristotlelib.ci.runner.build_tarball", side_effect=changed),
    ):
        assert action.run(args) == EXIT_INFRASTRUCTURE_ERROR

    assert caplog.messages[-1] == str(changed)


def _block_checkout(repo: Path) -> None:
    """A block whose upload isn't the checkout's files: its aristotle.f is generated, fifo.v's include of a header by
    absolute path is rewritten, and that header is one an ignore rule holds back."""
    (repo / "gen").mkdir()
    _commit(repo, "gen/defs.vh", "`define W 8\n")
    _commit(repo, ".gitignore", "gen/\n")
    _commit(repo, "fifo.v", f'`include "{(repo / "gen" / "defs.vh").as_posix()}"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "-sv\n+incdir+gen\nfifo.v\n")


def _started_block_run(action: CIAction, repo: Path, tmp_path: Path, allowed: tuple[str, ...] = ()) -> str:
    """The prompt of a run `aristotle ci` starts on ``repo``'s block, with the folders --allow-untracked names
    ``allowed``, whose record is of the archive it uploads."""
    scope_result = action._read_block(
        repo, scope.resolve_checkout(repo, warn=False), allowed=allowed_folders(repo, allowed)
    )
    checked = manifest.load(repo / manifest.MANIFEST_NAME)
    return runner.package(repo, scope_result, tmp_path / "started.tar.gz", checked).prompt


async def test_project_reports_a_run_of_the_block_this_checkout_would_upload(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """Without a word of the upload it doesn't make."""
    _block_checkout(repo)
    started = _started_block_run(action, repo, tmp_path)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, _) = await _follow(
            action,
            ["--directory", str(repo), "--no-junit"],
            prompt=started,
            declarations=[_declaration(i) for i in IDS],
        )

    assert run.code == EXIT_SUCCESS
    assert not any("Uploading" in m or "aristotle.f" in m for m in caplog.messages)


async def test_project_refuses_a_run_of_the_block_after_a_change_to_a_file_only_the_block_uploads(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _block_checkout(repo)
    started = _started_block_run(action, repo, tmp_path)
    (repo / "gen" / "defs.vh").write_text("`define W 16\n")

    assert (await _refused(action, repo, caplog, started)).startswith(
        "Project test-123's run checks other files than this checkout's, though both are at commit "
    )


async def test_project_refuses_a_block_a_fresh_run_couldnt_upload_before_any_request(
    action: CIAction, repo: Path, caplog
):
    """The checkout can't be the run's then, as a fresh run would stop on it."""
    (repo / "extra.v").write_text("module extra;\nendmodule\n")
    _commit(repo, "aristotle.f", "fifo.v\nextra.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, resolve) = await _follow(action, ["--directory", str(repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    resolve.assert_not_awaited()
    assert "extra.v (named at " in caplog.messages[-1]
    assert "isn't tracked by git, and `aristotle ci` uploads only files git tracks there" in caplog.messages[-1]


async def test_project_ends_with_its_reason_when_a_block_file_changes_as_it_is_compared(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """Exit 3, as a run that could not be completed, with no traceback."""
    _block_checkout(repo)
    started = _started_block_run(action, repo, tmp_path)
    changed = bundle.BundleError("fifo.v changed while it was being uploaded. Try again.")

    with patch("aristotlelib.ci.runner.build_tarball", side_effect=changed):
        (run, _) = await _follow(action, ["--directory", str(repo), "--no-junit"], prompt=started)

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    run.wait.assert_not_awaited()
    assert caplog.messages[-1] == str(changed)


async def test_project_ends_with_exit_2_when_a_block_file_cant_be_read_as_it_is_compared(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """As a fresh run's upload would."""
    _block_checkout(repo)
    started = _started_block_run(action, repo, tmp_path)
    # On Windows with ERROR_ACCESS_DENIED, 5, which tells it from a file another process holds; ignored elsewhere.
    locked = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(repo / "fifo.v"), 5)

    with patch("aristotlelib.ci.runner.build_tarball", side_effect=locked):
        (run, _) = await _follow(action, ["--directory", str(repo), "--no-junit"], prompt=started)

    assert run.code == EXIT_USAGE_ERROR
    run.wait.assert_not_awaited()
    assert caplog.messages[-1] == f"Could not archive {repo / 'fifo.v'}: {os.strerror(errno.EACCES)}."


def _ignoring(repo: Path, rule: str, source: str, filelist: bool = True) -> None:
    """Commit an ignore rule, with the repository's one source at ``source`` and, with ``filelist``, a root aristotle.f
    naming it."""
    if source != "fifo.v":
        (repo / source).parent.mkdir(parents=True, exist_ok=True)
        git(repo, "mv", "fifo.v", source)
        git(repo, "commit", "-qm", "move")
    if filelist:
        _commit(repo, "aristotle.f", f"{source}\n")
    _commit(repo, ".gitignore", f"{rule}\n")


@pytest.mark.parametrize(
    ("rule", "source"), [("*.v", "fifo.v"), ("*", "fifo.v"), ("rtl/", "rtl/fifo.v")], ids=["*.v", "*", "dir/"]
)
def test_a_root_filelist_brings_its_block_past_any_ignore_rule(
    action: CIAction, repo: Path, rule: str, source: str, caplog
):
    """An ignore rule may leave the upload set no source, or no file at all; the block brings its own."""
    _ignoring(repo, rule, source)
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = action.run(args)
    assert code == EXIT_SUCCESS
    assert "Using the Verilog filelist committed at aristotle.f" in caplog.messages
    assert f"The Verilog block's 1 file:\n  {source}  (named at " in caplog.text
    assert any(m.startswith("Dry run: would upload") for m in caplog.messages)


@pytest.mark.parametrize("untracked", [False, True], ids=["no aristotle.f", "an untracked aristotle.f"])
def test_an_ignore_rule_holding_back_everything_still_stops_without_a_root_filelist(
    action: CIAction, repo: Path, caplog, untracked: bool
):
    _ignoring(repo, "*", "fifo.v", filelist=False)
    if untracked:
        (repo / "aristotle.f").write_text("fifo.v\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))
    assert action.run(args) == EXIT_USAGE_ERROR
    assert caplog.messages[-1] == f"No tracked files found in {repo}. Has the repository been checked out?"
    assert (caplog.messages[-2] == UNTRACKED) is untracked


def _blocked(action: CIAction, repo: Path, caplog, *argv: str) -> str:
    """Run a dry run, with ``argv``, that should stop on the block, and return its last message."""
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run", *argv], argparse.Namespace(api_key=None))
    with patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()) as submit:
        code = action.run(args)
    assert code == EXIT_USAGE_ERROR
    submit.assert_not_awaited()
    return caplog.messages[-1]


def test_a_block_file_outside_the_checkout_stops_the_run(action: CIAction, repo: Path, tmp_path: Path, caplog):
    """ci uploads only files git tracks, so a pull request can't make it send one from the build machine."""
    (tmp_path / "wa").mkdir()
    (tmp_path / "wa" / "core.v").write_text("module core;\nendmodule\n")
    _commit(repo, "aristotle.f", f"{(tmp_path / 'wa' / 'core.v').as_posix()}\nfifo.v\n")
    message = _blocked(action, repo, caplog)
    assert message.endswith(
        f"(named at {Path('repo', 'aristotle.f')}:1) is outside the folder the step uploads, and `aristotle ci` uploads "
        "only files git tracks there. Commit the file inside that folder and name it from there, name a folder that "
        "holds it with --allow-untracked, or submit the block with `aristotle submit`."
    )


def test_ci_expands_no_environment_variable(action: CIAction, repo: Path, monkeypatch, caplog):
    """A define could otherwise carry a secret from the job's environment into the upload."""
    monkeypatch.setenv("JOB_SECRET", "placeholder-not-a-secret")
    _commit(repo, "aristotle.f", "+define+K=$JOB_SECRET\nfifo.v\n")
    message = _blocked(action, repo, caplog)
    assert message == (
        f"{Path('repo', 'aristotle.f')}:1: $JOB_SECRET isn't expanded, since `aristotle ci` expands no environment "
        "variable in aristotle.f, so a change can't send the job's environment"
    )
    assert "placeholder-not-a-secret" not in caplog.text


@pytest.mark.parametrize("where", ["outside", "untracked", "git", "credential"])
def test_a_filelist_ci_cant_upload_from_is_refused_before_it_is_read(
    action: CIAction, repo: Path, tmp_path: Path, where: str, caplog
):
    """A nested filelist is checked like a block file before it is read, so its content never reaches the upload or
    the log."""
    content = "+define+LEAK=placeholder-filelist-value\n"
    if where == "outside":
        (tmp_path / "defs.f").write_text(content)
        line, problem = f"-f {(tmp_path / 'defs.f').as_posix()}", "is outside the folder the step uploads"
    elif where == "untracked":
        (repo / "workspace.f").write_text(content)
        line, problem = "-F workspace.f", "isn't tracked by git"
    elif where == "git":
        line, problem = "-f .git/info/exclude", "is inside a .git folder"
    else:
        (repo / "gha-creds-0a1b2c.json").write_text('{"token": "placeholder-not-a-token"}\n')
        line, problem = "-f gha-creds-*.json", "isn't tracked by git"
    _commit(repo, "aristotle.f", f"{line}\nfifo.v\n")
    message = _blocked(action, repo, caplog)
    if where == "git":
        assert message.endswith("is inside a .git folder, which is never uploaded.")
    else:
        assert f"{problem}, and `aristotle ci` reads only filelists git tracks there" in message
        advice = "Commit the file inside that folder and name it from there," if where == "outside" else "Commit it,"
        # No folder --allow-untracked can take holds the folder the step uploads, or one above it.
        assert message.endswith(f"there. {advice} or submit the block with `aristotle submit`.")
    assert "placeholder" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_root_filelist_committed_as_a_link_out_of_the_checkout_is_refused(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    (tmp_path / "outside.f").write_text("+define+LEAK=placeholder-root-value\nfifo.v\n")
    (repo / "aristotle.f").symlink_to(tmp_path / "outside.f")
    git(repo, "add", "aristotle.f")
    git(repo, "commit", "-qm", "link")
    message = _blocked(action, repo, caplog)
    assert message.startswith(
        f"{Path('repo', 'aristotle.f')} is a link that leads outside the folder the step uploads, and `aristotle ci` "
        "reads only filelists git tracks there."
    )
    assert message.endswith("Commit what the link leads to in its place, or submit the block with `aristotle submit`.")
    assert "placeholder" not in caplog.text


def test_an_untracked_credential_in_the_workspace_stops_the_run(action: CIAction, repo: Path, caplog):
    """A credential file an earlier step wrote into the checkout, named by a glob, isn't tracked, so it stops."""
    (repo / "gha-creds-0a1b2c.json").write_text('{"type": "service_account"}\n')
    _commit(repo, "aristotle.f", "fifo.v\ngha-creds-*.json\n")
    message = _blocked(action, repo, caplog)
    assert "gha-creds-0a1b2c.json (named at" in message
    assert "isn't tracked by git, and `aristotle ci` uploads only files git tracks there" in message


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("target", ["a .git folder", "a bare repository"])
def test_a_tracked_link_into_a_git_directory_outside_is_refused_for_it(
    action: CIAction, repo: Path, tmp_path: Path, target: str, caplog
):
    """Whatever the git directory is named, so the refusal never advises committing what the link leads to."""
    if target == "a .git folder":
        (tmp_path / "other").mkdir()
        git(tmp_path / "other", "init", "-q")
        destination = tmp_path / "other" / ".git" / "config"
    else:
        git(tmp_path, "init", "-q", "--bare", "other.git")
        destination = tmp_path / "other.git" / "config"
    (repo / "cfg.vh").symlink_to(destination)
    git(repo, "add", "cfg.vh")
    _commit(repo, "fifo.v", '`include "cfg.vh"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    message = _blocked(action, repo, caplog)
    assert message.endswith(
        "cfg.vh (included at " + str(Path("repo", "fifo.v")) + ":1) is inside a .git folder, which is never uploaded."
    )


def test_an_untracked_credential_in_the_folder_is_refused_as_one(action: CIAction, repo: Path, caplog):
    """Named before the tracked-only rule, so the refusal never advises committing it."""
    (repo / ".env").write_text("TOKEN=placeholder-inside\n")
    _commit(repo, "aristotle.f", "fifo.v\n.env\n")
    message = _blocked(action, repo, caplog)
    assert "is named like a credential, and such files are never uploaded." in message
    assert "Commit" not in message
    assert "placeholder" not in caplog.text


@pytest.mark.parametrize("how", ["included", "upper case", "linked", "named link", "outside", "outside link"])
def test_a_credential_inside_a_git_folder_is_refused_for_the_folder(
    action: CIAction, repo: Path, tmp_path: Path, how: str, caplog
):
    """As submit does: renaming it wouldn't help, so the .git folder, in any case, is the reason given, as named or
    where a link leads, inside the folder or outside it."""
    if "link" in how and os.name == "nt":
        pytest.skip("symlinks need privileges on Windows")
    (tmp_path / "gitdir").mkdir()
    (tmp_path / "gitdir" / "deploy.key").write_text("placeholder-key\n")
    if how.startswith("outside"):
        if how == "outside link":
            (tmp_path / "bar").mkdir()
            (tmp_path / "bar" / ".git").symlink_to(tmp_path / "gitdir")
            outside = tmp_path / "bar" / ".git" / "deploy.key"
        else:
            (tmp_path / ".git").mkdir()
            outside = tmp_path / ".git" / "deploy.key"
            outside.write_text("placeholder-key\n")
        _commit(repo, "aristotle.f", f"fifo.v\n{outside.as_posix()}\n")
    else:
        if how == "named link":
            (repo / "vendor").mkdir()
            (repo / "vendor" / ".git").symlink_to(tmp_path / "gitdir")
            name = "vendor/.git/deploy.key"
        elif how == "upper case":
            (repo / ".GIT").mkdir(exist_ok=True)
            (repo / ".GIT" / "deploy.key").write_text("placeholder-key\n")
            name = ".GIT/deploy.key"
        else:
            (repo / ".git" / "deploy.key").write_text("placeholder-key\n")
            name = ".git/deploy.key"
            if how == "linked":
                (repo / "cfg.vh").symlink_to(repo / ".git" / "deploy.key")
                git(repo, "add", "cfg.vh")
                name = "cfg.vh"
        _commit(repo, "fifo.v", f'`include "{name}"\nmodule fifo;\nendmodule\n')
        _commit(repo, "aristotle.f", "fifo.v\n")
    assert _blocked(action, repo, caplog).endswith("is inside a .git folder, which is never uploaded.")
    assert "placeholder" not in caplog.text


def test_an_include_of_git_config_stops_the_run(action: CIAction, repo: Path, caplog):
    """.git/config can hold the job's token, so an include reaching it stops the run."""
    _commit(repo, "fifo.v", '`include ".git/config"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    assert "is inside a .git folder, which is never uploaded" in _blocked(action, repo, caplog)


@pytest.mark.skipif(not os.path.isfile("/proc/self/environ"), reason="needs Linux's /proc")
def test_an_include_of_the_process_environment_stops_the_run(action: CIAction, repo: Path, caplog):
    """The job's environment holds its keys, so a file in /proc never goes up, and no advice leads to it."""
    _commit(repo, "fifo.v", '`include "/proc/self/environ"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    assert _blocked(action, repo, caplog).endswith(
        f"environ (included at {Path('repo', 'fifo.v')}:1) is in /proc, which is never uploaded."
    )


def test_a_committed_aristotle_f_naming_a_missing_file_stops_the_run(action: CIAction, repo: Path, caplog):
    _commit(repo, "aristotle.f", "fifo.v\nmissing.v\n")

    assert (
        _blocked(action, repo, caplog) == f"{Path('repo', 'aristotle.f')}:2: {Path('repo', 'missing.v')}: no such file"
    )


DRY_RUN = pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])


@DRY_RUN
async def test_the_first_line_of_aristotle_f_ci_cant_read_stops_it_before_anything_goes_up(
    action: CIAction, repo: Path, caplog, dry_run: list[str]
):
    _commit(repo, "aristotle.f", "fifo.v\n--frobnicate\nmissing.v\n")

    run = await _run(action, ["--directory", str(repo), *dry_run])

    assert run.code == EXIT_USAGE_ERROR
    run.submit.assert_not_awaited()
    assert caplog.messages[-1] == f"{Path('repo', 'aristotle.f')}:2: --frobnicate is not an option Aristotle knows"


@DRY_RUN
async def test_an_aristotle_f_that_cant_be_read_stops_ci_naming_it_alone(
    action: CIAction, repo: Path, caplog, dry_run: list[str]
):
    """It is the repository's, not the command line's."""
    _commit(repo, "aristotle.f", "fifo.v\n")
    (repo / "aristotle.f").chmod(0)
    try:
        if os.access(repo / "aristotle.f", os.R_OK):
            pytest.skip("running as a user who can read any file")
        run = await _run(action, ["--directory", str(repo), *dry_run])
    finally:
        (repo / "aristotle.f").chmod(0o644)

    assert run.code == EXIT_USAGE_ERROR
    run.submit.assert_not_awaited()
    assert caplog.messages[-1] == f"Can't read {Path('repo', 'aristotle.f')}: Permission denied"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
async def test_an_untracked_root_aristotle_f_linked_into_a_folder_it_cant_enter_is_named_too(
    action: CIAction, repo: Path, caplog
):
    target = repo.parent / "locked" / "top.f"
    target.parent.mkdir()
    target.write_text("fifo.v\n")
    (repo / "aristotle.f").symlink_to(target)
    target.parent.chmod(0o600)
    try:
        with caplog.at_level(logging.INFO, logger="aristotle"):
            run = await _run(action, ["--directory", str(repo), "--dry-run"])
    finally:
        target.parent.chmod(0o700)

    assert run.code == EXIT_SUCCESS
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [UNTRACKED]


@DRY_RUN
@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
async def test_a_root_aristotle_f_git_doesnt_track_is_named_and_stays_out(
    action: CIAction, repo: Path, caplog, dry_run: list[str], ignored: bool
):
    if ignored:
        _commit(repo, ".gitignore", "aristotle.f\n")
    (repo / "aristotle.f").write_text("fifo.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), *dry_run], [_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [UNTRACKED]
    if dry_run:
        assert "No Verilog filelist is uploaded. Aristotle will infer the build configuration from the sources." in (
            caplog.messages
        )
        run.submit.assert_not_awaited()
    else:
        scope_result = run.submit.await_args.args[1]
        assert scope_result.block is None
        assert Path("aristotle.f") not in scope_result.upload_files


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize(
    ("target", "problem"),
    [
        ("outside", "is a link that leads outside the folder the step uploads"),
        ("untracked", "leads to a file git doesn't track"),
        ("secret", "leads to a file named like a credential"),
    ],
)
def test_a_tracked_link_cant_carry_a_file_past_the_tracked_only_rule(
    action: CIAction, repo: Path, tmp_path: Path, target: str, problem: str, caplog
):
    """A link git tracks still has to lead to a tracked file in the folder, not named like a credential."""
    if target == "outside":
        (tmp_path / "secret.txt").write_text("TOKEN\n")
        destination = tmp_path / "secret.txt"
    elif target == "untracked":
        (repo / "workspace-creds.json").write_text("{}\n")
        destination = repo / "workspace-creds.json"
    else:
        (repo / ".env").write_text("TOKEN=x\n")
        git(repo, "add", "-f", ".env")
        destination = repo / ".env"
    (repo / "cfg.vh").symlink_to(destination)
    git(repo, "add", "cfg.vh")
    _commit(repo, "fifo.v", '`include "cfg.vh"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    message = _blocked(action, repo, caplog)
    assert f"cfg.vh (included at {Path('repo', 'fifo.v')}:1) {problem}" in message
    if target == "outside":
        assert message.endswith(
            "Commit what the link leads to in its place, or submit the block with `aristotle submit`."
        )


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_file_reached_through_a_linked_folder_names_the_link(action: CIAction, repo: Path, tmp_path: Path, caplog):
    """The file itself isn't the link here, so the refusal says which folder on its path leads out."""
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "core.v").write_text("module core;\nendmodule\n")
    (repo / "rtl").symlink_to(tmp_path / "shared")
    git(repo, "add", "rtl")
    _commit(repo, "aristotle.f", "fifo.v\nrtl/core.v\n")
    message = _blocked(action, repo, caplog)
    assert message.endswith(
        f"{Path('repo', 'rtl', 'core.v')} (named at {Path('repo', 'aristotle.f')}:2) is reached through "
        f"{Path('repo', 'rtl')}, a link that leads outside the folder the step uploads, and `aristotle ci` uploads only "
        "files git tracks there. Commit what the link leads to in its place, name a folder that holds that with "
        "--allow-untracked, or submit the block with `aristotle submit`."
    )


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize(
    ("how", "problem"),
    [("named", "is named like a credential"), ("linked", "leads to a file named like a credential")],
)
def test_a_credential_outside_the_folder_is_refused_as_one(
    action: CIAction, repo: Path, tmp_path: Path, how: str, problem: str, caplog
):
    """Named first, so the refusal never advises committing it, under its own name or a link's."""
    (tmp_path / ".env").write_text("TOKEN=placeholder-outside\n")
    if how == "named":
        _commit(repo, "aristotle.f", f"fifo.v\n{(tmp_path / '.env').as_posix()}\n")
    else:
        (repo / "cfg.vh").symlink_to(tmp_path / ".env")
        git(repo, "add", "cfg.vh")
        _commit(repo, "fifo.v", '`include "cfg.vh"\nmodule fifo;\nendmodule\n')
        _commit(repo, "aristotle.f", "fifo.v\n")
    message = _blocked(action, repo, caplog)
    assert f"{problem}, and such files are never uploaded." in message
    assert "Commit" not in message
    assert "placeholder" not in caplog.text


def test_an_untracked_block_file_is_refused_before_its_includes_are_read(action: CIAction, repo: Path, caplog):
    """An untracked file's own includes never reach the log: the file is refused before it is read."""
    (repo / "build").mkdir()
    (repo / "build" / "gen.vh").write_text('`include "../.git/placeholder-from-untracked"\n')
    (repo / ".git" / "placeholder-from-untracked").write_text("x\n")
    _commit(repo, "fifo.v", '`include "build/gen.vh"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    message = _blocked(action, repo, caplog)
    assert f"gen.vh (included at {Path('repo', 'fifo.v')}:1) isn't tracked by git" in message
    assert "placeholder" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_tracked_file_through_a_folder_link_goes_up(action: CIAction, repo: Path, caplog):
    """git lists no path through a linked folder, so a file reached through one counts as tracked by its target."""
    (repo / "rtl").mkdir()
    _commit(repo, "rtl/core.v", "module core;\nendmodule\n")
    (repo / "ip").symlink_to(repo / "rtl")
    git(repo, "add", "ip")
    _commit(repo, "aristotle.f", "ip/core.v\nfifo.v\n")
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run"], argparse.Namespace(api_key=None))

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = action.run(args)

    assert code == EXIT_SUCCESS
    assert "  ip/core.v  (named at" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_link_into_a_credential_folder_is_refused_with_advice_to_move(action: CIAction, repo: Path, caplog):
    """A tracked file in a folder that holds credentials doesn't go up through a link either."""
    (repo / ".env").mkdir()
    _commit(repo, ".env/x.vh", "`define X 1\n")
    (repo / "cfg.vh").symlink_to(repo / ".env" / "x.vh")
    git(repo, "add", "cfg.vh")
    _commit(repo, "fifo.v", '`include "cfg.vh"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "fifo.v\n")
    assert _blocked(action, repo, caplog).endswith(
        "leads into a folder that holds credentials, and such files are never uploaded. Leave it out of the block."
    )


@pytest.mark.parametrize("folder", [".docker", ".env"])
def test_a_block_file_in_a_folder_that_holds_credentials_is_refused(action: CIAction, repo: Path, caplog, folder: str):
    """As the upload leaves such a folder out, whatever its files are called."""
    (repo / folder).mkdir()
    _commit(repo, f"{folder}/regs.v", "module regs;\nendmodule\n")
    _commit(repo, "aristotle.f", f"fifo.v\n{folder}/regs.v\n")
    assert _blocked(action, repo, caplog).endswith(
        "is in a folder that holds credentials, and such files are never uploaded. Leave it out of the block."
    )


@pytest.mark.parametrize("parent", [".env.d", ".git"])
def test_a_checkout_under_a_folder_named_like_a_credential_still_runs(
    action: CIAction, tmp_path: Path, parent: str, caplog
):
    """Only folders inside the checkout count against a file, not the ones it sits under."""
    root = tmp_path / parent / "repo"
    root.mkdir(parents=True)
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    (root / "fifo.v").write_text("module fifo;\nendmodule\n")
    (root / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (root / "aristotle.f").write_text("-sv\nfifo.v\n")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "initial")
    args = action.parser.parse_args(["--directory", str(root), "--dry-run"], argparse.Namespace(api_key=None))

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = action.run(args)

    assert code == EXIT_SUCCESS
    assert "aristotle.f, as it goes up:" in caplog.text


def _generated(repo: Path, tmp_path: Path) -> Path:
    """A block whose aristotle.f names fifo.v and gen/regs.v, a source the build writes, which an ignore rule keeps
    untracked, and whose -I folder is ../shared, outside the checkout, with the header regs.v includes; that folder."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "defs.vh").write_text("`define W 8\n")
    (repo / "gen").mkdir()
    (repo / "gen" / "regs.v").write_text('`include "defs.vh"\nmodule regs;\nendmodule\n')
    _commit(repo, ".gitignore", "gen/\n")
    _commit(repo, "aristotle.f", "+incdir+../shared\nfifo.v\ngen/regs.v\n")
    return shared


ALLOWED = ("--allow-untracked", "repo/gen", "--allow-untracked", "shared")
"""The folders _generated()'s block needs named, from the current directory, which holds the repository."""


def _dry_run(action: CIAction, repo: Path, caplog, *argv: str) -> int:
    args = action.parser.parse_args(["--directory", str(repo), "--dry-run", *argv], argparse.Namespace(api_key=None))
    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock()) as submit,
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = action.run(args)
    submit.assert_not_awaited()
    return code


def test_allow_untracked_lists_each_file_it_lets_through_with_its_folder(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """A generated source and a shared header go up, each named with the folder that lets it through, and not as a
    tracked file an ignore rule holds back."""
    shared = _generated(repo, tmp_path)

    assert _dry_run(action, repo, caplog, *ALLOWED) == EXIT_SUCCESS

    width = len("_ext/shared/defs.vh")
    assert (
        "Uploading 2 files git doesn't track in the folder the step uploads, which --allow-untracked lets through:\n"
        f"  {'gen/regs.v'.ljust(width)}  (--allow-untracked repo/gen)\n"
        f"  _ext/shared/defs.vh <- {shared / 'defs.vh'}  (--allow-untracked shared)"
    ) in caplog.messages
    assert f"  _ext/shared/defs.vh <- {shared / 'defs.vh'}  (included at " in caplog.text
    assert not any("tracked file" in m for m in caplog.messages)


def test_allow_untracked_uploads_a_shared_file_under_ext(action: CIAction, repo: Path, tmp_path: Path):
    """As submit uploads a file from outside its folder, with the generated aristotle.f naming its -I folder there."""
    _generated(repo, tmp_path)
    scope_result = action._read_block(
        repo, scope.resolve_checkout(repo, warn=False), allowed=allowed_folders(repo, ["repo/gen", "shared"])
    )

    runner.package(repo, scope_result, tmp_path / "upload.tar.gz", manifest.load(repo / manifest.MANIFEST_NAME))

    with tarfile.open(tmp_path / "upload.tar.gz") as tar:
        names = sorted(tar.getnames())
        generated = tar.extractfile("aristotle.f")
        assert generated is not None
        lines = generated.read().decode().splitlines()
    assert names == [".gitignore", "_ext/shared/defs.vh", "aristotle.f", "aristotle.toml", "fifo.v", "gen/regs.v"]
    assert "-I _ext/shared" in lines
    assert lines[-2:] == ["fifo.v", "gen/regs.v"]
    assert scope_result.allowed == {"gen/regs.v", "_ext/shared/defs.vh"}


@pytest.mark.parametrize("allowed", [False, True], ids=["", "--allow-untracked"])
@pytest.mark.parametrize(("folder", "sibling"), WILDCARD_FOLDERS)
def test_a_checkout_whose_path_holds_a_wildcard_uploads_only_its_own_block(
    action: CIAction, repo: Path, tmp_path: Path, caplog, folder: str, sibling: str, allowed: bool
):
    """Not the block of a sibling folder that the path matches as a pattern, even one --allow-untracked names."""
    checkout = repo.rename(tmp_path / folder)
    _commit(checkout, "aristotle.f", "fifo.v\n")
    (tmp_path / sibling).mkdir()
    (tmp_path / sibling / "core.v").write_text("module core;\nendmodule\n")
    (tmp_path / sibling / "aristotle.f").write_text("core.v\n")

    assert _dry_run(action, checkout, caplog, *(["--allow-untracked", sibling] if allowed else [])) == EXIT_SUCCESS

    assert (
        f"The Verilog block's 1 file:\n  fifo.v  (named at {Path(folder, 'aristotle.f')}:1)\n"
        "aristotle.f goes up as it is."
    ) in caplog.messages
    assert any(m.startswith("Dry run: would upload 3 files (") for m in caplog.messages)


@pytest.mark.skipif(os.name == "nt", reason="Windows names can't hold ?")
def test_a_block_file_whose_path_holds_a_wildcard_stops_the_step_naming_it(action: CIAction, repo: Path, caplog):
    """The generated aristotle.f would name it by a pattern, which the server could match to other files."""
    (repo / "a?b").mkdir()
    _commit(repo, "a?b/fifo.v", "module fifo;\nendmodule\n")
    _commit(repo, "aristotle.f", "a?b/fifo.v\n")

    assert _dry_run(action, repo, caplog) == EXIT_USAGE_ERROR

    named = filelist.shown(repo / "aristotle.f")
    assert any(m.startswith(f'a?b/fifo.v ({named}:1) has "?" in its path') for m in caplog.messages)


def test_without_allow_untracked_a_generated_file_stops_the_run_naming_it(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _generated(repo, tmp_path)

    assert _blocked(action, repo, caplog) == (
        f"{Path('repo', 'gen', 'regs.v')} (named at {Path('repo', 'aristotle.f')}:3) isn't tracked by git, and "
        "`aristotle ci` uploads only files git tracks there. Commit it, name a folder that holds it with "
        "--allow-untracked, or submit the block with `aristotle submit`."
    )


def test_a_file_no_folder_allow_untracked_names_holds_still_stops_the_run(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _generated(repo, tmp_path)

    assert _blocked(action, repo, caplog, "--allow-untracked", "repo/gen") == (
        f"{Path('shared', 'defs.vh')} (included at {Path('repo', 'gen', 'regs.v')}:1) is outside the folder the step "
        "uploads, and no folder --allow-untracked names holds it. Commit the file inside that folder and name it from "
        "there, name a folder that holds it with --allow-untracked, or submit the block with `aristotle submit`."
    )


def test_allow_untracked_reads_a_filelist_in_a_named_folder_and_says_so(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """Once, though it is named twice."""
    shared = _generated(repo, tmp_path)
    (shared / "shared.f").write_text("+define+SHARED\n")
    _commit(
        repo, "aristotle.f", "+incdir+../shared\n-f ../shared/shared.f\n-f ../shared/shared.f\nfifo.v\ngen/regs.v\n"
    )

    assert _dry_run(action, repo, caplog, *ALLOWED) == EXIT_SUCCESS

    assert (
        "Reading 1 filelist git doesn't track in the folder the step uploads, which --allow-untracked lets through:\n"
        f"  {Path('shared', 'shared.f')}  (--allow-untracked shared)"
    ) in caplog.text
    assert "  -D SHARED\n" in caplog.text


@pytest.mark.parametrize(
    ("folder", "problem"),
    [
        ("repo/missing", "--allow-untracked repo/missing: {repo}{sep}missing doesn't exist."),
        ("repo/fifo.v", "--allow-untracked repo/fifo.v: {repo}{sep}fifo.v is not a folder."),
        (
            "repo",
            "--allow-untracked repo is the folder the step uploads, {repo}, which may hold files git doesn't track",
        ),
        (".", "--allow-untracked . holds the folder the step uploads, {repo}, which may hold files git doesn't track"),
    ],
    ids=["missing", "a file", "the folder", "above it"],
)
def test_a_folder_allow_untracked_cant_take_stops_the_run_before_the_block_is_read(
    action: CIAction, repo: Path, folder: str, problem: str, caplog
):
    """Naming the folder the step uploads, or one that holds it, would let any untracked file in it go up, such as a
    credential an earlier step wrote there."""
    _commit(repo, "aristotle.f", "fifo.v\n")

    message = _blocked(action, repo, caplog, "--allow-untracked", folder)

    assert message.startswith(problem.format(repo=repo, sep=os.sep))
    assert "Using the Verilog filelist" not in caplog.text


def test_allow_untracked_names_no_empty_folder(action: CIAction, capsys):
    with pytest.raises(SystemExit) as exited:
        action.parser.parse_args(["--allow-untracked", ""])

    assert exited.value.code == EXIT_USAGE_ERROR
    assert "argument --allow-untracked: names no folder" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("target", ["elsewhere", "root"])
def test_a_folder_allow_untracked_reaches_through_a_link_stops_the_run(
    action: CIAction, repo: Path, tmp_path: Path, target: str, caplog
):
    """A change could commit the link and point it anywhere, as at the file system's root."""
    destination = tmp_path / "elsewhere" if target == "elsewhere" else Path(os.path.abspath(os.sep))
    destination.mkdir(exist_ok=True)
    (repo / "gen").symlink_to(destination)
    _commit(repo, "aristotle.f", "fifo.v\n")

    assert _blocked(action, repo, caplog, "--allow-untracked", "repo/gen") == (
        f"--allow-untracked repo/gen: {repo / 'gen'} is reached through a link, to {destination}. Name the folder by the "
        "path it leads to instead."
    )


@pytest.mark.parametrize("where", ["aristotle.f", "aristotle.toml", "environment"])
def test_nothing_but_the_command_line_names_a_folder_for_allow_untracked(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch, where: str, caplog
):
    """A change can edit the repository's files, and a variable could come from elsewhere than the job's command."""
    _generated(repo, tmp_path)
    if where == "aristotle.f":
        _commit(repo, "aristotle.f", "--allow-untracked gen\n+incdir+../shared\nfifo.v\ngen/regs.v\n")
        problem = f"{Path('repo', 'aristotle.f')}:1: --allow-untracked is not an option Aristotle knows"
    elif where == "aristotle.toml":
        _commit(repo, manifest.MANIFEST_NAME, f'{MANIFEST}\n[check]\nallow_untracked = ["gen", "../shared"]\n')
        problem = "check.allow_untracked: unknown key"
    else:
        monkeypatch.setenv("ARISTOTLE_ALLOW_UNTRACKED", "gen")
        problem = "isn't tracked by git, and `aristotle ci` uploads only files git tracks there."
    action = _action()

    assert problem in _blocked(action, repo, caplog)


@pytest.mark.parametrize(
    "folders", [("repo/gen",), ("repo/gen", "repo/.git")], ids=["a generated folder", "the .git folder"]
)
def test_allow_untracked_never_lets_git_config_through(action: CIAction, repo: Path, folders: tuple[str, ...], caplog):
    """.git/config can hold the job's token, whichever folder --allow-untracked names."""
    (repo / "gen").mkdir()
    (repo / "gen" / "regs.v").write_text('`include "../.git/config"\nmodule regs;\nendmodule\n')
    _commit(repo, ".gitignore", "gen/\n")
    _commit(repo, "aristotle.f", "fifo.v\ngen/regs.v\n")

    message = _blocked(action, repo, caplog, *[arg for folder in folders for arg in ("--allow-untracked", folder)])

    assert message == (
        f"{Path('repo', '.git', 'config')} (included at {Path('repo', 'gen', 'regs.v')}:1) is inside a .git folder, "
        "which is never uploaded."
    )


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        (".git/config", "is inside a .git folder"),
        ("gen/.env", "is named like a credential"),
        ("gen/.ssh/id_work", "is in a folder that holds credentials"),
    ],
)
def test_a_folder_allow_untracked_names_lifts_only_gits_not_tracking_a_file(repo: Path, name: str, problem: str):
    """Before the file is read, whatever folder holds it."""
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).touch()
    (repo / "gen").mkdir(exist_ok=True)
    allowed = allowed_folders(repo, ["repo/gen", "repo/.git"])

    assert _block_problem(repo, scope.tracked_paths(repo), allowed, repo / name) == (problem, None)


def test_allow_untracked_never_lets_through_a_credential_an_earlier_step_wrote_in_the_workspace(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """It isn't in a folder --allow-untracked names, which can't be the folder the step uploads."""
    _generated(repo, tmp_path)
    (repo / "gha-creds-0a1b2c.json").write_text('{"token": "placeholder-not-a-token"}\n')
    _commit(repo, "aristotle.f", "+incdir+../shared\nfifo.v\ngen/regs.v\ngha-creds-*.json\n")

    message = _blocked(action, repo, caplog, *ALLOWED)

    assert message == (
        f"{Path('repo', 'gha-creds-0a1b2c.json')} (named at {Path('repo', 'aristotle.f')}:4) isn't tracked by git, and "
        "no folder --allow-untracked names holds it. Commit it, or submit the block with `aristotle submit`."
    )
    assert "placeholder" not in caplog.text


@pytest.mark.parametrize(
    ("name", "problem"),
    [
        ("credentials.json", "is named like a credential"),
        (".docker/config.json", "is in a folder that holds credentials"),
    ],
)
@pytest.mark.parametrize("folder", ["gen", "../shared"])
def test_allow_untracked_never_lets_a_credential_through_from_a_folder_it_names(
    action: CIAction, repo: Path, tmp_path: Path, name: str, problem: str, folder: str, caplog
):
    shared = _generated(repo, tmp_path)
    credential = (repo / "gen" if folder == "gen" else shared) / name
    credential.parent.mkdir(exist_ok=True)
    credential.write_text('{"auths": "placeholder-not-a-token"}\n')
    _commit(repo, "aristotle.f", f"+incdir+../shared\nfifo.v\ngen/regs.v\n{folder}/{name}\n")

    message = _blocked(action, repo, caplog, *ALLOWED)

    assert message.endswith(f"{problem}, and such files are never uploaded. Leave it out of the block.")
    assert "placeholder" not in caplog.text


@pytest.mark.parametrize("value", NEVER_READ.values(), ids=NEVER_READ.keys())
@pytest.mark.parametrize("route", ["aristotle.f", "include", "aristotle.f with --allow-untracked"])
def test_a_path_never_read_refuses_stops_the_run_before_anything_looks_it_up(
    action: CIAction, repo: Path, tmp_path: Path, no_lookup_of, value: str, route: str, caplog
):
    """A change can name one in aristotle.f or an include; on a Windows runner, a lookup would reach the computer."""
    allowed: tuple[str, ...] = ()
    if route == "include":
        _commit(repo, "fifo.v", f'`include "{value}"\nmodule fifo;\nendmodule\n')
        _commit(repo, "aristotle.f", "fifo.v\n")
        expected = f"{Path('repo', 'fifo.v')}:1 includes {filelist.never_read(value)}."
    else:
        if route == "aristotle.f with --allow-untracked":
            _generated(repo, tmp_path)
            allowed = ALLOWED
        _commit(repo, "aristotle.f", f"+incdir+../shared\nfifo.v\n'{value}'\n")
        expected = f"{Path('repo', 'aristotle.f')}:3: the file named is {filelist.never_read(value)}"
    no_lookup_of(UNREACHABLE_HOST)

    assert _blocked(action, repo, caplog, *allowed) == expected


@pytest.mark.parametrize("value", NEVER_READ.values(), ids=NEVER_READ.keys())
def test_a_folder_allow_untracked_names_by_a_path_never_read_refuses_stops_the_run_before_it_is_looked_up(
    action: CIAction, repo: Path, no_lookup_of, value: str, caplog
):
    """The command line is the job's own, but no file in such a folder could pass the filelist reader."""
    _commit(repo, "aristotle.f", "fifo.v\n")
    no_lookup_of(UNREACHABLE_HOST)

    assert _blocked(action, repo, caplog, "--allow-untracked", value) == (
        f"--allow-untracked names {filelist.never_read(value)}."
    )
    assert "Using the Verilog filelist" not in caplog.text


@pytest.mark.skipif(not os.path.isfile("/proc/self/environ"), reason="needs Linux's /proc")
@pytest.mark.parametrize("how", ["named", "linked", "a magic link", "a magic link with two slashes"])
def test_allow_untracked_never_lets_the_process_environment_through(
    action: CIAction, repo: Path, monkeypatch, how: str, caplog
):
    """Not from /proc named as a folder, nor through a link in a named folder, nor by a /proc link that leads into
    one, which spelled with two slashes is a network path's form: the job's environment holds its keys."""
    monkeypatch.setenv("JOB_SECRET", "placeholder-environ-value")
    (repo / "gen").mkdir()
    if how == "named":
        include, folders = "/proc/self/environ", ("repo/gen", "/proc")
        problem = f"environ (included at {Path('repo', 'gen', 'regs.v')}:1) is in /proc, which is never uploaded."
    elif how.startswith("a magic link"):
        (repo / "gen" / "token.vh").write_text("`define TOKEN placeholder-in-gen\n")
        include, folders = "/proc/self/cwd/repo/gen/token.vh", ("repo/gen",)
        problem = f"token.vh (included at {Path('repo', 'gen', 'regs.v')}:1) is in /proc, which is never uploaded."
        if how.endswith("two slashes"):
            include = f"/{include}"
            problem = f"{Path('repo', 'gen', 'regs.v')}:1 includes {filelist.never_read(include)}."
    else:
        (repo / "gen" / "env.vh").symlink_to("/proc/self/environ")
        include, folders = "env.vh", ("repo/gen",)
        problem = (
            f"{Path('repo', 'gen', 'env.vh')} (included at {Path('repo', 'gen', 'regs.v')}:1) leads into /proc, which "
            "is never uploaded."
        )
    (repo / "gen" / "regs.v").write_text(f'`include "{include}"\nmodule regs;\nendmodule\n')
    _commit(repo, ".gitignore", "gen/\n")
    _commit(repo, "aristotle.f", "fifo.v\ngen/regs.v\n")

    message = _blocked(action, repo, caplog, *[arg for folder in folders for arg in ("--allow-untracked", folder)])

    assert message.endswith(problem)
    assert "placeholder" not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such folders")
@pytest.mark.parametrize(
    ("path", "folder"),
    [("//proc/self/environ", "/proc"), ("///sys/kernel", "/sys"), ("/dev/shm/x", "/dev"), ("/devx", None)],
)
def test_a_system_folder_is_found_past_extra_leading_slashes(path: str, folder: str | None):
    assert _system_folder(path) == folder


@pytest.mark.skipif(not os.access("/dev/shm", os.W_OK), reason="needs a writable /dev/shm")
def test_allow_untracked_never_lets_a_file_in_dev_through(action: CIAction, repo: Path, caplog):
    with tempfile.TemporaryDirectory(dir="/dev/shm") as shm:
        (Path(shm) / "token.vh").write_text("`define TOKEN placeholder-in-dev\n")
        _commit(repo, "fifo.v", f'`include "{shm}/token.vh"\nmodule fifo;\nendmodule\n')
        _commit(repo, "aristotle.f", "fifo.v\n")

        message = _blocked(action, repo, caplog, "--allow-untracked", shm)

    assert message.endswith(
        "token.vh (included at " + str(Path("repo", "fifo.v")) + ":1) is in /dev, which is never uploaded."
    )
    assert "placeholder" not in caplog.text


@pytest.mark.skipif(not os.access("/dev/shm", os.W_OK), reason="needs a writable /dev/shm")
def test_a_checkout_in_dev_still_uploads_its_own_files(action: CIAction, caplog):
    """/dev counts against a file from outside the folder the step uploads, not against the folder it sits in."""
    with tempfile.TemporaryDirectory(dir="/dev/shm") as shm:
        root = Path(shm)
        git(root, "init", "-q")
        (root / "fifo.v").write_text("module fifo;\nendmodule\n")
        (root / manifest.MANIFEST_NAME).write_text(MANIFEST)
        (root / "aristotle.f").write_text("fifo.v\n")
        git(root, "add", "-A")
        git(root, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "initial")

        assert _dry_run(action, root, caplog) == EXIT_SUCCESS


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("how", ["a file", "a folder", "outside"])
def test_allow_untracked_never_follows_a_link_out_of_every_folder_it_names(
    action: CIAction, repo: Path, tmp_path: Path, how: str, caplog
):
    shared = _generated(repo, tmp_path)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "token.vh").write_text("`define TOKEN placeholder-escaped\n")
    if how == "a file":
        (repo / "gen" / "token.vh").symlink_to(secret / "token.vh")
        include, named, folder = "token.vh", Path("repo", "gen", "token.vh"), "repo/gen"
    elif how == "a folder":
        (repo / "gen" / "sub").symlink_to(secret)
        include, named, folder = "sub/token.vh", Path("repo", "gen", "sub", "token.vh"), "repo/gen"
    else:
        (shared / "token.vh").symlink_to(secret / "token.vh")
        include, named, folder = "token.vh", Path("shared", "token.vh"), "shared"
    (repo / "gen" / "regs.v").write_text(f'`include "defs.vh"\n`include "{include}"\nmodule regs;\nendmodule\n')

    message = _blocked(action, repo, caplog, *ALLOWED)

    assert message == (
        f"{named} (included at {Path('repo', 'gen', 'regs.v')}:2) is in {folder}, but a link leads it to "
        f"{secret / 'token.vh'}, outside every folder --allow-untracked names."
    )
    assert "placeholder" not in caplog.text


def test_allow_untracked_without_a_root_filelist_says_it_changes_nothing(action: CIAction, repo: Path, caplog):
    (repo / "gen").mkdir()

    assert _dry_run(action, repo, caplog, "--allow-untracked", "repo/gen") == EXIT_SUCCESS

    assert (
        f"--allow-untracked lets through only files a root aristotle.f reaches, and git tracks none in {repo}, so it "
        "changes nothing."
    ) in caplog.messages


async def test_project_reports_a_run_of_files_allow_untracked_let_through(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _generated(repo, tmp_path)
    started = _started_block_run(action, repo, tmp_path, ("repo/gen", "shared"))

    (run, _) = await _follow(
        action,
        ["--directory", str(repo), "--no-junit", *ALLOWED],
        prompt=started,
        declarations=[_declaration(i) for i in IDS],
    )

    assert run.code == EXIT_SUCCESS


@pytest.mark.parametrize("changed", ["gen/regs.v", "shared/defs.vh"])
async def test_project_refuses_a_run_after_a_file_allow_untracked_let_through_changes(
    action: CIAction, repo: Path, tmp_path: Path, changed: str, caplog
):
    """git sees no change to either, so only the record of the upload tells the run's files from these."""
    _generated(repo, tmp_path)
    started = _started_block_run(action, repo, tmp_path, ("repo/gen", "shared"))
    (tmp_path / "repo" / changed if changed.startswith("gen") else tmp_path / changed).write_text("`define W 16\n")

    assert (await _refused(action, repo, caplog, started, ALLOWED)).startswith(
        "Project test-123's run checks other files than this checkout's, though both are at commit "
    )


async def test_project_without_allow_untracked_refuses_a_run_that_needed_it_before_any_request(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _generated(repo, tmp_path)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        (run, resolve) = await _follow(action, ["--directory", str(repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    resolve.assert_not_awaited()
    assert caplog.messages[-1].endswith(
        "isn't tracked by git, and `aristotle ci` uploads only files git tracks there. Commit it, name a folder that "
        "holds it with --allow-untracked, or submit the block with `aristotle submit`."
    )


@pytest.mark.parametrize(
    ("detected", "variable", "suffix"),
    [
        ({"GITHUB_ACTIONS": "true"}, "RUNNER_TEMP", ""),
        ({"TF_BUILD": "True"}, "AGENT_TEMPDIRECTORY", ""),
        ({"GITLAB_CI": "true"}, "CI_PROJECT_DIR", ".tmp"),
        ({"JENKINS_URL": "https://jenkins.example.com/"}, "WORKSPACE", "@tmp"),
    ],
    ids=["GitHub", "Azure", "GitLab", "Jenkins"],
)
@pytest.mark.parametrize("named", ["it", "above it"])
def test_allow_untracked_cant_name_the_folder_of_the_jobs_credential_files(
    repo: Path,
    tmp_path: Path,
    monkeypatch,
    detected: dict[str, str],
    variable: str,
    suffix: str,
    named: str,
    caplog,
):
    """actions/checkout keeps the job's token in RUNNER_TEMP, and the other systems keep secret files beside the
    checkout; a folder in one, which the build may write into, can still be named."""
    credentials = tmp_path / "ci" / f"job{suffix}"
    (credentials / "gen").mkdir(parents=True)
    for name, value in detected.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv(variable, str(tmp_path / "ci" / "job"))
    _commit(repo, "aristotle.f", "fifo.v\n")
    folder = credentials if named == "it" else credentials.parent

    message = _blocked(_action(), repo, caplog, "--allow-untracked", str(folder))

    assert message == (
        f"--allow-untracked {folder} {'is' if named == 'it' else 'holds'} {credentials}, where the CI system keeps the "
        "job's credentials, such as its token or secret files, so a change could send them. Name the folders that hold "
        "the generated files, or the shared ones, instead."
    )
    assert _dry_run(_action(), repo, caplog, "--allow-untracked", str(credentials / "gen")) == EXIT_SUCCESS


@pytest.mark.parametrize("kept", ["home", "temporary"])
@pytest.mark.parametrize("named", ["it", "above it"])
def test_allow_untracked_cant_name_the_home_or_temporary_folder(
    repo: Path, tmp_path: Path, monkeypatch, kept: str, named: str, caplog
):
    """Tools keep credentials there under names no rule matches; a folder in one can still be named."""
    folder = tmp_path / "elsewhere" / kept
    (folder / "gen").mkdir(parents=True)
    if kept == "home":
        monkeypatch.setenv("HOME", str(folder))
        monkeypatch.setenv("USERPROFILE", str(folder))
    else:
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(folder))
    _commit(repo, "aristotle.f", "fifo.v\n")
    given = folder if named == "it" else folder.parent

    message = _blocked(_action(), repo, caplog, "--allow-untracked", str(given))

    what = "the home folder" if kept == "home" else "a temporary folder"
    assert message.startswith(f"--allow-untracked {given} {'is' if named == 'it' else 'holds'} {what}, {folder}, ")
    assert _dry_run(_action(), repo, caplog, "--allow-untracked", str(folder / "gen")) == EXIT_SUCCESS


@pytest.mark.skipif(os.name == "nt" or not os.path.isdir("/var/tmp"), reason="needs /var/tmp")
def test_the_systems_temporary_folders_stay_out_whatever_tmpdir_says(repo: Path, tmp_path: Path, monkeypatch, caplog):
    """A CI agent keeps a job's environment file in its own temporary folder, whichever one the job's TMPDIR names."""
    (tmp_path / "job-tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "job-tmp"))
    _commit(repo, "aristotle.f", "fifo.v\n")
    given = os.path.realpath("/var/tmp")

    assert _blocked(_action(), repo, caplog, "--allow-untracked", given).startswith(
        f"--allow-untracked {given} is a temporary folder, "
    )


def test_the_temporary_folders_are_the_ones_the_variables_name_too(tmp_path: Path, monkeypatch):
    for name in ("TMPDIR", "TEMP", "TMP"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    monkeypatch.setenv("TMP", str(tmp_path / "missing"))

    folders = _temporary_folders()

    assert tmp_path / "TMPDIR" in folders and tmp_path / "TEMP" in folders
    assert tmp_path / "missing" not in folders


@pytest.mark.parametrize("kept", ["root", "home", "temporary", "CI"])
@pytest.mark.parametrize("depth", ["in it", "below it"])
def test_a_file_reached_by_another_path_to_a_folder_the_option_cant_take_stops_the_run(
    repo: Path, tmp_path: Path, monkeypatch, kept: str, depth: str
):
    """As a bind mount of one inside a named folder is: its files are that folder's, which never go up."""
    folder = repo if kept == "root" else tmp_path / kept
    folder.mkdir(exist_ok=True)
    if kept == "home":
        monkeypatch.setenv("HOME", str(folder))
        monkeypatch.setenv("USERPROFILE", str(folder))
    elif kept == "temporary":
        monkeypatch.setenv("TMPDIR", str(folder))
    elif kept == "CI":
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("RUNNER_TEMP", str(folder))
    inner = tmp_path / "shared" / "inner"
    file = inner / "gha-creds-0a1b2c.json" if depth == "in it" else inner / "sub" / "gha-creds-0a1b2c.json"
    file.parent.mkdir(parents=True)
    file.write_text("{}\n")
    allowed = allowed_folders(repo, ["shared"])
    monkeypatch.setattr(
        "aristotlelib.cli.command.ci._identity",
        lambda path: (
            _identity(str(folder)) if os.path.normcase(path) == os.path.normcase(str(inner)) else _identity(path)
        ),
    )

    problem, admitted = _block_problem(repo, scope.tracked_paths(repo), allowed, file)

    assert admitted is None
    assert problem is not None
    assert problem.startswith(f"is in shared, but {inner} is ")
    assert problem.endswith(", by another path")
    assert str(folder) in problem


def test_a_relative_folder_is_from_the_current_directory_not_where_the_manifest_is(
    action: CIAction, tmp_path: Path, monkeypatch, caplog
):
    """Outside CI the folder the step uploads is the nearest one up that holds aristotle.toml, which a change can move,
    as here to the repository's top, to name a folder of the same name higher up."""
    top = tmp_path / "top"
    (top / "hw" / "fifo").mkdir(parents=True)
    (top / "hw" / "shared").mkdir()
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "notes.v").write_text("module notes;\nendmodule\n")
    git(top, "init", "-q")
    (top / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (top / "fifo.v").write_text("module fifo;\nendmodule\n")
    (top / "aristotle.f").write_text("fifo.v\n../shared/notes.v\n")
    git(top, "add", "-A")
    git(top, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "initial")
    monkeypatch.chdir(top / "hw" / "fifo")
    args = action.parser.parse_args(["--dry-run", "--allow-untracked", "../shared"], argparse.Namespace(api_key=None))

    assert action.run(args) == EXIT_USAGE_ERROR

    assert caplog.messages[-1] == (
        f"{tmp_path / 'shared' / 'notes.v'} (named at {top / 'aristotle.f'}:2) is outside the folder the step uploads, "
        "and no folder --allow-untracked names holds it. Commit the file inside that folder and name it from there, "
        "name a folder that holds it with --allow-untracked, or submit the block with `aristotle submit`."
    )


@pytest.mark.parametrize("kept", ["home", "temporary", "CI"])
def test_a_refusal_names_no_option_for_a_file_directly_in_a_folder_it_cant_take(
    action: CIAction, repo: Path, tmp_path: Path, monkeypatch, kept: str, caplog
):
    folder = tmp_path / "kept"
    folder.mkdir()
    (folder / "job-env").write_text("TOKEN=placeholder-in-kept\n")
    if kept == "home":
        monkeypatch.setenv("HOME", str(folder))
        monkeypatch.setenv("USERPROFILE", str(folder))
    elif kept == "temporary":
        monkeypatch.setenv("TMPDIR", str(folder))
    else:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("RUNNER_TEMP", str(folder))
    _commit(repo, "aristotle.f", f"fifo.v\n{(folder / 'job-env').as_posix()}\n")

    message = _blocked(_action(), repo, caplog)

    assert message.endswith(
        "is outside the folder the step uploads, and `aristotle ci` uploads only files git tracks there. Commit the "
        "file inside that folder and name it from there, or submit the block with `aristotle submit`."
    )
    assert "placeholder" not in caplog.text


def test_a_folder_holding_the_root_counts_by_identity_however_it_is_spelled(repo: Path):
    """As a case-insensitive disk, or a bind mount, can spell it."""
    (repo / "gen").mkdir()
    assert _holds(str(repo / "gen" / ".."), repo) == "is"
    assert _holds(f"{repo}{os.sep}..", repo) == "holds"
    assert _holds(str(repo / ".git"), repo) is None


def test_the_folder_the_step_uploads_named_in_another_case_stops_the_run(action: CIAction, tmp_path: Path, caplog):
    root = tmp_path / "Repo"
    root.mkdir()
    if not (tmp_path / "REPO").is_dir():
        pytest.skip("needs a case-insensitive disk")
    git(root, "init", "-q")
    (root / "fifo.v").write_text("module fifo;\nendmodule\n")
    (root / manifest.MANIFEST_NAME).write_text(MANIFEST)
    (root / "aristotle.f").write_text("fifo.v\n")
    git(root, "add", "-A")
    git(root, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "initial")

    message = _blocked(action, root, caplog, "--allow-untracked", str(tmp_path / "REPO"))

    assert " is the folder the step uploads, " in message


def test_a_shared_file_that_would_go_up_where_the_folder_has_a_file_stops_the_run(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """As submit does: the tracked file at that path would be lost from the upload."""
    _generated(repo, tmp_path)
    (repo / "_ext" / "shared").mkdir(parents=True)
    _commit(repo, "_ext/shared/defs.vh", "`define FROM_TRACKED\n")

    assert _blocked(action, repo, caplog, *ALLOWED) == (
        f"{repo} has a file at _ext/shared/defs.vh, where a file its aristotle.f names from outside it would go up. "
        "Rename that file or its folder."
    )


def test_a_shared_file_that_would_go_up_where_the_upload_needs_a_folder_stops_the_run(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    _generated(repo, tmp_path)
    (repo / "_ext" / "shared" / "defs.vh").mkdir(parents=True)
    _commit(repo, "_ext/shared/defs.vh/readme.txt", "notes\n")

    assert _blocked(action, repo, caplog, *ALLOWED) == (
        f"{repo}'s upload can't hold both _ext/shared/defs.vh and _ext/shared/defs.vh/readme.txt, which needs "
        "_ext/shared/defs.vh to be a folder. Rename one of them or its folder."
    )


@pytest.mark.parametrize("how", ["tracked", "held back", "let through"])
def test_a_shared_file_that_would_go_up_below_a_file_of_the_upload_stops_the_run(
    action: CIAction, repo: Path, tmp_path: Path, how: str, caplog
):
    """An archive can't hold both: _ext/shared would have to be a folder, whether the folder's upload or the block
    takes the file there."""
    _generated(repo, tmp_path)
    (repo / "_ext").mkdir()
    (repo / "_ext" / "shared").write_text("module not_a_folder;\nendmodule\n")
    folders = ALLOWED
    if how != "tracked":
        _commit(repo, ".gitignore", "gen/\n_ext/\n")
        _commit(repo, "aristotle.f", "+incdir+../shared\nfifo.v\ngen/regs.v\n_ext/shared\n")
    if how == "let through":
        folders = (*ALLOWED, "--allow-untracked", "repo/_ext")
    else:
        git(repo, "add", "-f", "_ext/shared")
        git(repo, "commit", "-qm", "_ext/shared")

    assert _blocked(action, repo, caplog, *folders) == (
        f"{repo}'s upload can't hold both _ext/shared and _ext/shared/defs.vh, which needs _ext/shared to be a folder. "
        "Rename one of them or its folder."
    )


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_shared_file_goes_up_beside_a_tracked_folder_link(action: CIAction, repo: Path, tmp_path: Path, caplog):
    """The link is a path of the folder's upload, and a block file below it isn't one of a file."""
    _generated(repo, tmp_path)
    (repo / "rtl").mkdir()
    _commit(repo, "rtl/top.v", "module top;\nendmodule\n")
    (repo / "ip").symlink_to(repo / "rtl")
    git(repo, "add", "ip")
    _commit(repo, "aristotle.f", "+incdir+../shared\nfifo.v\ngen/regs.v\nip/top.v\n")

    assert _dry_run(action, repo, caplog, *ALLOWED) == EXIT_SUCCESS


@pytest.mark.parametrize("where", ["gen", "../shared"])
def test_a_black_box_leaves_out_a_file_allow_untracked_would_let_through(
    action: CIAction, repo: Path, tmp_path: Path, where: str, caplog
):
    """It never goes up, and the option's lines don't name it."""
    shared = _generated(repo, tmp_path)
    ((repo / "gen") if where == "gen" else shared).joinpath("sram_1p.v").write_text("module sram_1p;\nendmodule\n")
    _commit(repo, "aristotle.f", f"--blackbox sram_1p\n+incdir+../shared\nfifo.v\ngen/regs.v\n{where}/sram_1p.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        scope_result = action._read_block(
            repo, scope.resolve_checkout(repo, warn=False), allowed=allowed_folders(repo, ["repo/gen", "shared"])
        )
    runner.package(repo, scope_result, tmp_path / "upload.tar.gz", manifest.load(repo / manifest.MANIFEST_NAME))

    with tarfile.open(tmp_path / "upload.tar.gz", encoding="utf-8") as tar:
        names = tar.getnames()
    assert "gen/regs.v" in names and "_ext/shared/defs.vh" in names
    assert not any(name.endswith("sram_1p.v") for name in names)
    assert scope_result.allowed == {"gen/regs.v", "_ext/shared/defs.vh"}
    assert not any("sram_1p.v" in m for m in caplog.messages if "--allow-untracked lets through" in m)


@pytest.fixture
def conversations() -> Iterator[None]:
    """An account whose new projects are conversations. It undoes what projects_with_tasks patches, and ends before
    it."""
    with patch("aristotlelib.conversation.conversations_enabled", AsyncMock(return_value=True)):
        yield


def _conversation(status: str, properties: list[dict], **fields) -> Callable[[httpx.Request], httpx.Response]:
    """What the server answers to each request of a run that is a conversation, one that ended as ``status`` with
    ``properties``, two to a page of their route."""
    prompts = ["Check it"]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            # The upload's storage.
            return httpx.Response(200)
        if request.url.path.endswith("/uploads"):
            return UPLOAD
        if request.url.path.endswith("/rename"):
            return project(description=json.loads(request.content)["name"])
        if "/project/" in request.url.path:
            # Its read as a project with tasks, which marks it a conversation.
            return project()
        if request.url.path.endswith("/events"):
            return events(
                message(1, "user", prompts[-1]),
                status_event(2, "running"),
                message(3, "agent", "All checked."),
                status_event(4, status),
            )
        if request.url.path.endswith("/properties"):
            start = int(request.url.params.get("page_token", 0))
            following = str(start + 2) if start + 2 < len(properties) else None
            return property_page(*properties[start : start + 2], next_page_token=following, total=len(properties))
        if request.method == "POST":
            prompts.append(json.loads(request.content)["prompt"])
        return snapshot(status, index=4, **fields)

    return answer


def _main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int | str | None:
    monkeypatch.setattr("sys.argv", ["aristotle", *argv])
    try:
        return main()
    except SystemExit as exited:
        return exited.code


def test_ci_checks_a_manifest_s_properties_in_a_conversation(
    repo: Path, api_server, conversations, monkeypatch, tmp_path: Path, caplog
):
    # A conversation registers a property under a UUID, so each of the manifest's goes up with one, and comes back
    # under its own id.
    # One of the manifest's comes on the second page of the conversation's properties.
    properties = [
        stated("proved") | {"property_id": runner.property_uuid("write_when_full")},
        stated("proved"),
        stated("refuted") | {"property_id": runner.property_uuid("read_when_empty")},
    ]
    requests = api_server(*[_conversation("idle", properties)] * 20)
    report = tmp_path / "report.xml"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, "ci", "--directory", str(repo), "--junit", str(report)) == EXIT_VERIFICATION_FAILED

    [create] = [json.loads(r.content) for r in requests if r.method == "POST" and r.url.path.endswith("/projects")]
    # Nobody answers a CI run's questions.
    assert create["enable_user_questions"] is False
    for property_id in IDS:
        assert f"- id: {property_id}\n  lean_declaration_id: {runner.property_uuid(property_id)}\n" in create["prompt"]
    assert "Register each one with add_property, under the lean_declaration_id listed with it" in create["prompt"]
    shown = next(m for m in caplog.messages if "formal verification" in m).splitlines()
    assert "  PASS  write_when_full" in shown
    assert "  FAIL  [refuted] read_when_empty" in shown
    # One it registered under an id of its own is a suggestion.
    suggested = shown[shown.index("  Suggested by Aristotle, not part of the verdict:") :]
    assert any(line.endswith("The queue is proved  (proved)") for line in suggested)
    assert {name: case.find("failure") is None for name, case in _testcases(report).items()} == {
        "write_when_full": True,
        "read_when_empty": False,
    }
    pages = [r.url.params.get("page_token") for r in requests if r.url.path.endswith(f"/{PROJECT_ID}/properties")]
    assert pages == [None, "2"]


def test_ci_shows_the_proof_of_negation_of_a_conversation_s_refuted_property(
    repo: Path, api_server, conversations, monkeypatch, tmp_path: Path, caplog
):
    # As `aristotle property` and the web app show it: apart from the property's other files, under its own label.
    files = [
        {"kind": "disproof", "file": {"path": "Proofs/Disproof.lean"}, "anchor": None, "line_range": None},
        {"kind": "artifact", "file": {"path": "trace.vcd"}, "anchor": None, "line_range": None},
    ]
    refuted = stated("refuted") | {
        "property_id": runner.property_uuid("read_when_empty"),
        "files": files,
        "refutation": {"evidence": ["negation_proved"], "message": "Reading an empty queue can return an item."},
    }
    properties = [stated("proved") | {"property_id": runner.property_uuid("write_when_full")}, refuted]
    api_server(*[_conversation("idle", properties)] * 20)
    report = tmp_path / "report.xml"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, "ci", "--directory", str(repo), "--junit", str(report)) == EXIT_VERIFICATION_FAILED

    listed = "Proof of negation:\n  Proofs/Disproof.lean\nArtifacts:\n  trace.vcd\n"
    download = f"aristotle download {PROJECT_ID} --artifact Proofs/Disproof.lean --artifact trace.vcd"
    shown = next(m for m in caplog.messages if "formal verification" in m)
    assert listed.replace("\n", "\n      ").removesuffix("      ") in shown
    assert download in shown
    failure = _testcases(report)["read_when_empty"].find("failure")
    assert failure is not None and listed in (failure.text or "") and download in (failure.text or "")


@pytest.mark.parametrize(
    ("expect", "status", "description", "row", "listed"),
    [
        (None, "refuted", "Writing to a full FIFO overflows it.", "[refuted]", "Artifacts:\n  repro.rs\n"),
        # A reproducer is no evidence that the statement doesn't build, so it isn't listed.
        (None, "in_progress", "Doesn't build: unknown field `full`", "[statement doesn't build]", None),
        # A pass rests on the committed statement, as the run registered it, and this run registered none.
        ("refuted", "refuted", "Writing to a full FIFO overflows it.", "[not the committed statement]", None),
    ],
    ids=["refuted", "doesn't build", "expected refuted"],
)
def test_ci_fails_a_conversation_s_lean_property_linked_only_to_a_reproducer(
    lean_repo: Path,
    api_server,
    conversations,
    monkeypatch,
    tmp_path: Path,
    caplog,
    expect,
    status,
    description,
    row,
    listed,
):
    if expect is not None:
        (lean_repo / manifest.MANIFEST_NAME).write_text(f'{LEAN_MANIFEST}expect = "{expect}"\n')
        git(lean_repo, "commit", "-qam", "expect")
    # Aristotle linked no specification to it, only a file that reproduces a refutation, so it's reported on the
    # committed statement, as a run with tasks reports one with no Lean text and no file of its own: as refuted, or as
    # not building, unless the manifest expects it refuted, since a pass has to rest on the statement the run registered.
    reproducer = {"kind": "artifact", "file": {"path": "repro.rs"}, "anchor": None, "line_range": None}
    stands = stated(status) | {
        "property_id": runner.property_uuid("fifo_no_overflow"),
        "description": description,
        "files": [reproducer],
    }
    answer = _conversation("idle", [stands])

    def published_as_committed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/file/download"):
            committed = (lean_repo / request.url.params["file_path"]).read_bytes()
            return httpx.Response(200, content=committed, headers={"content-type": "application/octet-stream"})
        return answer(request)

    api_server(*[published_as_committed] * 20)
    report = tmp_path / "report.xml"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert (
            _main(monkeypatch, "ci", "--directory", str(lean_repo), "--junit", str(report)) == EXIT_VERIFICATION_FAILED
        )

    shown = next(m for m in caplog.messages if "formal verification" in m)
    assert f"  FAIL  {row} fifo_no_overflow" in shown.splitlines()
    if expect is None:
        assert "not the committed statement" not in shown
    else:
        assert "Aristotle registered it with no file, not in Spec/Property.lean." in shown
    failure = _testcases(report)["fifo_no_overflow"].find("failure")
    assert failure is not None and failure.get("type") == row.strip("[]")
    if listed is None:
        assert "repro.rs" not in shown and "repro.rs" not in (failure.text or "")
    else:
        assert listed.replace("\n", "\n      ").removesuffix("      ") in shown
        assert listed in (failure.text or "")


@pytest.mark.parametrize(
    ("paused", "said"),
    [
        (
            {"pause_reason": "credit_check_in", "credit_check_in": CHECK_IN},
            "Aristotle paused at a credit check-in after using 1,200 credits.",
        ),
        (
            {"pause_reason": "out_of_credits", "out_of_credits_scope": "member"},
            "Aristotle paused because you reached your monthly credit budget. It keeps what it did. Nothing runs until "
            "an organization admin raises that budget or the month ends in UTC",
        ),
    ],
    ids=["check-in", "a member's monthly budget"],
)
def test_ci_stops_waiting_for_a_conversation_that_paused_for_credits(
    repo: Path, api_server, conversations, monkeypatch, caplog, paused, said
):
    properties = [stated("in_progress") | {"property_id": runner.property_uuid("write_when_full")}]
    api_server(*[_conversation("paused", properties, **paused)] * 20)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, "ci", "--directory", str(repo), "--no-junit") == EXIT_INFRASTRUCTURE_ERROR

    assert "Run paused: nothing runs until its owner resumes it or cancels it." in caplog.messages
    shown = next(m for m in caplog.messages if "formal verification" in m)
    assert "  SKIP  write_when_full  (in progress)\n  SKIP  read_when_empty  (not registered, run cut short)\n" in shown
    assert said in shown


def test_ci_fails_a_conversation_that_aristotle_stopped_for_the_user(
    repo: Path, api_server, conversations, monkeypatch, caplog
):
    # One property is proved and the other has no verdict, which alone passes the build with a warning. Aristotle left
    # its work blocked, as a run with tasks that it stops for decisions only the user can make.
    properties = [
        stated("proved") | {"property_id": runner.property_uuid("write_when_full")},
        stated("unresolved", "incomplete") | {"property_id": runner.property_uuid("read_when_empty")},
    ]
    api_server(*[_conversation("idle", properties, unresolved_reason="incomplete", blocked=True)] * 20)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, "ci", "--directory", str(repo), "--no-junit") == EXIT_VERIFICATION_FAILED

    shown = next(m for m in caplog.messages if "formal verification" in m)
    # Its reply, without the marker.
    assert "\n  Aristotle stopped before finishing:\n\n    All checked.\n\n  A CI run takes no reply" in shown


def test_ci_that_cannot_ask_whether_the_run_is_a_conversation_says_no_project_was_created(
    repo: Path, api_server, monkeypatch, caplog
):
    with patch("aristotlelib.conversation.conversations_enabled", conversations_enabled):
        requests = api_server(*[httpx.Response(503, text="Unavailable")] * 5)

        assert _main(monkeypatch, "ci", "--directory", str(repo), "--no-junit") == EXIT_INFRASTRUCTURE_ERROR

    assert all(json.loads(request.content) == {} for request in requests)
    assert caplog.messages[-1].endswith("No project was created, so it is safe to submit it again.")


def test_ci_says_what_is_wrong_with_the_upload_before_it_asks_whether_the_run_is_a_conversation(
    repo: Path, api_server, monkeypatch, caplog
):
    # Asked first, the question fails a job that is offline as an error of the network, where the upload is what is
    # wrong.
    monkeypatch.setattr("aristotlelib.ci.runner.local_file_utils.MAX_FILE_SIZE_BYTES", 100)
    with patch("aristotlelib.conversation.conversations_enabled", conversations_enabled):
        requests = api_server()

        assert _main(monkeypatch, "ci", "--directory", str(repo), "--no-junit") == EXIT_USAGE_ERROR

    assert requests == []
    assert caplog.messages[-1].startswith(f"The upload of {repo.resolve()} is too large")


def test_ci_reports_on_a_conversation_that_an_earlier_ci_started(
    repo: Path, api_server, conversations, monkeypatch, caplog
):
    # As a job that collects the run another job started: its prompt, the conversation's first message, ends with the
    # record of the checkout it checks.
    properties = [stated("proved") | {"property_id": runner.property_uuid(property_id)} for property_id in IDS]
    requests = api_server(*[_conversation("idle", properties)] * 40)
    argv = ("ci", "--directory", str(repo), "--no-junit")
    assert _main(monkeypatch, *argv) == EXIT_SUCCESS
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, *argv, "--project", PROJECT_ID) == EXIT_SUCCESS

    assert len([r for r in requests if r.method == "POST" and r.url.path.endswith("/projects")]) == 1
    [read] = [r for r in requests if r.url.path.endswith("/events") and r.url.params.get("after") == "-1"]
    assert read.url.params["limit"] == "5"
    shown = next(m for m in caplog.messages if "formal verification" in m).splitlines()
    assert ["  PASS  write_when_full", "  PASS  read_when_empty"] == [line for line in shown if "PASS" in line]


def test_review_tells_a_conversation_to_register_properties_with_its_own_tool(
    repo: Path, api_server, conversations, monkeypatch
):
    requests = api_server(*[_conversation("idle", [stated("proved")])] * 20)

    assert _main(monkeypatch, "review", "--directory", str(repo), "--scope", "all", "--no-junit") == EXIT_SUCCESS

    [create] = [json.loads(r.content) for r in requests if r.method == "POST" and r.url.path.endswith("/projects")]
    assert "register each one with add_property, and prove it" in create["prompt"]


LEAN_STATEMENT = "@[expose] public def fifo_no_overflow : Prop :=\n  ∀ T : Execution, NoOverflow T"
LEAN_PROPERTY_FILE = (
    f"module\n\npublic import AristotleHWOut.Public.Fifo\npublic import Spec.Setup\n\n{LEAN_STATEMENT}\n"
)
LEAN_MANIFEST = """\
[requested_properties.fifo_no_overflow]
kind = "lean"
file = "Spec/Property.lean"
identifier = "Fifo.fifo_no_overflow"
"""


@pytest.fixture
def lean_repo(repo: Path) -> Path:
    """``repo`` checking one lean property, whose file and the spec file it imports are committed."""
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_text(LEAN_PROPERTY_FILE, encoding="utf-8")
    (repo / "Spec" / "Setup.lean").write_text("module\n\npublic import Mathlib\n")
    (repo / manifest.MANIFEST_NAME).write_text(LEAN_MANIFEST)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "lean")
    return repo


def _stated(lean_code: str = LEAN_STATEMENT, **update) -> Declaration:
    """What a run registered under the lean property's id: its statement as committed, unless ``lean_code`` says
    otherwise."""
    return make_declaration("Fifo.fifo_no_overflow", lean_code=lean_code).model_copy(
        update={"declaration_id": "fifo_no_overflow", **update}
    )


async def test_a_lean_run_asks_the_run_to_leave_the_statements_files_and_their_imports_as_committed(
    action: CIAction, lean_repo: Path
):
    run = await _run(action, ["--directory", str(lean_repo), "--no-junit"], declarations=[_stated()])

    assert run.code == EXIT_SUCCESS
    assert run.submit.await_args.kwargs["read_only_files"] == ["Spec/Property.lean", "Spec/Setup.lean"]
    assert run.submit.await_args.kwargs["imports"] == ["AristotleHWOut.Public.Fifo"]


async def test_a_lean_run_names_no_import_the_upload_holds_or_a_library_provides(action: CIAction, lean_repo: Path):
    (lean_repo / "AristotleHWOut" / "Public").mkdir(parents=True)
    (lean_repo / "AristotleHWOut" / "Public" / "Fifo.lean").write_text("module\n", encoding="utf-8")
    git(lean_repo, "add", "-A")
    git(lean_repo, "commit", "-qm", "interface")

    run = await _run(action, ["--directory", str(lean_repo), "--no-junit"], declarations=[_stated()])

    assert run.code == EXIT_SUCCESS
    assert run.submit.await_args.kwargs["imports"] == []


async def test_a_run_without_a_lean_property_has_no_read_only_files(action: CIAction, repo: Path):
    run = await _run(action, ["--directory", str(repo), "--no-junit"], declarations=[_declaration(i) for i in IDS])

    assert run.code == EXIT_SUCCESS
    assert run.submit.await_args.kwargs["read_only_files"] == []
    assert run.submit.await_args.kwargs["imports"] == []


async def test_a_dry_run_names_the_files_the_run_would_be_asked_to_leave_as_committed(
    action: CIAction, lean_repo: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert (
        "Dry run: would ask the run to leave the Lean statements' files as committed: Spec/Property.lean, "
        "Spec/Setup.lean" in caplog.messages
    )
    assert (
        "Dry run: would tell the run which modules those files import that the upload doesn't hold: "
        "AristotleHWOut.Public.Fifo" in caplog.messages
    )
    run.submit.assert_not_awaited()


async def test_a_dry_run_names_no_module_without_a_lean_property(action: CIAction, repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert "would tell the run which modules" not in caplog.text


async def test_a_lean_propertys_file_git_does_not_track_stops_ci_before_anything_goes_up(
    action: CIAction, lean_repo: Path, caplog
):
    git(lean_repo, "rm", "-q", "--cached", "Spec/Property.lean")
    git(lean_repo, "commit", "-qm", "untrack")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages == [
        "Each lean property's file, and the files of its folder it imports, must go up as committed, and this one "
        "can't:\n"
        "  Spec/Property.lean, which requested_properties.fifo_no_overflow names, isn't tracked by git, so it doesn't "
        "go up. Add it with `git add`, and if an ignore rule matches it, let it through the rule first."
    ]
    run.submit.assert_not_awaited()


async def test_a_lean_propertys_file_an_ignore_rule_holds_back_stops_ci_naming_the_rule(
    action: CIAction, lean_repo: Path, caplog
):
    _commit(lean_repo, ".gitignore", "*.lean\n")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    assert "Spec/Property.lean, which requested_properties.fifo_no_overflow names, is tracked, but an ignore rule " in (
        caplog.text
    )
    assert "(.gitignore:1: *.lean) holds it back from the upload." in caplog.text
    run.submit.assert_not_awaited()


@pytest.mark.parametrize("follow", [False, True], ids=["run", "project"])
async def test_a_lean_propertys_file_another_program_holds_open_exits_3_saying_to_try_again(
    action: CIAction, lean_repo: Path, caplog, follow: bool
):
    """As the upload's archive would say it: on Windows such a file gives the error one the job may not read gives."""
    held = PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(lean_repo / "Spec" / "Property.lean"))
    held.winerror = 32  # ERROR_SHARING_VIOLATION; only Windows gives an OSError a winerror.
    argv = ["--directory", str(lean_repo), "--no-junit"]

    with (
        patch("aristotlelib.ci.statements.committed", side_effect=held),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        run = (await _follow(action, argv))[0] if follow else await _run(action, argv)

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages == [
        f"Could not archive {lean_repo / 'Spec' / 'Property.lean'}: {os.strerror(errno.EACCES)}. If another program "
        "has the file open, try again once it closes it."
    ]
    run.submit.assert_not_awaited()


async def test_a_lean_property_proved_with_another_statement_fails_the_build_saying_so(
    action: CIAction, lean_repo: Path, tmp_path: Path, caplog
):
    restated = _stated(lean_code="@[expose] public def fifo_no_overflow : Prop := True")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo)], declarations=[restated])

    assert run.code == EXIT_VERIFICATION_FAILED
    assert (
        "The run didn't keep to the committed statement of fifo_no_overflow, as its reason above says, so it fails: a "
        "lean property passes only on the statement its file holds, unchanged. The run's summary may say why. Run the "
        "step again, and if it happens again, state the property in plain language instead." in caplog.messages
    )
    failure = _testcases(tmp_path / DEFAULT_JUNIT_PATH)["fifo_no_overflow"].find("failure")
    assert failure is not None and failure.get("type") == "not the committed statement"


async def test_a_lean_property_whose_statement_no_longer_builds_fails_the_build_saying_what_to_do(
    action: CIAction, lean_repo: Path, caplog
):
    unbuilt = _stated(status=DeclarationStatus.IN_PROGRESS, description="Doesn't build: unknown field `full`.")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--no-junit"], declarations=[unbuilt])

    assert run.code == EXIT_VERIFICATION_FAILED
    assert (
        "Aristotle reports that the committed statement of fifo_no_overflow no longer builds against the code, so it "
        "fails. Make the code fit it again, or replace the property: in plain language, or with a statement a new run "
        "publishes for the code as it is now, which `aristotle ci setup` saves." in caplog.messages
    )


def test_the_lean_properties_whose_statements_fail_are_named_up_to_a_hundred_then_counted():
    unbuilt = statements.Failure(statements.STATEMENT_DOES_NOT_BUILD, "It doesn't build.")
    run_results = results.RunResults(
        [results.PropertyResult(f"p{i:03}", None, statement_failure=unbuilt) for i in range(150)], duration_seconds=1.0
    )

    [error] = _statement_failure_errors(run_results)

    named = ", ".join(f"p{i:03}" for i in range(100))
    assert error.startswith(f"Aristotle reports that the committed statements of {named}, and 50 more no longer build ")


@pytest.mark.parametrize(
    ("status", "code"),
    [(422, runner.READ_ONLY_REFUSAL_CODE), (409, runner.READ_ONLY_REFUSAL_CODE)],
    ids=["refused", "refused-with-another-status"],
)
async def test_aristotle_refusing_a_lean_propertys_file_exits_2_with_its_reason(
    action: CIAction, lean_repo: Path, caplog, status: int, code: str
):
    refusal = AristotleAPIError("Aristotle didn't publish Spec/Property.lean.", status_code=status, error_code=code)
    args = action.parser.parse_args(["--directory", str(lean_repo), "--no-junit"])

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=refusal)),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        code = await action.run_action(args)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages == [
        "Aristotle refused the run: Aristotle didn't publish Spec/Property.lean. A lean property's statement goes up "
        "in the file Aristotle published it in, committed unchanged: restore the Lean statements' files, or save them "
        "again with "
        "`aristotle ci setup --from <project>`."
    ]


async def test_a_used_up_budget_of_read_only_files_exits_6_saying_to_wait_or_list_fewer(
    action: CIAction, lean_repo: Path, caplog
):
    used_up = (
        "This request lists 3 read-only .lean files, and this account's hourly budget of 100 read-only .lean files to "
        "check has 1 left, so Aristotle doesn't check them. The hour ends in 37 minutes."
    )
    refusal = ReadOnlyFileBudgetError(used_up, retry_after=2220)
    args = action.parser.parse_args(["--directory", str(lean_repo), "--no-junit"])

    with (
        patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=refusal)),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        code = await action.run_action(args)

    assert code == EXIT_RATE_LIMITED
    assert caplog.messages == [
        f"Aristotle refused the run: {used_up} Run the step again once the hour is out, or with fewer files listed: "
        "the run lists each lean property's file, and the files of its folder it imports, as read-only."
    ]


async def test_a_run_listing_more_files_than_the_hourly_budget_exits_2_with_aristotles_message(
    action: CIAction, lean_repo: Path, caplog
):
    too_many = (
        "This request lists 101 read-only .lean files, more than the 100 an account can have checked in an hour, so "
        "Aristotle doesn't check them. List fewer."
    )
    args = action.parser.parse_args(["--directory", str(lean_repo), "--no-junit"])

    with (
        patch(
            "aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=ReadOnlyFileBudgetError(too_many, None))
        ),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        assert action.preflight(args) is None
        code = await action.run_action(args)

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages == [
        f"Aristotle refused the run: {too_many} The run lists each lean property's file, and the files of its folder "
        "it imports, as read-only."
    ]


async def test_another_refusal_of_a_lean_run_is_raised_as_it_was(action: CIAction, lean_repo: Path):
    refusal = AristotleAPIError("Something else.", status_code=409, error_code="other")
    args = action.parser.parse_args(["--directory", str(lean_repo), "--no-junit"])

    with patch("aristotlelib.cli.command.ci.runner.submit", AsyncMock(side_effect=refusal)):
        assert action.preflight(args) is None
        with pytest.raises(AristotleAPIError, match="Something else."):
            await action.run_action(args)


async def test_project_checks_a_lean_propertys_statement_against_the_checkout(action: CIAction, lean_repo: Path):
    restated = _stated(lean_code="@[expose] public def fifo_no_overflow : Prop := True")

    (run, _) = await _follow(action, ["--directory", str(lean_repo), "--no-junit"], declarations=[restated])

    assert run.code == EXIT_VERIFICATION_FAILED
    run.submit.assert_not_awaited()


async def test_a_lean_property_whose_file_the_run_published_changed_fails_the_build(
    action: CIAction, lean_repo: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(
            action,
            ["--directory", str(lean_repo), "--no-junit"],
            declarations=[_stated()],
            changed_files=["Spec/Setup.lean"],
        )

    assert run.code == EXIT_VERIFICATION_FAILED
    assert (
        "      The run changed Spec/Setup.lean, which its statement relies on, from the committed version."
        in caplog.text
    )


@pytest.mark.parametrize(
    ("status", "verdict", "compared"),
    [
        (TaskStatus.COMPLETE, DeclarationStatus.PROVED, True),
        (TaskStatus.COMPLETE_WITH_ERRORS, DeclarationStatus.PROVED, True),
        (TaskStatus.FAILED, DeclarationStatus.PROVED, False),
        (TaskStatus.CANCELED, DeclarationStatus.PROVED, False),
        (TaskStatus.FAILED, DeclarationStatus.REFUTED, True),
        (TaskStatus.CANCELED, DeclarationStatus.REFUTED, True),
        (TaskStatus.OUT_OF_BUDGET, DeclarationStatus.REFUTED, False),
        (None, DeclarationStatus.PROVED, False),
    ],
)
async def test_the_read_only_files_are_compared_only_after_a_run_whose_lean_verdicts_are_judged(
    action: CIAction, lean_repo: Path, status: TaskStatus | None, verdict: DeclarationStatus, compared: bool
):
    evidence = DeclarationEvidence.COUNTEREXAMPLE if verdict == DeclarationStatus.REFUTED else None
    run = await _run(
        action,
        ["--directory", str(lean_repo), "--no-junit"],
        declarations=[_stated(status=verdict, evidence=evidence)],
        final_status=status,
    )

    assert run.changed_files.await_count == compared
    if compared:
        assert run.changed_files.await_args.args[1] == {
            "Spec/Property.lean": LEAN_PROPERTY_FILE,
            "Spec/Setup.lean": "module\n\npublic import Mathlib\n",
        }


async def test_a_run_without_a_lean_property_compares_no_file(action: CIAction, repo: Path):
    run = await _run(action, ["--directory", str(repo), "--no-junit"], declarations=[_declaration(i) for i in IDS])

    run.changed_files.assert_not_awaited()


async def test_a_lean_run_whose_files_cannot_be_compared_exits_3(action: CIAction, lean_repo: Path, caplog):
    unreachable = AristotleAPIError("Aristotle is unavailable.", status_code=503)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(
            action, ["--directory", str(lean_repo), "--no-junit"], declarations=[_stated()], changed_files=unreachable
        )

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages == ["The run finished, but its results could not be fetched: Aristotle is unavailable."]


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(404, json={"detail": "Not Found"}), EXIT_SUCCESS),
        # A proxy's or a gateway's 404 as an HTML page, where Aristotle's is JSON.
        (httpx.Response(404, html="<html><title>404 Not Found</title></html>"), EXIT_NOT_FOUND),
    ],
    ids=["Aristotle's 404", "a proxy's HTML 404"],
)
def test_a_lean_run_compares_no_file_the_project_lacks_but_stops_at_a_proxys_html_404_on_one(
    lean_repo: Path, api_server, conversations, monkeypatch, caplog, answer: httpx.Response, code: int
):
    # A conversation's property is checked by the name its lines declare, which has no namespace in the committed file.
    (lean_repo / manifest.MANIFEST_NAME).write_text(LEAN_MANIFEST.replace("Fifo.fifo_no_overflow", "fifo_no_overflow"))
    git(lean_repo, "commit", "-qam", "unqualified")
    lines = {"start_line": 6, "end_line": 7}
    spec = {"kind": "spec", "file": {"path": "Spec/Property.lean"}, "anchor": None, "line_range": lines}
    proved = stated("proved") | {"property_id": runner.property_uuid("fifo_no_overflow"), "files": [spec]}
    conversation = _conversation("idle", [proved])

    def published(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/file/download"):
            return conversation(request)
        path = request.url.params["file_path"]
        if path == "Spec/Setup.lean":
            return answer
        committed = (lean_repo / path).read_bytes()
        return httpx.Response(200, content=committed, headers={"content-type": "application/octet-stream"})

    requests = api_server(*[published] * 20)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert _main(monkeypatch, "ci", "--directory", str(lean_repo), "--no-junit") == code

    downloads = [r.url.params["file_path"] for r in requests if r.url.path.endswith("/file/download")]
    assert downloads == ["Spec/Property.lean", "Spec/Setup.lean"]
    reports = [m for m in caplog.messages if "formal verification" in m]
    if code == EXIT_SUCCESS:
        assert "  PASS  fifo_no_overflow" in reports[0].splitlines()
    else:
        assert reports == []
        assert caplog.messages[-1].startswith("Error: request ")
        assert "404 Not Found" in caplog.messages[-1] and "proxy" in caplog.messages[-1]


async def test_a_lean_property_the_server_finds_does_not_build_fails_the_build_with_lean_s_error(
    action: CIAction, lean_repo: Path, caplog
):
    unbuilt = _stated(
        status=DeclarationStatus.FAILED,
        failure_reason=DeclarationFailureReason.STATEMENT_CHECK_FAILED,
        failure_message="unknown identifier 'count'",
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--no-junit"], declarations=[unbuilt])

    assert run.code == EXIT_VERIFICATION_FAILED
    assert "  FAIL  [statement doesn't build] fifo_no_overflow" in caplog.text
    assert "no longer builds against the code: unknown identifier 'count'" in " ".join(caplog.text.split())


@pytest.mark.parametrize("generated", ["AristotleHWOut/Public/fifo.lean", "VeriLeanOut/Public/fifo.lean", "Mir.lean"])
async def test_a_lean_property_in_a_generated_interface_is_refused_before_anything_goes_up(
    action: CIAction, lean_repo: Path, caplog, generated: str
):
    (lean_repo / manifest.MANIFEST_NAME).write_text(LEAN_MANIFEST.replace("Spec/Property.lean", generated))

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    assert "requested_properties.fifo_no_overflow.file: names a file Aristotle generates from the code" in caplog.text
    run.submit.assert_not_awaited()


async def test_a_lean_run_whose_files_cannot_be_saved_to_compare_exits_3(action: CIAction, lean_repo: Path, caplog):
    unwritable = PermissionError(13, "Permission denied")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(
            action, ["--directory", str(lean_repo), "--no-junit"], declarations=[_stated()], changed_files=unwritable
        )

    assert run.code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages == ["The run finished, but its results could not be fetched: Permission denied"]


async def test_a_spec_file_a_lean_statement_imports_that_git_does_not_track_stops_ci_before_anything_goes_up(
    action: CIAction, lean_repo: Path, caplog
):
    git(lean_repo, "rm", "-q", "--cached", "Spec/Setup.lean")
    git(lean_repo, "commit", "-qm", "untrack the spec file")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(lean_repo), "--no-junit"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].endswith(
        "  Spec/Setup.lean, which Spec/Property.lean imports, isn't tracked by git, so it doesn't go up. Add it with "
        "`git add`, and if an ignore rule matches it, let it through the rule first."
    )
    run.submit.assert_not_awaited()


def test_ci_checks_a_lean_property_in_a_conversation_where_new_projects_are_conversations(
    lean_repo: Path, api_server, conversations, monkeypatch
):
    answer = _conversation("idle", [])

    def refuse_the_create(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/projects"):
            return httpx.Response(400, json={"detail": "Refused here, to end the run."})
        return answer(request)

    requests = api_server(*[refuse_the_create] * 5)

    assert _main(monkeypatch, "ci", "--directory", str(lean_repo), "--no-junit") == EXIT_USAGE_ERROR

    [create] = [json.loads(r.content) for r in requests if r.method == "POST" and r.url.path.endswith("/projects")]
    # A conversation takes no read-only files; its prompt names them.
    assert "read_only_files" not in create
    assert "Leave Spec/Property.lean and Spec/Setup.lean as they are" in create["prompt"]
    assert "the first and last lines of its declaration there as the public_spec" in create["prompt"]
    assert "add_spec_declaration" not in create["prompt"]
    assert "The statements import AristotleHWOut.Public.Fifo, which the upload doesn't hold" in create["prompt"]


CARGO_ERROR = (
    "The upload lacks paths that its Cargo.toml files ask for, so Cargo couldn't build the Rust code that needs them, "
    "and a run would get no verdict on that code:\n{lines}\nUpload each one, or take it out of the workspace. The step "
    "uploads the files git tracks in the folder it checks, less those a .gitignore rule matches."
)
"""The error for an upload whose Rust code Cargo couldn't build, around the lines naming what it lacks."""


def _cargo_workspace(repo: Path) -> None:
    """Commit to ``repo`` a Cargo workspace of crates/core and crates/cli, whose core has an optional path dependency,
    behind a feature, on vendor/fast-math; crates/cli is written but not committed, and vendor/fast-math not written."""
    files = {
        "Cargo.toml": '[workspace]\nmembers = ["crates/core", "crates/cli"]\nresolver = "2"\n',
        "crates/core/Cargo.toml": (
            '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n'
            '[dependencies]\nfast-math = { path = "../../vendor/fast-math", optional = true }\n'
            '[features]\nfast = ["dep:fast-math"]\n'
        ),
        "crates/core/src/lib.rs": "pub fn push() {}\n",
    }
    for name, content in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        _commit(repo, name, content)
    (repo / "crates" / "cli" / "src").mkdir(parents=True)
    (repo / "crates" / "cli" / "Cargo.toml").write_text('[package]\nname = "cli"\nversion = "0.1.0"\n')
    (repo / "crates" / "cli" / "src" / "main.rs").write_text("fn main() {}\n")


@pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])
async def test_ci_stops_before_the_upload_when_cargo_could_not_load_the_rust_workspace(
    action: CIAction, repo: Path, caplog, dry_run: list[str]
):
    _cargo_workspace(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", *dry_run])

    assert run.code == EXIT_USAGE_ERROR
    run.submit.assert_not_awaited()
    assert caplog.messages[-1] == CARGO_ERROR.format(
        lines="  crates/cli, which Cargo.toml asks for in workspace.members\n"
        "  vendor/fast-math, which crates/core/Cargo.toml asks for in dependencies.fast-math"
    )
    assert not any(m.startswith("Dry run: would upload") for m in caplog.messages)


async def test_a_member_an_ignore_rule_holds_back_stops_ci_after_the_warning_naming_the_rule(
    action: CIAction, repo: Path, caplog
):
    _cargo_workspace(repo)
    (repo / "vendor" / "fast-math").mkdir(parents=True)
    _commit(repo, "vendor/fast-math/Cargo.toml", '[package]\nname = "fast-math"\nversion = "0.1.0"\n')
    git(repo, "add", "crates/cli")
    git(repo, "commit", "-qm", "cli")
    _commit(repo, ".gitignore", "crates/cli/\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-2:] == [
        local_file_utils.held_back_warning(
            {
                Path("crates/cli/Cargo.toml"): ".gitignore:1: crates/cli/",
                Path("crates/cli/src/main.rs"): ".gitignore:1: crates/cli/",
            }
        ),
        "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it, "
        "and a run would get no verdict on that code:\n"
        "  crates/cli, which Cargo.toml asks for in workspace.members\n"
        "Upload it, or take it out of the workspace. The step uploads the files git tracks in the folder it checks, less "
        "those a .gitignore rule matches.",
    ]


async def test_a_crate_checked_on_its_own_names_the_workspace_root_and_warns_of_the_crates_outside_it(
    action: CIAction, repo: Path, caplog
):
    """With --directory, the folder above it doesn't go up, so neither does the root the crate inherits from, which
    stops the step, nor a crate beside it, which the server leaves out of the workspace it prepares."""
    _cargo_workspace(repo)
    crate = repo / "crates" / "core"
    _commit(
        repo,
        "crates/core/Cargo.toml",
        '[package]\nname = "core"\nversion.workspace = true\n[dependencies]\nutil = { path = "../util" }\n',
    )
    _commit(repo, f"crates/core/{manifest.MANIFEST_NAME}", MANIFEST)

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(action, ["--directory", str(crate), "--no-junit", "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-2:] == [
        "A Cargo.toml in the upload asks for a path the upload lacks, so Cargo couldn't build the Rust code that needs "
        "it, and a run would get no verdict on that code:\n"
        "  ../util, outside the folder the step uploads, which Cargo.toml asks for in dependencies.util\n"
        "That path alone wouldn't stop the step, as Aristotle prepares the rest of the upload's Rust code without it.\n"
        "Aristotle leaves a dependency on a relative path outside the folder the step uploads out of the workspace it "
        "prepares, so the Rust code that needs it couldn't build: set --directory to a folder that holds that path, or "
        "take out the key that asks for it.",
        "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it, "
        "and a run would get no verdict on that code:\n"
        "  a workspace root above the folder the step uploads, which Cargo.toml asks for in package.version.workspace\n"
        "A crate that takes values from its workspace root with `workspace = true` needs that root in the upload: set "
        "--directory to the root's folder, or write the values in the crate's Cargo.toml in place of "
        "`workspace = true`.",
    ]


def test_a_cargo_toml_linked_to_a_file_the_verilog_block_brings_goes_up(action: CIAction, repo: Path, caplog):
    """As the archive takes a link whose target it holds, a file an ignore rule holds back that the block includes
    among them."""
    (repo / "manifests").mkdir()
    _commit(repo, "manifests/dep.toml", '[package]\nname = "dep"\nversion = "0.1.0"\n')
    _commit(repo, ".gitignore", "manifests/\n")
    _commit(repo, "fifo.v", '`include "dep.toml"\nmodule fifo;\nendmodule\n')
    _commit(repo, "aristotle.f", "-sv\n+incdir+manifests\nfifo.v\n")
    (repo / "dep").mkdir()
    (repo / "dep" / "Cargo.toml").symlink_to(Path("..") / "manifests" / "dep.toml")
    git(repo, "add", "dep/Cargo.toml")
    _commit(repo, "Cargo.toml", '[workspace]\nmembers = ["dep"]\n')

    assert _dry_run(action, repo, caplog) == EXIT_SUCCESS
    assert not any("Cargo.toml" in message for message in caplog.messages)


FIXTURE_WARNING = (
    "A Cargo.toml deeper in the upload asks for a path the upload lacks, so Cargo couldn't build the Rust code that "
    "needs it, and a run would get no verdict on that code:\n"
    "  tests/fixtures/nope, which tests/fixtures/broken/Cargo.toml asks for in dependencies.nope\n"
    "The run goes ahead, as Aristotle prepares each Rust workspace on its own. To check that code, upload it, or take it "
    "out of the workspace. The step uploads the files git tracks in the folder it checks, less those a .gitignore rule "
    "matches."
)
"""The warning for _broken_fixture()'s Cargo.toml."""

FIXTURE_WARNING_BESIDE_A_STOP = FIXTURE_WARNING.replace("The run goes ahead", "That path alone wouldn't stop the step")
"""The same, where the workspace at the top stops the step."""


def _broken_fixture(repo: Path) -> None:
    """Commit to ``repo``, which holds _cargo_workspace(), a test fixture its workspace excludes, whose Cargo.toml asks
    for a path that isn't there."""
    _commit(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core", "crates/cli"]\nexclude = ["tests"]\n')
    (repo / "tests" / "fixtures" / "broken").mkdir(parents=True)
    _commit(
        repo,
        "tests/fixtures/broken/Cargo.toml",
        '[package]\nname = "broken"\nversion = "0.1.0"\n[dependencies]\nnope = { path = "../nope" }\n',
    )


@pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])
async def test_a_cargo_toml_deeper_in_the_upload_that_cant_load_is_warned_of_and_the_run_goes_ahead(
    action: CIAction, repo: Path, caplog, dry_run: list[str]
):
    """The server prepares the workspace at the top without the fixture."""
    _cargo_workspace(repo)
    git(repo, "add", "crates/cli")
    (repo / "vendor" / "fast-math").mkdir(parents=True)
    _commit(repo, "vendor/fast-math/Cargo.toml", '[package]\nname = "fast-math"\nversion = "0.1.0"\n')
    _broken_fixture(repo)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", *dry_run])

    assert FIXTURE_WARNING in caplog.messages
    assert not any(record.levelno >= logging.ERROR and "Cargo" in record.getMessage() for record in caplog.records)
    if dry_run:
        assert run.code == EXIT_SUCCESS
        assert any(m.startswith("Dry run: would upload 9 files") for m in caplog.messages)
    else:
        run.submit.assert_awaited_once()


async def test_what_the_workspace_at_the_top_lacks_stops_the_step_after_the_warning_of_what_one_deeper_does(
    action: CIAction, repo: Path, caplog
):
    _cargo_workspace(repo)
    _broken_fixture(repo)

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-2:] == [
        FIXTURE_WARNING_BESIDE_A_STOP,
        CARGO_ERROR.format(
            lines="  crates/cli, which Cargo.toml asks for in workspace.members\n"
            "  vendor/fast-math, which crates/core/Cargo.toml asks for in dependencies.fast-math"
        ),
    ]


HARDWARE_MANIFEST = """\
[requested_properties.no_overflow]
kind = "sva"
identifier = "fifo.a_no_overflow"

[requested_properties.push_has_no_ub]
kind = "c_function_no_ub"
identifier = "push"
"""
"""A manifest whose properties are all of kinds that can't be about Rust code."""


@pytest.mark.parametrize("dry_run", [["--dry-run"], []], ids=["dry run", "run"])
async def test_what_the_workspace_at_the_top_lacks_only_gets_a_warning_when_no_property_can_be_about_rust_code(
    action: CIAction, repo: Path, caplog, dry_run: list[str]
):
    """A failed Rust preparation costs no verdict on an sva or c_function_no_ub property."""
    _cargo_workspace(repo)
    _commit(repo, manifest.MANIFEST_NAME, HARDWARE_MANIFEST)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", *dry_run])

    assert (
        "The upload lacks paths that its Cargo.toml files ask for, so Cargo couldn't build the Rust code that needs them:\n"
        "  crates/cli, which Cargo.toml asks for in workspace.members\n"
        "  vendor/fast-math, which crates/core/Cargo.toml asks for in dependencies.fast-math\n"
        "The run goes ahead, as each property in the manifest is of kind sva or c_function_no_ub, which can't be about "
        "Rust code. To check Rust code too, upload each one, or take it out of the workspace. The step uploads the files "
        "git tracks in the folder it checks, less those a .gitignore rule matches."
    ) in caplog.messages
    assert not any(record.levelno >= logging.ERROR and "Cargo" in record.getMessage() for record in caplog.records)
    if dry_run:
        assert run.code == EXIT_SUCCESS
    else:
        run.submit.assert_awaited_once()


async def test_a_property_that_could_be_about_rust_code_keeps_the_stop(action: CIAction, repo: Path, caplog):
    _cargo_workspace(repo)
    _commit(repo, manifest.MANIFEST_NAME, HARDWARE_MANIFEST + MANIFEST)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith("The upload lacks paths that its Cargo.toml files ask for")


async def test_a_rust_workspace_cargo_can_load_goes_up_as_before(action: CIAction, repo: Path, caplog):
    _cargo_workspace(repo)
    git(repo, "add", "crates/cli")
    (repo / "vendor" / "fast-math").mkdir(parents=True)
    _commit(repo, "vendor/fast-math/Cargo.toml", '[package]\nname = "fast-math"\nversion = "0.1.0"\n')

    with caplog.at_level(logging.INFO, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_SUCCESS
    assert any(
        re.fullmatch(r"Dry run: would upload 8 files \(\d+ bytes\); checking 2 properties\.", m)
        for m in caplog.messages
    )
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


async def test_an_upload_without_a_cargo_toml_reads_nothing_for_cargo(action: CIAction, repo: Path):
    with patch("aristotlelib.cli.command.ci.cargo.missing_paths") as missing_paths:
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_SUCCESS
    missing_paths.assert_not_called()


async def test_a_run_already_started_reads_nothing_for_cargo(action: CIAction, repo: Path):
    """It uploads nothing, so a workspace it couldn't load is the run's to report."""
    _cargo_workspace(repo)

    with patch("aristotlelib.cli.command.ci.cargo.missing_paths") as missing_paths:
        (run, _) = await _follow(
            action, ["--directory", str(repo), "--no-junit"], declarations=[_declaration("write_when_full")]
        )

    assert run.code == EXIT_SUCCESS
    run.wait.assert_awaited_once()
    missing_paths.assert_not_called()


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_member_whose_cargo_toml_is_a_link_that_does_not_go_up_lacks_it(
    action: CIAction, repo: Path, tmp_path: Path, caplog
):
    """A link goes up only when the file it leads to does, so the check reads the upload as the archive makes it."""
    _cargo_workspace(repo)
    (tmp_path / "cli.toml").write_text('[package]\nname = "cli"\nversion = "0.1.0"\n')
    (repo / "crates" / "cli" / "Cargo.toml").unlink()
    (repo / "crates" / "cli" / "Cargo.toml").symlink_to(tmp_path / "cli.toml")
    (repo / "vendor" / "fast-math").mkdir(parents=True)
    _commit(repo, "vendor/fast-math/Cargo.toml", '[package]\nname = "fast-math"\nversion = "0.1.0"\n')
    git(repo, "add", "crates/cli")
    git(repo, "commit", "-qm", "cli")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        run = await _run(action, ["--directory", str(repo), "--no-junit", "--dry-run"])

    assert run.code == EXIT_USAGE_ERROR
    assert "\n  crates/cli/Cargo.toml, which Cargo.toml asks for in workspace.members\n" in caplog.messages[-1]


def test_the_files_allow_untracked_lets_through_count_as_uploaded(action: CIAction, repo: Path, tmp_path: Path, caplog):
    """gen/regs.v goes up with the block, so the upload holds the folder gen, but not its Cargo.toml."""
    _generated(repo, tmp_path)
    _commit(
        repo, "Cargo.toml", '[package]\nname = "fifo"\nversion = "0.1.0"\n[dependencies]\nregs = { path = "gen" }\n'
    )

    assert _dry_run(action, repo, caplog, *ALLOWED) == EXIT_USAGE_ERROR

    assert caplog.messages[-1].startswith(
        "The upload lacks a path that a Cargo.toml in it asks for, so Cargo couldn't build the Rust code that needs it, "
        "and a run would get no verdict on that code:\n  gen/Cargo.toml, which Cargo.toml asks for in dependencies.regs\n"
    )
