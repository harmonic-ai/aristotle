"""Tests for aristotlelib.cli.ci_setup: ``aristotle ci setup``."""

import argparse
import asyncio
import dataclasses
import errno
import gzip
import io
import itertools
import logging
import os
import random
import re
import subprocess
import tarfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from aristotlelib import api_request, local_file_utils
from aristotlelib.agent_task import INCOMPLETE_ENDING, AgentTask, TaskStatus
from aristotlelib.api_request import AristotleAPIError
from aristotlelib.ci import context, manifest, runner, scope
from aristotlelib.ci.record import RunRecord, expectations_digest, manifest_digest
from aristotlelib.cli.ci_setup import (
    REFUTED_RULE,
    SetupAction,
    _assertion,
    _code,
    _code_values,
    _endings,
    _first_sentence,
    _in_repository,
    _name_fits,
    _path_arg,
    _recorded_manifest,
    _without_attributes,
    setup_prompt,
)
from aristotlelib.cli.command.ci import CIAction
from aristotlelib.declaration import (
    DeclarationEvidence,
    DeclarationFailureReason,
    DeclarationSource,
    DeclarationStatus,
    DeclarationType,
)
from aristotlelib.event import EventType
from aristotlelib.exit_codes import (
    EXIT_INFRASTRUCTURE_ERROR,
    EXIT_NOT_FOUND,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_FAILED,
)
from aristotlelib.project import (
    AgentQuestionsSetting,
    Project,
    ProjectHasNoFilesError,
    ProjectStatus,
    create_sent,
)
from aristotlelib.shell import shell_commands
from tests.ci.conftest import make_declaration, merge_conflict, refusing_git, without_git
from tests.conftest import cancel_from_the_loop


def _line(*words: str) -> str:
    """The one line ``words`` make as this platform's shell reads them, where no shell needs a form of its own."""
    [(shell, [line])] = shell_commands(words)
    assert shell is None
    return line


STATEMENT_FILES = ("Spec/Property.lean", "Spec/Setup.lean")


PROJECT_ID = "2fa30605-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_request, "API_KEY", "test-key")


@pytest.fixture(autouse=True)
def no_aristotle_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with no ARISTOTLE_* variable from the shell, which ARISTOTLE_FROM or ARISTOTLE_MANIFEST would redirect."""
    for name in list(os.environ):
        if name.startswith("ARISTOTLE_"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def at_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: True)


@pytest.fixture(autouse=True)
def rename():
    """Rename projects without a request, outside any CI system and with no ARISTOTLE_NAME."""
    with (
        patch.object(Project, "rename_by_id", AsyncMock(return_value=_project())) as rename,
        patch.object(context, "detect", side_effect=lambda: context.CIContext(context.CISystem.LOCAL, Path.cwd())),
        patch.dict(os.environ, {"ARISTOTLE_NAME": ""}),
    ):
        yield rename


def _init_repo(root: Path) -> None:
    """A git repository at ``root`` with fifo.v and a committed .env."""

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (root / "fifo.v").write_text("module fifo;\nendmodule\n")
    (root / ".env").write_text("SECRET=hunter2\n")
    git("add", "-A", "-f")
    git("commit", "-qm", "initial")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _parse(argv: list[str]) -> tuple[argparse.Namespace, SetupAction]:
    """Parse ``aristotle ci ...`` with the real ci parser, returning the namespace and the setup action."""
    parser = argparse.ArgumentParser()
    CIAction(parser.add_subparsers()).add_arguments()
    args = parser.parse_args(["ci", *argv], argparse.Namespace(api_key=None))
    return args, args.func.__self__


def _project() -> Project:
    return Project(
        project_id=PROJECT_ID,
        status=ProjectStatus.RUNNING,
        created_at=datetime.now(),
        last_updated=datetime.now(),
        description=None,
        has_input=True,
        has_files=False,
    )


def _proposal(declaration_id: str, description: str | None, minute: int, **kwargs):
    declaration = make_declaration(name=f"Fifo.{declaration_id}", description=description, **kwargs)
    return declaration.model_copy(
        update={"declaration_id": declaration_id, "created_at": datetime(2026, 1, 1, 0, minute)}
    )


def _task(
    status: TaskStatus = TaskStatus.COMPLETE,
    live: bool = False,
    wait: AsyncMock | None = None,
    took: timedelta = timedelta(minutes=10),
    description: str | None = None,
) -> MagicMock:
    task = MagicMock()
    task.status = status
    task.description = description
    task.created_at = datetime(2000, 1, 1)  # Before any proposal here, so each is this run's verdict.
    task.live = live
    task.wait_for_completion = wait or AsyncMock(return_value=[])
    task.created_at = datetime(2026, 1, 1)
    # Rating or renaming the run later moves its last update, but not its newest event.
    task.last_updated_at = task.created_at + took + timedelta(days=1)
    task.get_events = AsyncMock(return_value=([_event(EventType.SUMMARY, task.created_at + took)], None))
    return task


def _event(event_type: EventType, created_at: datetime) -> MagicMock:
    return MagicMock(event_type=event_type, created_at=created_at)


def _archive_bytes(files: dict[str, str]) -> bytes:
    """A gzipped archive of each of ``files``' paths with its text."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content.encode())
            tar.addfile(member, io.BytesIO(content.encode()))
    return archive.getvalue()


def _saving(uploaded: dict[str, str] | bytes | None) -> AsyncMock:
    """Project.get_files saving ``uploaded``: _archive_bytes() of it, or the bytes given; with None, the project has no
    files."""

    async def get_files(destination: Path) -> Path:
        if uploaded is None:
            raise ProjectHasNoFilesError(f"Project {PROJECT_ID} has no files to download yet.")
        destination.write_bytes(uploaded if isinstance(uploaded, bytes) else _archive_bytes(uploaded))
        return destination

    return AsyncMock(side_effect=get_files)


async def _setup(
    argv: list[str],
    declarations,
    task: MagicMock | None = None,
    ci_argv: tuple[str, ...] = (),
    uploaded: dict[str, str] | bytes | None = None,
    published: dict[str, str | bytes] | None = None,
):
    """Run setup through preflight and run_action with the API patched out, the project's files ``uploaded`` as
    _saving() saves them, and the files its run ``published`` as _serving() serves them; returns (code, create
    mock)."""
    args, action = _parse([*ci_argv, "setup", *argv])
    code = action.preflight(args)
    if code is not None:
        return code, None
    with (
        patch.object(Project, "create", AsyncMock(return_value=_project())) as create,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([task or _task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations)),
        patch.object(Project, "get_files", _saving(uploaded)),
        patch.object(Project, "save_files", _serving(published or {})),
    ):
        return await action.run_action(args), create


async def test_setup_on_an_account_with_conversations_starts_one_and_names_its_properties_by_their_labels(repo: Path):
    project = _project().model_copy(update={"conversation": True})
    registered = _proposal("never_overflows", "The FIFO never accepts a write while full.", 1)
    registered = registered.model_copy(
        update={"declaration_id": "5d3f1c9e-8c47-4a54-9b2e-0f6a1e7d2c31", "name": "never_overflows"}
    )
    args, action = _parse(["setup"])
    assert action.preflight(args) is None

    with (
        patch("aristotlelib.conversation.conversations_enabled", AsyncMock(return_value=True)),
        patch.object(Project, "create", AsyncMock(return_value=project)) as create,
        patch.object(Project, "rename", AsyncMock()),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[registered])),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    kwargs = create.await_args.kwargs
    assert kwargs["_conversation"] is True
    assert kwargs["prompt"] == setup_prompt(True)
    assert "add_property" in kwargs["prompt"] and "add_spec_declaration" not in kwargs["prompt"]
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.id, written.statement) == ("never_overflows", "The FIFO never accepts a write while full.")


async def test_setup_writes_the_proposed_properties_as_a_valid_manifest(repo: Path, caplog):
    declarations = [
        _proposal("never_overflows", "The FIFO never accepts a write while full.", 1, source_file="fifo.v"),
        _proposal("empty_after_reset", "After reset the FIFO is empty.", 2),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    written = manifest.load(repo / "aristotle.toml")
    assert [(p.id, p.kind, p.statement) for p in written.properties] == [
        (
            "never_overflows",
            manifest.Kind.NATURAL_LANGUAGE,
            "The FIFO never accepts a write while full. (Module `fifo` in `fifo.v`.)",
        ),
        ("empty_after_reset", manifest.Kind.NATURAL_LANGUAGE, "After reset the FIFO is empty."),
    ]
    assert written.max_wall_time_seconds == 3600
    text = (repo / "aristotle.toml").read_text()
    assert f"/projects/{PROJECT_ID}" in text
    assert "# Fifo.never_overflows (fifo.v)" in text
    assert "Wrote aristotle.toml with 2 properties:" in caplog.text
    assert "  never_overflows: The FIFO never accepts a write while full. (Module `fifo` in `fifo.v`.)" in caplog.text
    assert "git add -- aristotle.toml" in caplog.text


async def test_setup_asks_for_proposals_with_questions_on_and_uploads_no_secret(repo: Path, caplog):
    uploaded: list[str] = []
    sizes: list[int] = []

    async def create(**kwargs):
        with tarfile.open(kwargs["tar_file_path"]) as tar:
            uploaded.extend(tar.getnames())
        sizes.append(Path(kwargs["tar_file_path"]).stat().st_size)
        return _project()

    args, action = _parse(["setup"])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "create", AsyncMock(side_effect=create)) as create_mock,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        await action.run_action(args)

    assert f"Uploading {runner.describe_upload(1, sizes[0])}." in caplog.messages
    kwargs = create_mock.await_args.kwargs
    assert kwargs["prompt"] == setup_prompt(False)
    assert kwargs["agent_questions_setting"] == AgentQuestionsSetting.TIMEOUT_15_MIN
    assert kwargs["_conversation"] is False
    assert uploaded == ["fifo.v"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
@pytest.mark.parametrize(
    ("locked", "mode"), [("rtl/sub.v", 0), ("rtl", 0o600)], ids=["unreadable", "in a folder it can't enter"]
)
async def test_a_tracked_file_it_cant_read_stops_setup_before_the_create(repo: Path, caplog, locked: str, mode: int):
    """Neither is missing, so the run doesn't go on without it; exit 2, as `aristotle ci` gives, since no retry helps."""
    (repo / "rtl").mkdir()
    (repo / "rtl" / "sub.v").write_text("module sub; endmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "rtl/sub.v"], check=True)
    (repo / locked).chmod(mode)
    try:
        code, create = await _setup([], [_proposal("p", "It holds.", 1)])
    finally:
        (repo / locked).chmod(0o755)

    assert code == EXIT_USAGE_ERROR
    create.assert_not_awaited()
    assert re.fullmatch(r"Could not archive .*/rtl/sub\.v: Permission denied\.", caplog.messages[-1])


async def test_a_file_another_process_holds_on_windows_stops_setup_with_a_retry(repo: Path, caplog):
    """As os.open() raises it on Windows, from EACCES, with no Windows error."""
    held = PermissionError(errno.EACCES, "Permission denied", str(repo / "fifo.v"))
    held.winerror = None

    with patch("aristotlelib.cli.ci_setup.runner.build_tarball", side_effect=held):
        code, create = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    create.assert_not_awaited()
    assert caplog.messages[-1] == (
        f"Could not archive {repo / 'fifo.v'}: Permission denied. If another program has the file open, try again "
        "once it closes it."
    )


async def test_a_file_that_changes_while_it_is_archived_stops_setup_with_a_retry(repo: Path, caplog):
    changed = local_file_utils.FileChangedError.at(repo / "fifo.v")

    with patch("aristotlelib.cli.ci_setup.runner.build_tarball", side_effect=changed):
        code, create = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    create.assert_not_awaited()
    assert (
        caplog.messages[-1]
        == f"Could not archive {repo / 'fifo.v'}: it changed while it was being uploaded. Try again."
    )


async def test_a_repository_folder_whose_name_is_not_utf8_goes_up_under_an_ascii_name(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows file names are Unicode")
    root = tmp_path / os.fsdecode(b"r\xe9sum\xe9")
    try:
        root.mkdir()
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    _init_repo(root)
    monkeypatch.chdir(root)

    code, create = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert re.fullmatch(r"r-sum [0-9a-f]{12}\.tar\.gz", create.await_args.kwargs["public_file_path"])


async def test_the_setup_project_is_named_after_the_repository_and_the_commit(repo: Path, rename: AsyncMock):
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    branch = subprocess.run(
        ["git", "-C", str(repo), "symbolic-ref", "--short", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()

    code, _ = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    rename.assert_awaited_once_with(PROJECT_ID, f"{repo.name}: ci setup @ {branch} {commit}")


@pytest.mark.parametrize("after_setup", [True, False], ids=["after setup", "before setup"])
async def test_a_given_name_replaces_the_default_on_either_side_of_setup(repo: Path, rename: AsyncMock, after_setup):
    option = ("--name", "fifo setup")

    code, _ = await _setup(
        list(option) if after_setup else [], [_proposal("p", "It holds.", 1)], ci_argv=() if after_setup else option
    )

    assert code == EXIT_SUCCESS
    rename.assert_awaited_once_with(PROJECT_ID, "fifo setup")


@pytest.mark.parametrize(
    ("argv", "variable", "length"),
    [
        (["setup", "--name", "é" * 201], None, "201"),
        (["setup", "--name", "é" * 199 + b"\xe9".decode("utf-8", "surrogateescape")], None, "203"),
        (["--name", "é" * 201, "setup"], None, "201"),
        (["setup"], "é" * 201, "201"),
    ],
    ids=["setup --name", "setup --name not utf8", "ci --name", "ARISTOTLE_NAME"],
)
def test_a_name_over_200_characters_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys, argv: list[str], variable: str | None, length: str
):
    """A byte that isn't UTF-8 counts as the escape that names it, which is what Aristotle would get."""
    if variable is not None:
        monkeypatch.setenv("ARISTOTLE_NAME", variable)

    with pytest.raises(SystemExit) as exit_info:
        _parse(argv)

    assert exit_info.value.code == EXIT_USAGE_ERROR
    assert f"Project name can have at most 200 characters; this one has {length}" in capsys.readouterr().err


def test_a_setup_name_of_200_characters_is_taken_without_the_whitespace_around_it():
    args, _ = _parse(["setup", "--name", f" {'é' * 200}\t"])

    assert args.name == "é" * 200


async def test_a_failed_rename_does_not_stop_setup(repo: Path, rename: AsyncMock, caplog):
    rename.side_effect = AristotleAPIError("API request failed with status 500: boom", 500)

    code, _ = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert "Could not name the project" in caplog.text
    assert (repo / "aristotle.toml").exists()


async def test_ids_that_are_not_manifest_ids_are_rewritten_and_kept_unique(repo: Path):
    declarations = [
        _proposal("fifo.never overflows", "One.", 1),
        _proposal("fifo_never_overflows", "Two.", 2),
        _proposal("...", "Three.", 3),
    ]

    code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    ids = [p.id for p in manifest.load(repo / "aristotle.toml").properties]
    assert ids == ["fifo_never_overflows", "fifo_never_overflows_2", "property"]


async def test_withdrawn_properties_and_definitions_are_left_out(repo: Path):
    declarations = [
        _proposal("kept", "Kept.", 1),
        _proposal("withdrawn", "Withdrawn.", 2, status=DeclarationStatus.REMOVED),
        _proposal("definition", "A definition.", 3, declaration_type=DeclarationType.DEFINITION),
    ]

    await _setup([], declarations)

    assert [p.id for p in manifest.load(repo / "aristotle.toml").properties] == ["kept"]


async def test_a_property_without_a_description_is_stated_by_its_name(repo: Path):
    await _setup([], [_proposal("bare", None, 1)])

    assert manifest.load(repo / "aristotle.toml").properties[0].statement == "Fifo.bare"


async def test_properties_are_written_in_the_order_proposed(repo: Path):
    await _setup([], [_proposal("second", "B.", 2), _proposal("first", "A.", 1)])

    assert [p.id for p in manifest.load(repo / "aristotle.toml").properties] == ["first", "second"]


async def test_no_proposals_write_nothing_and_exit_1(repo: Path, caplog):
    code, _ = await _setup([], [_proposal("d", "A definition.", 1, declaration_type=DeclarationType.DEFINITION)])

    assert code == EXIT_VERIFICATION_FAILED
    assert not (repo / "aristotle.toml").exists()
    assert "proposed no properties" in caplog.text


PROPOSED = "Aristotle proposed the properties; setup leaves proving them to `aristotle ci`."


async def test_a_setup_run_that_ends_incomplete_says_it_proposed_the_properties(repo: Path, caplog):
    task = _task(status=TaskStatus.COMPLETE_WITH_ERRORS)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=task)

    assert code == EXIT_SUCCESS
    assert task.wait_for_completion.await_args.kwargs["_incomplete_ending"] is False
    assert INCOMPLETE_ENDING not in caplog.messages
    ending = caplog.messages.index(PROPOSED)
    assert caplog.messages[ending + 1].startswith("Wrote aristotle.toml with 1 property:")


@pytest.mark.parametrize(
    "declarations",
    [
        [],
        [_proposal("d", "A definition.", 1, declaration_type=DeclarationType.DEFINITION)],
        [_proposal("withdrawn", "Withdrawn.", 1, status=DeclarationStatus.REMOVED)],
    ],
    ids=["nothing", "a definition", "a withdrawn property"],
)
async def test_a_setup_run_that_ends_incomplete_with_no_property_says_it_finished_and_writes_nothing(
    repo: Path, declarations, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations, task=_task(status=TaskStatus.COMPLETE_WITH_ERRORS))

    assert code == EXIT_VERIFICATION_FAILED
    assert PROPOSED not in caplog.messages
    ending = caplog.messages.index(INCOMPLETE_ENDING)
    assert caplog.messages[ending + 1].startswith("Aristotle proposed no properties, so nothing was written.")


@pytest.mark.parametrize("status", [TaskStatus.COMPLETE, TaskStatus.OUT_OF_BUDGET])
async def test_setup_leaves_every_other_ending_to_the_wait(repo: Path, status: TaskStatus, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=_task(status=status))

    assert code == EXIT_SUCCESS
    assert PROPOSED not in caplog.messages
    assert INCOMPLETE_ENDING not in caplog.messages


@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELED])
async def test_a_run_that_did_not_finish_writes_nothing(repo: Path, status: TaskStatus, caplog):
    """And says how to write it, not to `continue` the run, which would write no manifest."""
    task = _task(status=status)
    code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=task)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert task.wait_for_completion.await_args.kwargs["resumable"] is False
    assert (
        "The setup run did not finish, so nothing was written. Run `aristotle ci setup` again, or write "
        f"aristotle.toml from what it did with:\n  aristotle ci setup --from {PROJECT_ID}"
    ) in caplog.messages


@pytest.mark.parametrize(
    ("status", "live"), [(TaskStatus.IN_PROGRESS, True), (TaskStatus.UNKNOWN, False)], ids=["still running", "unknown"]
)
async def test_a_wait_that_ends_early_says_how_to_write_the_manifest_later(
    repo: Path, caplog, status: TaskStatus, live: bool
):
    code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=_task(status=status, live=live))

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


@pytest.mark.parametrize(
    ("status", "says"),
    [
        (
            TaskStatus.COMPLETE_WITH_ERRORS,
            "The setup run has ended, but nothing was written, since the command was "
            f"interrupted. Write aristotle.toml from it with:\n  aristotle ci setup --from {PROJECT_ID}",
        ),
        (
            TaskStatus.IN_PROGRESS,
            f"Once it finishes, write aristotle.toml from it with:\n  aristotle ci setup --from {PROJECT_ID}",
        ),
        (
            TaskStatus.FAILED,
            "The setup run did not finish, so nothing was written. Run `aristotle ci setup` again, or write "
            f"aristotle.toml from what it did with:\n  aristotle ci setup --from {PROJECT_ID}",
        ),
    ],
    ids=["ended", "running", "failed"],
)
async def test_an_interrupt_in_the_wait_says_whether_the_setup_run_has_ended(repo: Path, caplog, status, says):
    """A refresh can see the run end before the wait says so."""
    waiter = asyncio.current_task()
    assert waiter is not None
    task = _task(status=TaskStatus.IN_PROGRESS, live=True)

    async def interrupted(**_: object) -> list:
        task.status = status
        cancel_from_the_loop(waiter)
        await asyncio.Event().wait()
        return []

    task.wait_for_completion = AsyncMock(side_effect=interrupted)
    with caplog.at_level(logging.INFO, logger="aristotle"), pytest.raises(asyncio.CancelledError):
        await _setup([], [], task=task)

    assert caplog.messages[-1] == says
    assert not (repo / "aristotle.toml").exists()


async def test_ctrl_c_during_the_wait_says_how_to_write_the_manifest_later(repo: Path, caplog):
    task = _task(wait=AsyncMock(side_effect=KeyboardInterrupt))

    with caplog.at_level(logging.INFO, logger="aristotle"), pytest.raises(KeyboardInterrupt):
        await _setup([], [], task=task)

    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


@pytest.mark.parametrize(
    ("status", "refresh"),
    [
        (TaskStatus.QUEUED, AsyncMock()),
        (TaskStatus.QUEUED, AsyncMock(side_effect=AristotleAPIError("unavailable", status_code=503))),
        (TaskStatus.IN_PROGRESS, AsyncMock()),
    ],
    ids=["confirmed queued", "refresh fails", "running"],
)
async def test_ctrl_c_during_the_wait_gives_the_cancel_hint_once(
    repo: Path, caplog, status: TaskStatus, refresh: AsyncMock
):
    task = AgentTask(
        project_id=PROJECT_ID,
        agent_task_id="task-queued",
        status=status,
        created_at=datetime.now(),
        last_updated_at=datetime.now(),
        percent_complete=None,
        file_name=None,
        description=None,
        output_summary=None,
    )

    with (
        patch("aristotlelib.agent_task.Question.list_for_task", new=AsyncMock(side_effect=KeyboardInterrupt)),
        patch.object(AgentTask, "refresh", refresh),
        patch("aristotlelib.progress_utils.ProgressDisplay.draw"),
        caplog.at_level(logging.INFO, logger="aristotle"),
        pytest.raises(KeyboardInterrupt),
    ):
        await _setup([], [], task=task)

    assert caplog.text.count(f"aristotle cancel {PROJECT_ID}") == 1
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


async def _interrupt_the_create(interrupt: type[BaseException], sent: bool) -> tuple[AsyncMock, MagicMock]:
    """Run setup, whose create is interrupted by ``interrupt`` once sent if ``sent``, with its project then listed as
    queued; returns the listing mock and the run's task."""
    uploaded_as: list[str] = []

    async def create(**kwargs):
        uploaded_as.append(kwargs["public_file_path"].removesuffix(".tar.gz"))
        if sent:
            create_sent.set(True)
        raise interrupt

    async def listing(**kwargs):
        project = _project().model_copy(update={"description": uploaded_as[0], "latest_run_status": TaskStatus.QUEUED})
        return [project], None

    task = _task(status=TaskStatus.QUEUED)
    task.project_id = PROJECT_ID
    task.cancel = AsyncMock()
    args, action = _parse(["setup"])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "create", AsyncMock(side_effect=create)),
        patch.object(Project, "list_projects", AsyncMock(side_effect=listing)) as listed,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([task], None))),
        pytest.raises(interrupt),
    ):
        await action.run_action(args)
    return listed, task


@pytest.mark.parametrize("interrupt", [asyncio.CancelledError, KeyboardInterrupt])
async def test_an_interrupt_once_the_create_was_sent_cancels_the_setup_run(repo: Path, caplog, interrupt):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        _, task = await _interrupt_the_create(interrupt, sent=True)

    task.cancel.assert_awaited_once()
    assert caplog.messages[-2:] == [
        f"Found it; cancelling the run: https://aristotle.harmonic.fun/projects/{PROJECT_ID}",
        "The run was cancelled.",
    ]


async def test_an_interrupt_before_the_setup_create_is_sent_says_no_project_was_created(repo: Path, caplog):
    listed, task = await _interrupt_the_create(KeyboardInterrupt, sent=False)

    listed.assert_not_awaited()
    task.cancel.assert_not_awaited()
    assert caplog.messages[-1] == "Interrupted before the run was submitted: no project was created."


async def test_an_existing_manifest_is_refused_before_anything_is_uploaded(repo: Path, caplog):
    (repo / "aristotle.toml").write_text("# mine\n")

    code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert (repo / "aristotle.toml").read_text() == "# mine\n"
    assert "already exists. Pass --force to replace it." in caplog.text


async def test_an_unresolved_merge_conflict_stops_setup_before_anything_goes_up(repo: Path, caplog):
    merge_conflict(repo, "fifo.v")

    code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    create.assert_not_awaited()
    assert caplog.messages[-1].startswith(f"Unresolved merge conflicts in {repo}: fifo.v\n")


CI_HINT = "In CI, `aristotle ci` starts from the checkout's top level, so the job reads this manifest with:"


def _subfolders(repo: Path, *folders: str) -> None:
    """Each of ``folders`` in ``repo``, holding a tracked Verilog file."""
    for folder in folders:
        (repo / folder).mkdir(parents=True, exist_ok=True)
        (repo / folder / "block.v").write_text("module block;\nendmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)


async def test_a_manifest_written_in_a_subfolder_says_what_ci_needs_to_read_it(repo: Path, monkeypatch, caplog):
    _subfolders(repo, "hw")
    monkeypatch.chdir(repo / "hw")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert (repo / "hw" / "aristotle.toml").exists()
    assert f"{CI_HINT}\n  aristotle ci --directory hw" in caplog.text


def _link(path: Path, target: Path, folder: bool = False) -> None:
    """A symbolic link at ``path`` to ``target``, or the test skipped where the system won't make one."""
    try:
        path.symlink_to(target, target_is_directory=folder)
    except (OSError, NotImplementedError):
        pytest.skip("needs the right to make symbolic links")


SUBPROJECT_MANIFESTS = [
    pytest.param("a file", id="a file"),
    pytest.param("a broken link", id="a broken link, which `aristotle ci` run here finds and stops at"),
    pytest.param("a link to a folder", id="a link to a folder, which `aristotle ci` run here finds and stops at"),
]
"""What ``hw/aristotle.toml`` can be, for _subprojects_manifest()."""


def _subprojects_manifest(repo: Path, kind: str) -> None:
    """``hw/aristotle.toml`` in ``repo``, as ``kind`` of SUBPROJECT_MANIFESTS says."""
    if kind == "a file":
        (repo / "hw" / "aristotle.toml").write_text("# hw\n")
    elif kind == "a broken link":
        _link(repo / "hw" / "aristotle.toml", Path("..", "common", "aristotle.toml"))
    else:
        (repo / "hw" / "cfg").mkdir()
        _link(repo / "hw" / "aristotle.toml", Path("cfg"), folder=True)


@pytest.mark.parametrize("kind", SUBPROJECT_MANIFESTS)
async def test_from_below_a_subprojects_manifest_setup_refuses_to_hide_it(repo: Path, monkeypatch, caplog, kind: str):
    _subfolders(repo, "hw/rtl")
    _subprojects_manifest(repo, kind)
    monkeypatch.chdir(repo / "hw" / "rtl")

    code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert not (repo / "hw" / "rtl" / "aristotle.toml").exists()
    reads = "reads" if kind == "a file" else "finds"
    assert (
        f"{repo / 'hw' / 'aristotle.toml'} already exists, and `aristotle ci` run here {reads} it. Pass --force to "
        "replace it, or --directory . to set up this folder on its own."
    ) in caplog.text


@pytest.mark.parametrize("kind", SUBPROJECT_MANIFESTS)
async def test_force_from_below_a_subprojects_manifest_replaces_that_one(repo: Path, monkeypatch, caplog, kind: str):
    _subfolders(repo, "hw/rtl")
    _subprojects_manifest(repo, kind)
    monkeypatch.chdir(repo / "hw" / "rtl")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, create = await _setup(["--force"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert [p.id for p in manifest.load(repo / "hw" / "aristotle.toml").properties] == ["p"]
    assert not (repo / "hw" / "aristotle.toml").is_symlink()
    assert not (repo / "common").exists() and not (repo / "hw" / "cfg" / "aristotle.toml").exists()
    assert not (repo / "hw" / "rtl" / "aristotle.toml").exists()
    assert f"{CI_HINT}\n  aristotle ci --directory hw" in caplog.text
    reads = "reads" if kind == "a file" else "finds"
    assert (
        f"Setting up {repo / 'hw'}, whose aristotle.toml `aristotle ci` run here {reads}, and replacing it. Pass "
        "--directory . to set up this folder on its own."
    ) in caplog.messages
    assert "aristotle ci --dry-run --directory .." in caplog.text


async def test_a_folder_named_like_the_manifest_at_the_top_is_passed_over_as_ci_passes_over_it(
    repo: Path, monkeypatch, caplog
):
    _subfolders(repo, "hw/rtl")
    (repo / "aristotle.toml").mkdir()
    monkeypatch.chdir(repo / "hw" / "rtl")

    code, _ = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert (repo / "hw" / "rtl" / "aristotle.toml").is_file()


async def test_force_says_nothing_of_replacing_when_a_later_check_refuses(repo: Path, monkeypatch, caplog):
    _subfolders(repo, "hw/rtl")
    (repo / "hw" / "aristotle.toml").write_text("# hw\n")
    monkeypatch.chdir(repo / "hw" / "rtl")
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)

    code, create = await _setup(["--force"], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert "runs only at a terminal" in caplog.text
    assert "Setting up" not in caplog.text


async def test_directory_dot_sets_up_a_folder_below_a_manifest_on_its_own(repo: Path, monkeypatch):
    (repo / "aristotle.toml").write_text("# top\n")
    _subfolders(repo, "docs")
    monkeypatch.chdir(repo / "docs")

    code, _ = await _setup(["--directory", "."], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert (repo / "aristotle.toml").read_text() == "# top\n"
    assert [p.id for p in manifest.load(repo / "docs" / "aristotle.toml").properties] == ["p"]


async def test_a_manifest_in_another_checkout_from_the_folder_set_up_gets_no_ci_line(
    repo: Path, tmp_path_factory, caplog
):
    outside = tmp_path_factory.mktemp("outside")
    _subfolders(repo, "hw")

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code, _ = await _setup(
            ["--from", PROJECT_ID, "--directory", str(outside), "--manifest", "hw/aristotle.toml"],
            [_proposal("p", "It holds.", 1)],
            task=_task(),
        )

    assert code == EXIT_SUCCESS
    assert (repo / "hw" / "aristotle.toml").exists()
    assert CI_HINT not in caplog.text


@pytest.mark.parametrize(
    ("argv", "written"),
    [([], "aristotle.toml"), (["--directory", "hw"], "hw/aristotle.toml")],
    ids=["top level", "--directory from the top"],
)
async def test_no_ci_hint_when_the_dry_run_command_already_reads_the_manifest(repo: Path, argv, written, caplog):
    _subfolders(repo, "hw")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(argv, [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert (repo / written).exists()
    assert CI_HINT not in caplog.text


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="POSIX symlinks")
async def test_a_dangling_symlink_counts_as_an_existing_manifest(repo: Path):
    (repo / "aristotle.toml").symlink_to(repo / "missing.toml")

    code, _ = await _setup([], [])

    assert code == EXIT_USAGE_ERROR


async def test_force_replaces_an_existing_manifest(repo: Path):
    (repo / "aristotle.toml").write_text("# mine\n")

    code, _ = await _setup(["--force"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert [p.id for p in manifest.load(repo / "aristotle.toml").properties] == ["p"]


async def test_a_manifest_created_during_the_run_is_not_replaced(repo: Path, caplog):
    async def wait(**_kwargs):
        (repo / "aristotle.toml").write_text("# meanwhile\n")
        return []

    code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=_task(wait=AsyncMock(side_effect=wait)))

    assert code == EXIT_USAGE_ERROR
    assert (repo / "aristotle.toml").read_text() == "# meanwhile\n"
    assert f"aristotle ci setup --from {PROJECT_ID} --force" in caplog.text


async def test_a_write_error_says_how_to_write_the_manifest_once_fixed(repo: Path, caplog):
    args, action = _parse(["setup"])
    assert action.preflight(args) is None

    with (
        patch.object(Project, "create", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
        patch("aristotlelib.cli.ci_setup.open", side_effect=PermissionError(13, "Permission denied"), create=True),
    ):
        code = await action.run_action(args)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert "Permission denied" in caplog.text
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


async def test_a_manifest_path_in_a_missing_directory_is_refused(repo: Path, caplog):
    code, create = await _setup(["--manifest", "nowhere/aristotle.toml"], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert f"Cannot write {Path('nowhere', 'aristotle.toml')}: nowhere does not exist; make it first." in caplog.text


async def test_a_manifest_path_under_a_file_is_refused_as_not_a_directory(repo: Path, caplog):
    (repo / "notes").write_text("not a folder\n")

    code, create = await _setup(["--manifest", "notes/aristotle.toml"], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert f"Cannot write {Path('notes', 'aristotle.toml')}: notes is not a directory." in caplog.text


async def test_a_manifest_outside_any_repository_gets_no_git_commands(repo: Path, tmp_path_factory, caplog):
    outside = tmp_path_factory.mktemp("outside") / "aristotle.toml"

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(["--manifest", str(outside)], [_proposal("p", "The FIFO never overflows.", 1)])

    assert code == EXIT_SUCCESS
    assert outside.exists()
    assert "git add" not in caplog.text and "git -C" not in caplog.text
    assert f"{outside} is outside any git repository, so `aristotle ci` reads it only with --manifest." in caplog.text


@pytest.mark.parametrize("git_fails", [without_git, refusing_git], ids=["missing", "refusing"])
def test_a_checkout_git_cannot_read_still_counts_as_a_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch, git_fails
):
    # So that ci setup --from gives the git commands to commit its manifest, not the advice to pass --manifest.
    git_fails(monkeypatch, repo)

    assert _in_repository(repo)


async def _setup_from(
    repo: Path,
    files: dict[str, str],
    declarations,
    task: MagicMock | None = None,
    uploaded: dict[str, str] | bytes | None = None,
    published: dict[str, str | bytes] | None = None,
    conversation: bool = False,
) -> str:
    """Track ``files`` in ``repo``, run ``ci setup --from`` on ``declarations`` of a project, a ``conversation`` or one
    with tasks, whose one run is ``task``, whose files are ``uploaded`` and that ``published`` Lean files, and return
    the manifest it wrote."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    if files:
        subprocess.run(["git", "-C", str(repo), "add", *files], check=True)
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(
            Project, "from_id", AsyncMock(return_value=_project().model_copy(update={"conversation": conversation}))
        ),
    ):
        code, _ = await _setup(
            ["--from", PROJECT_ID], declarations, task=task or _task(), uploaded=uploaded, published=published
        )
    assert code == EXIT_SUCCESS
    return (repo / "aristotle.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("description", "reason"),
    [
        (
            "The arbiter grants per the input contract.",
            'it says "the input contract", which may refer to the conversation of the run it was copied from',
        ),
        ("As agreed, a request is held until granted.", 'it says "As agreed"'),
        (
            "With CREDITS fixed to 4, the counter never exceeds CREDITS.",
            'it says "CREDITS fixed to 4", and the code sets CREDITS only to 2 in credit.v',
        ),
        (
            "The counter never exceeds CREDITS. Assumes: as agreed, grant is low in reset.",
            'its assumptions say "as agreed"',
        ),
        (
            "The counter never exceeds CREDITS. Assumes: CREDITS is 4.",
            'its assumptions say "CREDITS is 4", and the code sets CREDITS only to 2 in credit.v',
        ),
    ],
)
async def test_from_flags_a_property_that_leans_on_the_run_it_copies(repo: Path, caplog, description: str, reason: str):
    declarations = [_proposal("leans", description, 1), _proposal("stands", "With CREDITS = 2, count stays low.", 2)]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo, {"credit.v": "module credit #(parameter CREDITS = 2) (input clk);\nendmodule\n"}, declarations
        )

    assert f"; check it before you commit: {reason}" in text
    assert text.count("check it before you commit") == 1
    assert "Check leans before you commit" in caplog.text


@pytest.mark.parametrize(
    ("files", "description"),
    [
        ({"defs.vh": "`define DATA_WIDTH 32 // bits\n"}, "DATA_WIDTH is 32."),
        ({"queue.rs": "const MAX_LEN: usize = 64;\n"}, "The queue holds at most MAX_LEN = 64 items."),
        (
            {"buf.h": "#define BUF_SIZE 256U\n#define SLOTS (8)\n"},
            "With BUF_SIZE of 256 and SLOTS of 8, nothing drops.",
        ),
        ({"fifo.v": "module fifo #(parameter DEPTH = 8'd16) ();\nendmodule\n"}, "DEPTH is 16."),
        (
            {"fifo.v": "module fifo #(parameter DEPTH = 4) ();\nendmodule\n", "top.v": "fifo #(.DEPTH(16)) u ();\n"},
            "DEPTH is 16.",
        ),
        ({"fifo.v": "module fifo #(parameter DEPTH = 2 ** AW) ();\nendmodule\n"}, "DEPTH is 8."),
        ({"fifo.v": "module fifo (input RST);\nendmodule\n"}, "When RST is 1, the FIFO of 4 entries empties."),
        ({"read.c": "int n;\n"}, "read returns as many bytes as requested within this session."),
        (
            {
                "defs.vh": "`ifndef DEFS_VH\n`define DEFS_VH\n\n`define DATA_WIDTH 32\n`endif\n",
                "fifo.v": "module fifo #(parameter DATA_WIDTH = 8) ();\nendmodule\n",
            },
            "A word holds DATA_WIDTH bits. Assumes: DATA_WIDTH is 32.",
        ),
        ({"uart.h": "#define UART_CR (*(volatile unsigned *)0x4000C030)\n"}, "UART_CR is 1 after reset."),
        ({"fsm.c": "switch (s) { case IDLE: n = 2; }\n"}, "IDLE is 0 at reset."),
        ({"count.sv": "module c; logic [WIDTH:0] count = 0; endmodule\n"}, "WIDTH is 4."),
        ({"defs.vh": "// d\xe9finitions\n`define DEPTH 16\n", "fifo.v": "localparam DEPTH = 4;\n"}, "DEPTH is 16."),
        ({"fifo.v": "localparam MSB = 7;\nlocalparam TIMEOUT = 2;\n"}, "Bit MSB of 8-bit count; TIMEOUT is 1.5 ms."),
        ({"fifo.v": "localparam DEPTH = 16;\n"}, "DEPTH is " + "9" * 5000 + "."),
        ({"fifo.v": "localparam WIDTH = 16;\nlocalparam DEPTH = 16;\n"}, "`WIDTH` is `4`-bit; `DEPTH` is `4`.5."),
    ],
)
async def test_from_leaves_a_value_the_code_may_set_and_ordinary_wording_alone(
    repo: Path, files: dict[str, str], description: str
):
    for name, text in files.items():
        # Latin-1, as an older header may be.
        (repo / name).write_bytes(text.encode("latin-1"))
    subprocess.run(["git", "-C", str(repo), "add", *files], check=True)

    text = await _setup_from(repo, {}, [_proposal("p", description, 1)])

    assert "check it before you commit" not in text


@pytest.mark.parametrize(
    ("description", "quoted"),
    [
        ("When DEPTH is 2 or more, the FIFO never overflows.", "DEPTH is 2"),
        ("With `DEPTH` fixed to `4`, count stays below it.", "`DEPTH` fixed to `4`"),
    ],
)
async def test_from_quotes_the_value_it_flags(repo: Path, description: str, quoted: str):
    text = await _setup_from(repo, {"fifo.v": "localparam DEPTH = 16;\n"}, [_proposal("p", description, 1)])

    assert f'check it before you commit: it says "{quoted}", and the code sets DEPTH only to 16 in fifo.v' in text


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root reads any directory")
async def test_from_skips_a_file_it_cannot_reach(repo: Path):
    (repo / "locked").mkdir()
    (repo / "locked" / "defs.vh").write_text("`define DEPTH 16\n")
    subprocess.run(["git", "-C", str(repo), "add", "locked/defs.vh"], check=True)
    (repo / "locked").chmod(0)
    try:
        text = await _setup_from(repo, {"fifo.v": "localparam DEPTH = 4;\n"}, [_proposal("p", "DEPTH is 8.", 1)])
    finally:
        (repo / "locked").chmod(0o755)

    assert 'it says "DEPTH is 8", and the code sets DEPTH only to 4 in fifo.v' in text


def test_from_reads_a_long_line_in_linear_time(repo: Path):
    (repo / "data.c").write_text("AB: " * 50_000 + "(*p) " * 40_000 + ".A(" * 50_000 + "\n")
    # An unpaired quote, then quotes escaped up to a last backslash with no newline after it.
    (repo / "quotes.h").write_text("'\"'\n" + "  X('\\\"') \\\n" * 16_000 + "\\")
    subprocess.run(["git", "-C", str(repo), "add", "data.c", "quotes.h"], check=True)
    # This thread's CPU time, which leaves out git's listing of the files and a busy runner's waits.
    started = time.thread_time()

    _code_values(repo)

    # A scan from each `NAME:`, `(*` or `.NAME(` to the end of the line took minutes.
    assert time.thread_time() - started < 10


def test_attributes_are_removed_as_the_regex_removed_them():
    """Every line of up to 8 of `(`, `*`, `)` and `a`, then longer random ones, against the regex it replaced."""
    regex = re.compile(r"\(\*.*?\*\)")
    lines = ["".join(chars) for size in range(9) for chars in itertools.product("(*)a", repeat=size)]
    rng = random.Random(3383)
    lines += ["".join(rng.choices("(*) a", k=rng.randrange(300))) for _ in range(2000)]

    for line in lines:
        assert _without_attributes(line) == regex.sub("", line), line


def test_a_line_of_attributes_never_closed_is_read_in_linear_time():
    line = "(*" * 60_000
    started = time.monotonic()

    assert _code((line,)) == [line]
    # The regex took a minute: from each `(*`, it searched the rest of the line for a `*)`.
    assert time.monotonic() - started < 1


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_from_reads_regular_source_files_only(repo: Path):
    os.mkfifo(repo / "pipe")
    (repo / "model.v").symlink_to(repo / "pipe")
    (repo / "fifo.v").write_text("module fifo #(parameter DEPTH = 4) ();\nendmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "model.v", "fifo.v"], check=True)
    values: dict[str, dict[int | None, str]] = {}

    # Reading the pipe would block until something writes to it.
    reader = threading.Thread(target=lambda: values.update(_code_values(repo)), daemon=True)
    reader.start()
    reader.join(30)

    assert not reader.is_alive()
    assert values == {"DEPTH": {4: "fifo.v"}}


async def test_from_warns_of_nothing_it_would_not_upload(repo: Path, caplog):
    (repo / "notes.v").write_text("module notes; endmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "notes.v"], check=True)
    (repo / ".gitignore").write_text("notes.v\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(
            repo, {"fifo.v": "module fifo #(parameter DEPTH = 4) ();\nendmodule\n"}, [_proposal("p", "DEPTH is 8.", 1)]
        )

    assert "Not uploading" not in caplog.text


async def test_from_warns_of_a_property_whose_file_the_repository_does_not_have(repo: Path, caplog):
    pending = {"status": DeclarationStatus.IN_PROGRESS}
    anchor = "a_ok: assert property (@(posedge clk) ok);"
    declarations = [
        _proposal("moved", "Credits never exceed 4.", 1, source_file="original/credit.sv", **pending),
        _proposal("here", "The FIFO never overflows.", 2, source_file="rtl/fifo.v", **pending),
        _proposal("nested", "The FIFO never underflows.", 3, source_file="fifo.v", **pending),
        _proposal("dotted", "The FIFO keeps order.", 4, source_file="./rtl/../rtl/fifo.v", **pending),
        _proposal("external", "Each macro is guarded.", 5, source_file="_ext/common/defs.svh", **pending),
        _proposal(
            "assertion", "The assertion a_ok holds.", 6, source_file="original/top.sv", source_anchor=anchor, **pending
        ),
        _proposal("untracked", "The scratch model agrees.", 7, source_file="scratch.v", **pending),
        _proposal("prose", "In `original/credit.sv`, credits never exceed 4.", 8, **pending),
        _proposal("spaced", "The ALU never overflows.", 9, source_file="my lab/alu.v", **pending),
        _proposal("rooted", "The FIFO drains.", 10, source_file="/rtl/fifo.v", **pending),
    ]
    (repo / "scratch.v").write_text("module scratch;\nendmodule\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo, {"rtl/fifo.v": "module fifo;\nendmodule\n", "my lab/alu.v": "module alu;\nendmodule\n"}, declarations
        )

    assert "# Fifo.moved (original/credit.sv); its file, original/credit.sv, isn't in the repository\n" in text
    assert 'property = "Credits never exceed 4. (In `original/credit.sv`.)"' in text
    assert "# Fifo.here (rtl/fifo.v)\n" in text
    assert "# Fifo.nested (fifo.v)\n" in text
    assert "# Fifo.dotted (./rtl/../rtl/fifo.v)\n" in text
    assert "# Fifo.external (_ext/common/defs.svh)\n" in text
    assert (
        "# Fifo.assertion (original/top.sv); Aristotle describes it as: The assertion a_ok holds; its file, "
        "original/top.sv, isn't in the repository\n" in text
    )
    assert 'identifier = "a_ok"' in text
    assert "# Fifo.untracked (scratch.v); its file, scratch.v, isn't in the repository\n" in text
    assert "# Fifo.prose\n" in text
    assert "# Fifo.spaced (my lab/alu.v)\n" in text
    assert "# Fifo.rooted (/rtl/fifo.v)\n" in text
    assert (
        "moved, assertion, untracked are about files that aren't in the repository: original/credit.sv, "
        "original/top.sv, scratch.v. Correct each, or track those files, before you commit."
    ) in caplog.text


async def test_from_lists_the_repository_only_for_a_property_with_a_file(repo: Path, monkeypatch):
    listed: list[Path] = []
    monkeypatch.setattr("aristotlelib.cli.ci_setup._repository_files", listed.append)

    await _setup_from(repo, {}, [_proposal("plain", "In `original/credit.sv`, the FIFO never overflows.", 1)])

    assert listed == []


async def test_from_warns_once_of_a_file_several_properties_are_about(repo: Path, caplog):
    declarations = [
        _proposal(name, "It holds.", minute, source_file="original/credit.sv") for minute, name in enumerate("ab")
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(repo, {}, declarations)

    assert (
        "a, b are about a file that isn't in the repository: original/credit.sv. Correct each, or track that file, "
        "before you commit."
    ) in caplog.text


async def test_from_a_checkout_git_refuses_writes_without_checking_for_missing_files(repo: Path, monkeypatch, caplog):
    refusing_git(monkeypatch, repo)
    declarations = [_proposal("moved", "In `original/credit.sv`, it holds.", 1, source_file="original/credit.sv")]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations)

    assert "# Fifo.moved (original/credit.sv); proved when proposed\n" in text
    assert "in the repository" not in caplog.text


async def test_a_setup_run_of_this_repository_is_not_checked_for_missing_files(repo: Path, caplog):
    declarations = [_proposal("p", "In `original/credit.sv`, it holds.", 1, source_file="original/credit.sv")]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert "in the repository" not in caplog.text
    assert "in the repository" not in (repo / "aristotle.toml").read_text()


def _ci_run(*properties: manifest.RequestedProperty, recorded: bool = True, expectations: bool = True) -> MagicMock:
    """A finished run of `aristotle ci` on a manifest of ``properties``, its prompt ending with the run's record unless
    not ``recorded``, which records the manifest's expectations unless not ``expectations``, as runs before did."""
    checked = manifest.Manifest(path=Path("aristotle.toml"), properties=list(properties))
    prompt = runner.build_manifest_prompt(checked, scope.ScopeResult(upload_files=[], focus_files=[]))
    if recorded:
        expected = expectations_digest(checked) if expectations else None
        prompt += f"\n\n{RunRecord(None, '0' * 64, manifest_digest(checked), expected).prompt_ending}"
    task = _task()
    newest = task.get_events.return_value

    async def events(limit: int = 50, newest_first: bool = True, **kwargs):
        return newest if newest_first else ([MagicMock(event_type=EventType.MESSAGE, content=prompt)], None)

    task.get_events = AsyncMock(side_effect=events)
    return task


def _uploaded(*properties: manifest.RequestedProperty, name: str = "aristotle.toml") -> dict[str, str]:
    """A project's files: the code, and a manifest of ``properties`` at ``name``."""
    return {"fifo.v": "module fifo;\nendmodule\n", name: manifest.render(list(properties), header=[])}


CI_RUN_PROPERTIES = (
    manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_ack", assumptions="assert_en is 1 after reset."),
    manifest.RequestedProperty(
        "never_overflows",
        manifest.Kind.NATURAL_LANGUAGE,
        "The FIFO never accepts a write while full.",
        assumptions="push is low in reset.",
    ),
    manifest.RequestedProperty(
        "parse", manifest.Kind.C_FUNCTION_NO_UB, "parse_header", property_result_id="result-parse"
    ),
    manifest.RequestedProperty(
        "demo", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises underflow.", expect_refuted=True
    ),
    manifest.RequestedProperty("dropped", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
)

CI_RUN_DECLARATIONS = [
    _proposal(
        "ack", "The SystemVerilog assertion top.assert_ack holds, with assert_en 1 after reset: ack follows req.", 1
    ),
    _proposal("never_overflows", "In fifo, a write while full is dropped, assuming push is low in reset.", 2),
    _proposal("parse", "parse_header reads within its buffer.", 3),
    _proposal("suggested", "Count resets to 0.", 4),
    _proposal(
        "demo",
        "Popping an empty FIFO raises underflow.",
        5,
        status=DeclarationStatus.REFUTED,
        evidence=DeclarationEvidence.COUNTEREXAMPLE,
    ),
]


async def test_from_an_aristotle_ci_project_keeps_its_manifests_kinds_statements_assumptions_and_expect(
    repo: Path, caplog
):
    top = (
        "module top (input clk, input req, output ack);\n  assert_ack: assert property (@(posedge clk) req |=> ack);\n"
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo,
            {"top.sv": f"{top}endmodule\n"},
            CI_RUN_DECLARATIONS,
            task=_ci_run(*CI_RUN_PROPERTIES),
            uploaded=_uploaded(*CI_RUN_PROPERTIES),
        )

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.id, p.kind, p.statement, p.assumptions, p.expect_refuted) for p in written] == [
        ("ack", manifest.Kind.SVA, "top.assert_ack", "assert_en is 1 after reset.", False),
        (
            "never_overflows",
            manifest.Kind.NATURAL_LANGUAGE,
            "The FIFO never accepts a write while full.",
            "push is low in reset.",
            False,
        ),
        ("parse", manifest.Kind.C_FUNCTION_NO_UB, "parse_header", None, False),
        ("suggested", manifest.Kind.NATURAL_LANGUAGE, "Count resets to 0.", None, False),
        ("demo", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises underflow.", None, True),
        ("dropped", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored.", None, False),
    ]
    assert [p.property_result_id for p in written] == [None, None, "result-parse", None, None, None]
    assert (
        "# Fifo.ack; proved when proposed; Aristotle describes it as: The SystemVerilog assertion top.assert_ack holds, "
        "with assert_en 1 after reset: ack follows req.\n" in text
    )
    assert (
        "# Fifo.parse; proved when proposed; Aristotle describes it as: parse_header reads within its buffer.\n" in text
    )
    assert "# Fifo.demo; refuted when proposed, a deliberate counterexample\n" in text
    assert (
        "# dropped; the project has no property under this id, as when the `aristotle ci` run never got to it or a run "
        "removed it\n" in text
    )
    assert (
        "The project this copies has no property under dropped, which its `aristotle ci` run's manifest lists, as when "
        "the run never got to it or a run removed it, so it is written as the manifest had it, with no verdict yet: "
        "remove it if you no longer want it checked."
    ) in caplog.text
    # The manifest's expect is the user's, not something Aristotle said.
    assert "on purpose" not in caplog.text
    assert "already refuted" not in caplog.text
    assert "files hold no manifest" not in caplog.text


async def test_from_an_aristotle_ci_project_warns_of_a_proof_its_manifest_expects_to_be_refuted(repo: Path, caplog):
    checked = (
        manifest.RequestedProperty(
            "fixed", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises underflow.", expect_refuted=True
        ),
        manifest.RequestedProperty(
            "pending", manifest.Kind.NATURAL_LANGUAGE, "A full FIFO drops the write.", expect_refuted=True
        ),
        manifest.RequestedProperty("broken", manifest.Kind.NATURAL_LANGUAGE, "Count never wraps."),
    )
    declarations = [
        _proposal("fixed", None, 1),
        _proposal("pending", None, 2, status=DeclarationStatus.IN_PROGRESS),
        _proposal("broken", None, 3, status=DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations, task=_ci_run(*checked), uploaded=_uploaded(*checked))

    assert [p.expect_refuted for p in manifest.load(repo / "aristotle.toml").properties] == [True, True, False]
    assert (
        "# Fifo.fixed; proved when proposed, so CI fails on it as it stands: the manifest expects it to be refuted\n"
        in text
    )
    assert "# Fifo.pending\n" in text
    assert (
        "Aristotle proved fixed, though the manifest this copies expects it to be refuted, so `aristotle ci` fails on "
        'it as it stands: remove expect = "refuted" from it if it should hold.'
    ) in caplog.text
    assert "# Fifo.broken; refuted when proposed, so CI fails on it as it stands\n" in text
    assert "Aristotle already refuted broken, so `aristotle ci` fails on it as it stands." in caplog.text
    assert "on purpose" not in caplog.text


async def test_from_an_aristotle_ci_project_leaves_a_proof_a_later_run_restated_to_its_restated_warning(
    repo: Path, caplog
):
    checked = (
        manifest.RequestedProperty("demo", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises.", expect_refuted=True),
    )
    run = _ci_run(*checked)
    run.agent_task_id = "ci-run"
    follow_up = _task()
    follow_up.agent_task_id = "follow-up"
    follow_up.created_at = datetime(2026, 1, 3)
    restated = _proposal("demo", "Pop on empty is ignored.", 1).model_copy(
        update={"last_updated": datetime(2026, 1, 4)}
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from_listing([restated], [follow_up, run], run, _uploaded(*checked))

    text = (repo / "aristotle.toml").read_text()
    assert [p.expect_refuted for p in manifest.load(repo / "aristotle.toml").properties] == [True]
    assert (
        "# Fifo.demo; proved when proposed; a later run changed it after the `aristotle ci` run; Aristotle describes it "
        "as: Pop on empty is ignored.\n" in text
    )
    # The later run's proof is of its own statement, which says nothing of the manifest's.
    assert "Aristotle proved" not in caplog.text
    assert "A later run changed demo after the `aristotle ci` run this copies" in caplog.text


EDITED = manifest.render([manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_req")], header=[])
"""A manifest a later run changed: the same id, another assertion."""

RUN_CHECKED = (
    manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_ack"),
    manifest.RequestedProperty("unreached", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
)
"""The manifest a run checked, whose digest its record gives."""

SPANNING = gzip.decompress(
    _archive_bytes({"aristotle.toml": manifest.render(list(RUN_CHECKED), header=[f"line {n}" for n in range(2000)])})
)
"""An uncompressed archive whose one file, the run's manifest, runs through its middle."""

COMPRESSED = gzip.compress(SPANNING)
TRUNCATED = COMPRESSED[: len(COMPRESSED) // 2]
CORRUPT = gzip.compress(SPANNING[: len(SPANNING) // 2]) + b"not gzip"


@pytest.mark.parametrize(
    "layout",
    [
        {"ci/props.toml": "checked"},
        {
            "pyproject.toml": '[project]\nname = "fifo"\n',
            "notes.toml": "[[",
            "old/aristotle.toml": EDITED,
            "aristotle.toml": "checked",
        },
        {"hw/aristotle.toml": "checked"},
    ],
    ids=["under another name", "beside other TOML files", "in a folder"],
)
async def test_from_an_aristotle_ci_project_finds_the_manifest_its_run_checked_by_its_digest(repo: Path, layout):
    checked = (manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_ack", assumptions="en is 1."),)
    text = manifest.render(list(checked), header=[])
    uploaded = {name: text if content == "checked" else content for name, content in layout.items()}

    await _setup_from(repo, {}, [_proposal("ack", "Ack follows req.", 1)], task=_ci_run(*checked), uploaded=uploaded)

    assert [(p.kind, p.statement, p.assumptions) for p in manifest.load(repo / "aristotle.toml").properties] == [
        (manifest.Kind.SVA, "top.assert_ack", "en is 1.")
    ]


@pytest.mark.parametrize(
    "uploaded",
    [
        None,
        {"aristotle.toml": EDITED},
        {"fifo.v": "module fifo;\nendmodule\n"},
        b"not an archive",
        TRUNCATED,
        CORRUPT,
        {"aristotle.toml": "#" * (4 * 1024 * 1024) + "\n" + manifest.render(list(RUN_CHECKED), header=[])},
    ],
    ids=["no files", "changed", "not uploaded", "unreadable", "truncated", "corrupt", "too large"],
)
async def test_from_an_aristotle_ci_project_whose_files_lack_its_manifest_writes_descriptions(
    repo: Path, caplog, uploaded
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo,
            {},
            [_proposal("ack", "Ack follows the input contract.", 1)],
            task=_ci_run(*RUN_CHECKED),
            uploaded=uploaded,
        )

    # The manifest's unreached, which the project lists nothing under, is unknown without the manifest.
    assert [(p.kind, p.statement) for p in manifest.load(repo / "aristotle.toml").properties] == [
        (manifest.Kind.NATURAL_LANGUAGE, "Ack follows the input contract.")
    ]
    # Written from its description, which may lean on the assumptions the manifest gave it.
    assert 'check it before you commit: it says "the input contract"' in text
    assert (
        f"Project {PROJECT_ID}'s files hold no manifest with the properties its `aristotle ci` run checked, as when it "
        "wasn't committed or a later run changed it, so the properties the project lists are written from Aristotle's "
        "descriptions, which may lose the kinds, `assumptions` and `expect` that manifest gave them, and one it lists "
        "nothing under is left out: compare them with that manifest before you commit."
    ) in caplog.text


EXPECTED = (
    manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_ack"),
    manifest.RequestedProperty(
        "demo", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises underflow.", expect_refuted=True
    ),
)
"""A manifest whose second property is a deliberate counterexample."""

UNEXPECTED = (EXPECTED[0], dataclasses.replace(EXPECTED[1], expect_refuted=False))
"""The same properties, none of them expected to be refuted."""

EXPECTED_DECLARATIONS = [
    _proposal("ack", "Ack follows req.", 1),
    _proposal("demo", "Pop on empty raises underflow.", 2),
]


def _two_manifests(first: tuple[manifest.RequestedProperty, ...], second: tuple[manifest.RequestedProperty, ...]):
    """A project's files: the code, and a manifest of ``first`` before one of ``second``."""
    return {
        "fifo.v": "module fifo;\nendmodule\n",
        "aristotle.toml": manifest.render(list(first), header=[]),
        "ci/other.toml": manifest.render(list(second), header=[]),
    }


@pytest.mark.parametrize("checked_first", [True, False], ids=["checked first", "checked second"])
@pytest.mark.parametrize("checked", [EXPECTED, UNEXPECTED], ids=["one expected refuted", "none expected refuted"])
async def test_from_copies_expect_only_from_the_manifest_whose_expectations_its_run_recorded(
    repo: Path, caplog, checked, checked_first: bool
):
    other = UNEXPECTED if checked is EXPECTED else EXPECTED
    uploaded = _two_manifests(checked, other) if checked_first else _two_manifests(other, checked)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(repo, {}, EXPECTED_DECLARATIONS, task=_ci_run(*checked), uploaded=uploaded)

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.kind, p.statement, p.expect_refuted) for p in written] == [
        (p.kind, p.statement, p.expect_refuted) for p in checked
    ]
    assert "recorded expectations" not in caplog.text
    assert "other expectations" not in caplog.text


async def test_from_writes_descriptions_where_the_files_hold_its_runs_manifest_only_with_other_expectations(
    repo: Path, caplog
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(repo, {}, EXPECTED_DECLARATIONS, task=_ci_run(*EXPECTED), uploaded=_uploaded(*UNEXPECTED))

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.kind, p.statement, p.expect_refuted) for p in written] == [
        (manifest.Kind.NATURAL_LANGUAGE, "Ack follows req.", False),
        (manifest.Kind.NATURAL_LANGUAGE, "Pop on empty raises underflow.", False),
    ]
    assert (
        f"Project {PROJECT_ID}'s files hold the properties its `aristotle ci` run checked only with other expectations "
        "than that run recorded, as when a later run changed an `expect`, so the properties the project lists are "
        "written from Aristotle's descriptions, which may lose the kinds, `assumptions` and `expect` that manifest gave "
        "them, and one it lists nothing under is left out: compare them with that manifest before you commit."
    ) in caplog.messages


async def test_from_a_run_recorded_before_expectations_writes_descriptions_where_its_manifests_differ_in_expect(
    repo: Path, caplog
):
    uploaded = _two_manifests(EXPECTED, UNEXPECTED)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(
            repo, {}, EXPECTED_DECLARATIONS, task=_ci_run(*EXPECTED, expectations=False), uploaded=uploaded
        )

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.kind, p.expect_refuted) for p in written] == [
        (manifest.Kind.NATURAL_LANGUAGE, False),
        (manifest.Kind.NATURAL_LANGUAGE, False),
    ]
    assert (
        f"Project {PROJECT_ID}'s files hold the properties its `aristotle ci` run checked in manifests whose `expect` "
        "differ, and that run's record, from before `aristotle ci` recorded expectations, doesn't say which it "
        "checked, so the properties the project lists are written from Aristotle's descriptions, which may lose the "
        "kinds, `assumptions` and `expect` that manifest gave them, and one it lists nothing under is left out: "
        "compare them with that manifest before you commit."
    ) in caplog.messages


@pytest.mark.parametrize(
    "uploaded", [_uploaded(*EXPECTED), _two_manifests(EXPECTED, EXPECTED)], ids=["one manifest", "two that agree"]
)
async def test_from_a_run_recorded_before_expectations_copies_its_manifest_and_warns_its_expect_is_unchecked(
    repo: Path, caplog, uploaded
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(
            repo, {}, EXPECTED_DECLARATIONS, task=_ci_run(*EXPECTED, expectations=False), uploaded=uploaded
        )

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.kind, p.statement, p.expect_refuted) for p in written] == [
        (p.kind, p.statement, p.expect_refuted) for p in EXPECTED
    ]
    assert (
        f"Project {PROJECT_ID}'s `aristotle ci` run was recorded before `aristotle ci` recorded expectations, so which "
        'properties this marks expect = "refuted" is as the project\'s files have it, which may not be what that run '
        "checked: make sure it is what you mean before you commit."
    ) in caplog.messages


BROKEN_AFTER = gzip.compress(
    gzip.decompress(
        _archive_bytes(
            {
                "aristotle.toml": manifest.render(list(EXPECTED), header=[]),
                "noise.v": random.Random(0).randbytes(100_000).hex(),
            }
        )
    )
)
"""An archive whose first file is EXPECTED's manifest, and whose second, incompressible, runs on past where it breaks."""


@pytest.mark.parametrize("expectations", [True, False], ids=["recorded", "recorded before"])
async def test_from_an_archive_that_breaks_off_after_the_runs_manifest(repo: Path, caplog, expectations: bool):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(
            repo,
            {},
            EXPECTED_DECLARATIONS,
            task=_ci_run(*EXPECTED, expectations=expectations),
            uploaded=BROKEN_AFTER[: len(BROKEN_AFTER) // 2],
        )

    written = manifest.load(repo / "aristotle.toml").properties
    # Only a record of the expectations vouches for the manifest before the files that couldn't be read.
    assert [p.kind for p in written] == (
        [p.kind for p in EXPECTED] if expectations else [manifest.Kind.NATURAL_LANGUAGE] * len(EXPECTED)
    )
    unread = (
        f"Project {PROJECT_ID}'s files couldn't be read in full, and those read don't settle which manifest its "
        "`aristotle ci` run checked, so the properties the project lists are written from Aristotle's descriptions"
    )
    assert (unread in caplog.text) is not expectations


async def test_from_an_aristotle_ci_project_flags_a_value_but_not_the_wording_of_its_manifest(repo: Path):
    checked = (
        manifest.RequestedProperty("vendor", manifest.Kind.NATURAL_LANGUAGE, "Grant follows the contract we agreed."),
        manifest.RequestedProperty(
            "depth", manifest.Kind.NATURAL_LANGUAGE, "With DEPTH = 8, the FIFO never overflows."
        ),
        manifest.RequestedProperty("ack", manifest.Kind.SVA, "fifo.a_ack"),
    )

    fifo = (
        "module fifo (input clk, input ack);\n  localparam DEPTH = 4;\n  a_ack: assert property (@(posedge clk) ack);\n"
    )

    text = await _setup_from(
        repo,
        {"fifo.v": f"{fifo}endmodule\n"},
        [
            _proposal("vendor", None, 1),
            _proposal("depth", None, 2),
            _proposal("suggested", "It meets the input contract.", 3),
            _proposal("ack", None, 4, source_file="original/fifo.v"),
        ],
        task=_ci_run(*checked),
        uploaded=_uploaded(*checked),
    )

    assert "# Fifo.vendor; proved when proposed\n" in text
    assert (
        '# Fifo.suggested; proved when proposed; check it before you commit: it says "the input contract", which may '
        "refer to the conversation of the run it was copied from\n" in text
    )
    assert (
        '# Fifo.depth; proved when proposed; check it before you commit: it says "DEPTH = 8", and the code sets DEPTH '
        "only to 4 in fifo.v\n" in text
    )
    # The manifest's statement is its own, not one written from where Aristotle placed the property.
    assert "# Fifo.ack (original/fifo.v); proved when proposed\n" in text


async def _setup_from_listing(
    declarations,
    listed: list[MagicMock],
    first: MagicMock,
    uploaded: dict[str, str] | None = None,
    published: dict[str, str | bytes] | None = None,
) -> None:
    """Run ``ci setup --from`` on ``declarations`` of a project whose tasks list as ``listed``, newest first, whose
    first run is ``first``, whose files are ``uploaded`` and that ``published`` Lean files."""

    async def tasks(limit: int = 50, newest_first: bool = True, **kwargs):
        return listed[:limit] if newest_first else [first], None

    args, action = _parse(["setup", "--from", PROJECT_ID])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(side_effect=tasks)),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations)),
        patch.object(Project, "get_files", _saving(uploaded)),
        patch.object(Project, "save_files", _serving(published or {})),
    ):
        assert await action.run_action(args) == EXIT_SUCCESS


async def test_from_an_aristotle_ci_project_flags_wording_but_not_its_manifests(repo: Path):
    checked = (
        manifest.RequestedProperty("vendor", manifest.Kind.NATURAL_LANGUAGE, "Grant follows the contract we agreed."),
    )
    run = _ci_run(*checked)
    run.agent_task_id = "ci-run"
    follow_up = _task()
    follow_up.agent_task_id = "follow-up"
    follow_up.created_at = datetime(2026, 1, 3)
    declarations = [
        _proposal("vendor", None, 1),
        _proposal("suggested", "It meets the input contract.", 2),
        _proposal("held", "As agreed, a request is held until granted.", 3).model_copy(
            update={"last_updated": datetime(2026, 1, 4)}
        ),
    ]

    await _setup_from_listing(declarations, [follow_up, run], run, _uploaded(*checked))

    text = (repo / "aristotle.toml").read_text()
    assert "# Fifo.vendor; proved when proposed\n" in text
    assert '# Fifo.suggested; proved when proposed; check it before you commit: it says "the input contract"' in text
    assert '# Fifo.held; proved when proposed; check it before you commit: it says "As agreed"' in text


async def test_from_an_aristotle_ci_project_keeps_its_manifests_ids(repo: Path):
    checked = (
        manifest.RequestedProperty("foo_bar", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
        manifest.RequestedProperty("gone", manifest.Kind.NATURAL_LANGUAGE, "Push on full is ignored."),
    )
    declarations = [
        _proposal("foo bar", "Count resets to 0.", 1),
        _proposal("foo_bar", None, 2),
        _proposal("gone!", "Count never wraps.", 3),
    ]

    await _setup_from(repo, {}, declarations, task=_ci_run(*checked), uploaded=_uploaded(*checked))

    assert [(p.id, p.statement) for p in manifest.load(repo / "aristotle.toml").properties] == [
        ("foo_bar_2", "Count resets to 0."),
        ("foo_bar", "Pop on empty is ignored."),
        ("gone_2", "Count never wraps."),
        ("gone", "Push on full is ignored."),
    ]


async def test_from_an_aristotle_ci_project_warns_of_a_manifest_property_a_later_run_changed(repo: Path, caplog):
    checked = (
        manifest.RequestedProperty("kept", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
        manifest.RequestedProperty(
            "safe", manifest.Kind.NATURAL_LANGUAGE, "The FIFO never accepts a write while full, as agreed."
        ),
    )
    run = _ci_run(*checked)
    run.agent_task_id = "ci-run"
    follow_up = _task()
    follow_up.agent_task_id = "follow-up"
    follow_up.created_at = datetime(2026, 1, 3)
    restated = "A write while full is dropped unless bypass is high."
    declarations = [
        _proposal("kept", None, 1),
        _proposal("safe", restated, 2).model_copy(update={"last_updated": datetime(2026, 1, 4)}),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from_listing(declarations, [follow_up, run], run, _uploaded(*checked))

    text = (repo / "aristotle.toml").read_text()
    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == [
        "Pop on empty is ignored.",
        "The FIFO never accepts a write while full, as agreed.",
    ]
    assert "# Fifo.kept; proved when proposed\n" in text
    assert (
        "# Fifo.safe; proved when proposed; a later run changed it after the `aristotle ci` run; Aristotle describes it "
        f"as: {restated}\n" in text
    )
    # Its statement is the manifest's, which no conversation wrote.
    assert "check it before you commit" not in text
    assert (
        "A later run changed safe after the `aristotle ci` run this copies, and may have restated it, but its statement "
        "is the manifest's: compare it with how Aristotle describes it in its comment before you commit."
    ) in caplog.text


async def test_from_an_aristotle_ci_project_keeps_each_manifest_property_the_project_has_none_under(repo: Path, caplog):
    checked = (
        manifest.RequestedProperty("kept", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
        manifest.RequestedProperty("gone", manifest.Kind.SVA, "fifo.a_full"),
        manifest.RequestedProperty(
            "unreached", manifest.Kind.NATURAL_LANGUAGE, "It holds, as agreed.", assumptions="rst is held for 2 cycles."
        ),
    )
    run = _ci_run(*checked)
    run.agent_task_id = "ci-run"
    follow_up = _task()
    follow_up.agent_task_id = "follow-up"
    follow_up.created_at = datetime(2026, 1, 3)
    # The project lists no removed property, so "gone", which a run may have removed, isn't listed at all.
    declarations = [_proposal("kept", None, 1)]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from_listing(declarations, [follow_up, run], run, _uploaded(*checked))

    text = (repo / "aristotle.toml").read_text()
    assert [(p.id, p.kind, p.assumptions) for p in manifest.load(repo / "aristotle.toml").properties] == [
        ("kept", manifest.Kind.NATURAL_LANGUAGE, None),
        ("gone", manifest.Kind.SVA, None),
        ("unreached", manifest.Kind.NATURAL_LANGUAGE, "rst is held for 2 cycles."),
    ]
    assert (
        "# gone; the project has no property under this id, as when the `aristotle ci` run never got to it or a run "
        "removed it\n" in text
    )
    assert "has no property under gone, unreached, which its `aristotle ci` run's manifest lists" in caplog.text
    # Its statement is the manifest's own.
    assert "check it before you commit" not in text


async def test_from_an_aristotle_ci_project_writes_a_suggestion_on_a_manifest_assertion_in_words(repo: Path):
    checked = (manifest.RequestedProperty("ack", manifest.Kind.SVA, "top.assert_ack"),)
    top = (
        "module top (input clk, input req, output ack);\n  assert_ack: assert property (@(posedge clk) req |=> ack);\n"
    )
    on_it = {"source_file": "top.sv", "source_anchor": "assert_ack: assert property (@(posedge clk) req |=> ack);"}
    declarations = [
        _proposal("before", "The assertion assert_ack holds: ack follows req.", 1, **on_it),
        _proposal("ack", None, 2),
        _proposal("after", "The assertion assert_ack holds: ack follows req.", 3, **on_it),
    ]

    await _setup_from(
        repo, {"top.sv": f"{top}endmodule\n"}, declarations, task=_ci_run(*checked), uploaded=_uploaded(*checked)
    )

    assert [(p.id, p.kind) for p in manifest.load(repo / "aristotle.toml").properties] == [
        ("before", manifest.Kind.NATURAL_LANGUAGE),
        ("ack", manifest.Kind.SVA),
        ("after", manifest.Kind.NATURAL_LANGUAGE),
    ]


async def test_from_a_project_whose_prompt_holds_no_run_record_writes_its_descriptions(repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from(
            repo,
            {},
            CI_RUN_DECLARATIONS,
            task=_ci_run(*CI_RUN_PROPERTIES, recorded=False),
            uploaded=_uploaded(*CI_RUN_PROPERTIES),
        )

    assert [(p.kind, p.assumptions) for p in manifest.load(repo / "aristotle.toml").properties] == [
        (manifest.Kind.NATURAL_LANGUAGE, None)
    ] * 5
    assert "files hold no manifest" not in caplog.text


@pytest.mark.parametrize(
    ("first_run", "files", "code", "hint"),
    [
        (
            AristotleAPIError("Service unavailable", status_code=503),
            None,
            EXIT_INFRASTRUCTURE_ERROR,
            "Once Aristotle answers",
        ),
        (None, AristotleAPIError("Not found", status_code=404), EXIT_NOT_FOUND, "Once Aristotle answers"),
        (None, OSError(28, "No space left on device"), EXIT_INFRASTRUCTURE_ERROR, "Once that's fixed"),
    ],
    ids=["first run", "files", "saving the files"],
)
async def test_from_a_project_whose_first_run_or_files_cannot_be_read_writes_nothing(
    repo: Path, caplog, first_run, files, code, hint
):
    run = _ci_run(manifest.RequestedProperty("p", manifest.Kind.NATURAL_LANGUAGE, "It holds."))

    async def tasks(limit: int, newest_first: bool = True, **kwargs):
        if not newest_first and first_run is not None:
            raise first_run
        return [run], None

    args, action = _parse(["setup", "--from", PROJECT_ID])

    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(side_effect=tasks)),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
        patch.object(Project, "get_files", AsyncMock(side_effect=files)),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        assert await action.run_action(args) == code

    assert not (repo / "aristotle.toml").exists()
    assert (
        f"Project {PROJECT_ID}'s first run or files couldn't be read, so the manifest its first run checked, if any, "
        "can't be copied, and nothing was written"
    ) in caplog.text
    assert f"{hint}, run it again with" in caplog.text
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


def test_a_manifest_copy_that_cannot_be_written_is_an_error_not_a_missing_manifest(tmp_path: Path):
    archive = tmp_path / "files.tar.gz"
    archive.write_bytes(_archive_bytes({"aristotle.toml": manifest.render(list(RUN_CHECKED), header=[])}))
    checked = manifest.Manifest(path=Path("aristotle.toml"), properties=list(RUN_CHECKED))
    record = RunRecord(None, "0" * 64, manifest_digest(checked), expectations_digest(checked))

    with pytest.raises(OSError):
        _recorded_manifest(archive, record, tmp_path / "missing" / "aristotle.toml")


async def test_without_a_terminal_setup_refuses_and_points_at_from(repo: Path, monkeypatch, caplog):
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)

    code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert "runs only at a terminal" in caplog.text
    assert "--from <project>" in caplog.text


async def test_a_directory_that_is_not_a_repository_creates_no_project(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    create.assert_not_awaited()


async def test_from_writes_an_existing_projects_properties_without_a_run_or_a_terminal(
    repo: Path, monkeypatch, resolve_project
):
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)
    args, action = _parse(["setup", "--from", "FIFO run"])
    resolve_project.side_effect = lambda reference: (PROJECT_ID, None)

    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())) as from_id,
        patch.object(Project, "create", AsyncMock()) as create,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    resolve_project.assert_awaited_once_with("FIFO run")
    from_id.assert_awaited_once_with(PROJECT_ID)
    create.assert_not_awaited()
    assert [p.id for p in manifest.load(repo / "aristotle.toml").properties] == ["p"]


async def test_from_writes_the_properties_of_the_project_its_lookup_listed_without_fetching_it_again(
    repo: Path, monkeypatch, resolve_project
):
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)
    args, action = _parse(["setup", "--from", "FIFO run"])
    resolve_project.side_effect = lambda reference: (PROJECT_ID, _project())

    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())) as from_id,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    from_id.assert_not_awaited()
    assert [p.id for p in manifest.load(repo / "aristotle.toml").properties] == ["p"]


async def test_from_is_read_from_aristotle_from(repo: Path, monkeypatch, resolve_project, caplog):
    monkeypatch.setenv("ARISTOTLE_FROM", "FIFO run")
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)
    args, action = _parse(["setup"])
    resolve_project.side_effect = lambda reference: (PROJECT_ID, None)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "create", AsyncMock()) as create,
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    resolve_project.assert_awaited_once_with("FIFO run")
    create.assert_not_awaited()
    assert "Writing the manifest from the project ARISTOTLE_FROM names: FIFO run" in caplog.messages


def test_an_empty_aristotle_from_is_unset(repo: Path, monkeypatch, caplog):
    monkeypatch.setenv("ARISTOTLE_FROM", "")
    monkeypatch.setattr("aristotlelib.cli.ci_setup.can_prompt", lambda: False)
    args, action = _parse(["setup"])

    assert action.preflight(args) == EXIT_USAGE_ERROR

    assert args.from_project is None
    assert "runs only at a terminal" in caplog.text


def test_from_wins_over_aristotle_from(repo: Path, monkeypatch, caplog):
    monkeypatch.setenv("ARISTOTLE_FROM", "env project")
    args, action = _parse(["setup", "--from", "flag project"])

    with caplog.at_level(logging.INFO, logger="aristotle"):
        assert action.preflight(args) is None

    assert args.from_project == "flag project"
    assert "ARISTOTLE_FROM" not in caplog.text


@pytest.mark.parametrize(
    ("took", "budget"),
    [
        (timedelta(minutes=10), 3600),
        (timedelta(minutes=214), 321 * 60),
        (timedelta(minutes=214, seconds=1), 322 * 60),
        (timedelta(minutes=20, seconds=0.3), 3600),
        (timedelta(days=8), manifest.MAX_WALL_TIME_SECONDS),
        (timedelta(seconds=-5), 3600),
    ],
    ids=[
        "a short run gets the hour",
        "half as long again",
        "rounded up to a minute",
        "a fraction of a second over",
        "capped at a week",
        "no time",
    ],
)
async def test_the_time_budget_allows_half_as_long_again_as_the_run_took(
    repo: Path, caplog, took: timedelta, budget: int
):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=_task(took=took))

    assert code == EXIT_SUCCESS
    assert manifest.load(repo / "aristotle.toml").max_wall_time_seconds == budget
    minutes = max(round(took.total_seconds() / 60), 1)
    text = (repo / "aristotle.toml").read_text()
    assert (
        f"[check]\n# The run this was written from took {minutes} min. The budget allows half as long again, and at "
        f"least an hour.\nmax_wall_time_seconds = {budget}\n"
    ) in text
    longer = " Give the CI job longer than that." if budget > 3600 else ""
    assert (
        f"Its time budget is {budget // 60} minutes; the run it was written from took {minutes}.{longer}" in caplog.text
    )


async def test_a_question_asked_after_the_run_does_not_stretch_it(repo: Path, caplog):
    task = _task(took=timedelta(minutes=20))
    asked = _event(EventType.QUESTION, task.created_at + timedelta(days=2))
    ended = _event(EventType.SUMMARY, task.created_at + timedelta(minutes=20))
    task.get_events = AsyncMock(return_value=([asked, ended], None))

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=task)

    assert code == EXIT_SUCCESS
    assert manifest.load(repo / "aristotle.toml").max_wall_time_seconds == 3600
    assert "Its time budget is 60 minutes; the run it was written from took 20." in caplog.text


@pytest.mark.parametrize(
    "status", [DeclarationStatus.PROVED, DeclarationStatus.IN_PROGRESS, DeclarationStatus.FAILED], ids=str
)
async def test_from_takes_its_budget_from_the_run_that_set_the_properties_not_a_later_follow_up(
    repo: Path, caplog, status: DeclarationStatus
):
    """A short follow-up after the run would otherwise cut the budget to its length, verdict or not."""
    run = _task(took=timedelta(minutes=214))
    run.agent_task_id = "run-1"
    follow_up = _task(TaskStatus.CANCELED, took=timedelta(minutes=2))
    follow_up.agent_task_id = "follow-up-2"
    follow_up.created_at = datetime(2026, 1, 3)  # After the verdicts' last update, 2026-01-02.
    args, action = _parse(["setup", "--from", PROJECT_ID])
    assert action.preflight(args) is None

    async def tasks(limit: int, newest_first: bool = True, **kwargs):
        return ([follow_up, run] if newest_first else [run, follow_up])[:limit], None

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(side_effect=tasks)),
        patch.object(
            Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1, status=status)])
        ),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        assert await action.run_action(args) == EXIT_SUCCESS

    assert manifest.load(repo / "aristotle.toml").max_wall_time_seconds == 321 * 60
    assert (
        "# The run that set these properties, task run-1, took 214 min. The budget allows half as long again, and at "
        "least an hour." in (repo / "aristotle.toml").read_text()
    )
    assert "Its time budget is 321 minutes; the run that set its properties, task run-1, took 214." in caplog.text
    follow_up.get_events.assert_not_awaited()


async def test_from_a_run_it_cannot_attribute_says_only_how_long_the_newest_took(repo: Path, caplog):
    follow_up = _task(TaskStatus.CANCELED, took=timedelta(minutes=2))
    follow_up.created_at = datetime(2026, 1, 3)  # After the property's last update, and the only task listed.
    follow_up.get_events = AsyncMock(
        return_value=([_event(EventType.SUMMARY, follow_up.created_at + timedelta(minutes=2))], None)
    )
    args, action = _parse(["setup", "--from", PROJECT_ID])
    assert action.preflight(args) is None

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([follow_up], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_proposal("p", "It holds.", 1)])),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        assert await action.run_action(args) == EXIT_SUCCESS

    assert "# The run this was written from took 2 min." in (repo / "aristotle.toml").read_text()
    assert "the run it was written from took 2." in caplog.text


@pytest.mark.parametrize(
    "events",
    [
        AsyncMock(return_value=([], None)),
        AsyncMock(return_value=([_event(EventType.QUESTION, datetime(2026, 1, 3))], None)),
        AsyncMock(side_effect=AristotleAPIError("Bad gateway", 502)),
    ],
    ids=["no events", "only a question", "events unavailable"],
)
async def test_a_run_of_unknown_length_gets_the_default_budget_without_a_note(repo: Path, caplog, events):
    task = _task(took=timedelta(minutes=214))
    task.get_events = events

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)], task=task)

    assert code == EXIT_SUCCESS
    assert manifest.load(repo / "aristotle.toml").max_wall_time_seconds == 3600
    assert "The run this was written from took" not in (repo / "aristotle.toml").read_text()
    assert "Its time budget is" not in caplog.text


@pytest.mark.parametrize(
    "argv",
    [["setup", "--manifest", "x.toml", "--directory", "hw"], ["--manifest", "x.toml", "--directory", "hw", "setup"]],
    ids=["after setup", "before setup"],
)
def test_manifest_and_directory_are_read_on_either_side_of_setup(argv: list[str]):
    args, action = _parse(argv)

    assert isinstance(action, SetupAction)
    assert args.manifest == Path("x.toml")
    assert args.directory == Path("hw")


def test_ci_without_setup_still_runs_ci():
    args, action = _parse(["--dry-run"])

    assert isinstance(action, CIAction)
    assert args.ci_command is None


def test_an_existing_manifest_exits_2_before_the_api_key_is_looked_for(repo: Path, monkeypatch):
    (repo / "aristotle.toml").write_text("# mine\n")
    monkeypatch.setattr(api_request, "API_KEY", None)
    monkeypatch.delenv("ARISTOTLE_API_KEY", raising=False)
    args, action = _parse(["setup"])

    with patch.object(SetupAction, "validate", side_effect=AssertionError("must not look for a key")):
        assert action.run(args) == EXIT_USAGE_ERROR


@pytest.mark.parametrize(
    ("status", "live"), [(TaskStatus.IN_PROGRESS, True), (TaskStatus.UNKNOWN, False)], ids=["still running", "unknown"]
)
async def test_from_refuses_a_project_whose_run_is_not_known_to_have_finished(
    repo: Path, caplog, status: TaskStatus, live: bool
):
    args, action = _parse(["setup", "--from", PROJECT_ID])

    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task(status, live=live)], None))),
        patch.object(Project, "get_declarations", AsyncMock(side_effect=AssertionError("must not read them"))),
    ):
        code = await action.run_action(args)

    assert code == EXIT_USAGE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert f"is not known to have finished ({status.name})" in caplog.text


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], f"aristotle ci setup --from {PROJECT_ID}"),
        (["--directory", "sub dir"], _line("aristotle", "ci", "setup", "--from", PROJECT_ID, "--directory", "sub dir")),
        (
            ["--manifest", "ci/a.toml", "--force"],
            f"aristotle ci setup --from {PROJECT_ID} --manifest ci/a.toml --force",
        ),
    ],
    ids=["default", "directory", "manifest and force"],
)
async def test_the_recovery_command_repeats_where_the_manifest_goes(repo: Path, caplog, argv: list[str], expected: str):
    (repo / "sub dir").mkdir()
    (repo / "sub dir" / "alu.v").write_text("module alu;\nendmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    (repo / "ci").mkdir()
    task = _task(status=TaskStatus.IN_PROGRESS, live=True)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(argv, [], task=task)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages[-1].splitlines()[-1] == f"  {expected}"


def test_dry_run_before_setup_is_refused_before_anything_runs(repo: Path, capsys):
    args, action = _parse(["--dry-run", "setup"])

    with pytest.raises(SystemExit) as exited:
        action.preflight(args)

    assert exited.value.code == EXIT_USAGE_ERROR
    assert capsys.readouterr().err.endswith(
        "error: --dry-run is an option of `aristotle ci`, not of `aristotle ci setup`.\n"
    )


async def test_each_property_notes_whether_it_was_already_proved_or_refuted(repo: Path, caplog):
    declarations = [
        _proposal("holds", "It holds.", 1, status=DeclarationStatus.PROVED, source_file="fifo.v"),
        _proposal(
            "broken", "It is broken.", 2, status=DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE
        ),
        _proposal("open", "Not checked.", 3, status=DeclarationStatus.IN_PROGRESS),
    ]

    code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    text = (repo / "aristotle.toml").read_text()
    assert "# Fifo.holds (fifo.v); proved when proposed\n" in text
    assert "# Fifo.broken; refuted when proposed, so CI fails on it as it stands\n" in text
    assert "# Fifo.open\n" in text
    assert "Aristotle already refuted broken, so `aristotle ci` fails on it as it stands." in caplog.text


async def test_from_a_project_whose_earlier_runs_cannot_be_listed_writes_nothing(repo: Path, caplog):
    # The proof was last updated on 2026-01-02, before the follow-up: the run before it set it, and can't be listed.
    declarations = [_proposal("holds", "It holds.", 1, status=DeclarationStatus.PROVED, source_file="fifo.v")]
    follow_up = _task(TaskStatus.COMPLETE)
    follow_up.created_at = datetime(2026, 1, 3)

    async def tasks(limit: int, **kwargs):
        if limit == 1:
            return [follow_up], None
        raise AristotleAPIError("Service unavailable", status_code=503)

    args, action = _parse(["setup", "--from", PROJECT_ID])

    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(side_effect=tasks)),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations)),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = await action.run_action(args)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert "tasks couldn't be listed, so its properties can't be told apart" in caplog.text
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


FIFO_RTL = """\
module fifo #(parameter DEPTH = 4) (input clk, input rst, input push, input pop, output full);
  reg [2:0] count;
  a_no_overflow: assert property (@(posedge clk) disable iff (rst) !(full && push && !pop));
  a_no_underflow: assert property (@(posedge clk) disable iff (rst) (pop && count == 0) |=> count == 0);
  assert property (@(posedge clk) count <= DEPTH);
endmodule

module fifo_ctrl (input clk);
endmodule
"""

NO_OVERFLOW_ASSERTION = "a_no_overflow: assert property (@(posedge clk) disable iff (rst) !(full && push && !pop));"

NO_UNDERFLOW_ASSERTION = (
    "a_no_underflow: assert property (@(posedge clk) disable iff (rst) (pop && count == 0) |=> count == 0);"
)


@pytest.fixture
def rtl(repo: Path) -> Path:
    (repo / "rtl").mkdir()
    (repo / "rtl" / "fifo.v").write_text(FIFO_RTL)
    return repo


async def test_statements_lose_the_prompts_numbering_and_name_their_module_and_file(rtl: Path):
    in_fifo = {"source_file": "rtl/fifo.v", "source_anchor": "reg [2:0] count;"}
    declarations = [
        _proposal("no_overflow", "(1) No overflow: count never exceeds DEPTH.", 1, **in_fifo),
        _proposal("named", "2. In module `fifo` of `rtl/fifo.v`, full is high when count is DEPTH.", 2, **in_fifo),
        _proposal("only_file", "3) In `rtl/fifo.v`, count resets to 0.", 3, **in_fifo),
        _proposal("only_module", "[4] In fifo, pop on empty is ignored.", 4, **in_fifo),
        _proposal(
            "ctrl",
            "#5 The controller has no input but clk.",
            5,
            source_file="rtl/fifo.v",
            source_anchor="module fifo_ctrl (input clk);",
        ),
        _proposal("two_modules", "The file holds two modules.", 6, source_file="rtl/fifo.v"),
        _proposal("c_model", "The C model never overflows.", 7, source_file="model/fifo.c"),
        _proposal("unplaced", "1.5 V is never driven.", 8),
        _proposal("colon", "9: In module `fifo` of `rtl/fifo.v`, count is never negative.", 9, **in_fifo),
        _proposal("suggested", "Suggested: in module `fifo` of `rtl/fifo.v`, push on full is ignored.", 10, **in_fifo),
        _proposal("claim", "Claim that in module `fifo` of `rtl/fifo.v`, count wraps.", 11, **in_fifo),
        _proposal("numbered_claim", "12. Claim that in fifo, empty is low after a push.", 12, **in_fifo),
        _proposal("signal", "claim that is granted stays high until ack.", 13),
        _proposal("suggested_numbered", "Suggested: (2) In module `fifo`, count is never negative.", 14),
        _proposal("suggestion", "Suggestion: In module `fifo`, pop on empty is ignored.", 15),
        # Every property here is Aristotle's own, so none is a suggestion beside requested ones: each keeps its text.
        _proposal(
            "unrequested", "Suggested (not requested): In module `fifo`, count wraps. This holds from reset.", 16
        ),
    ]

    code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert "suggested it on its own" not in (rtl / "aristotle.toml").read_text()
    assert [p.statement for p in manifest.load(rtl / "aristotle.toml").properties] == [
        "No overflow: count never exceeds DEPTH. (Module `fifo` in `rtl/fifo.v`.)",
        "In module `fifo` of `rtl/fifo.v`, full is high when count is DEPTH.",
        "In `rtl/fifo.v`, count resets to 0. (Module `fifo`.)",
        "In fifo, pop on empty is ignored. (In `rtl/fifo.v`.)",
        "The controller has no input but clk. (Module `fifo_ctrl` in `rtl/fifo.v`.)",
        "The file holds two modules. (In `rtl/fifo.v`.)",
        "The C model never overflows. (In `model/fifo.c`.)",
        "1.5 V is never driven.",
        "In module `fifo` of `rtl/fifo.v`, count is never negative.",
        "in module `fifo` of `rtl/fifo.v`, push on full is ignored.",
        "in module `fifo` of `rtl/fifo.v`, count wraps.",
        "in fifo, empty is low after a push. (In `rtl/fifo.v`.)",
        "claim that is granted stays high until ack.",
        "In module `fifo`, count is never negative.",
        "In module `fifo`, pop on empty is ignored.",
        "In module `fifo`, count wraps. This holds from reset.",
    ]


BCD_COUNTER_RTL = """\
module bcd_counter (input clk, input rst, input en, output reg [3:0] count);
  always @(posedge clk)
    if (rst) count <= 4'd0;
    else if (en) count <= (count == 4'd10) ? 4'd0 : count + 4'd1;
endmodule
"""


def _requested(declaration):
    """``declaration`` as a property the run was asked for, as a `ci` run registers its manifest's."""
    return declaration.model_copy(update={"source": DeclarationSource.USER})


async def test_from_a_ci_run_writes_its_suggestion_without_the_lead_in_or_remarks_and_its_requests_as_they_were(
    repo: Path, caplog
):
    in_counter = {"source_file": "rtl/bcd_counter.v", "source_anchor": "  always @(posedge clk)"}
    at_most_nine = (
        "In module bcd_counter, if cycle t0 is the first cycle in which rst is high, then in every later cycle t > t0 "
        "the 4-bit output count (unsigned) is at most 9. Nothing is assumed about rst or en after t0."
    )
    reset_clears = (
        "In module bcd_counter, for every clock cycle t: if rst is 1 in cycle t, then count is 4'd0 in cycle t+1 "
        "(SVA: rst |=> count == 4'd0). No initial reset or other assumption is required."
    )
    at_most_ten = (
        "in module bcd_counter, if cycle t0 is the first cycle in which rst is high, then in every later cycle t > t0 "
        "the output count is at most 10."
    )
    remark = "This is the bound the RTL actually keeps, since count wraps from 4'd10 (not 4'd9) back to 0."
    refuted = {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.COUNTEREXAMPLE}
    declarations = [
        _requested(_proposal("count_at_most_nine", at_most_nine, 1, **refuted, **in_counter)),
        _requested(_proposal("reset_clears", reset_clears, 2, **in_counter)),
        _proposal("count-at-most-ten", f"Suggestion (not requested): {at_most_ten} {remark}", 3, **in_counter),
    ]
    (repo / "rtl").mkdir()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {"rtl/bcd_counter.v": BCD_COUNTER_RTL}, declarations)

    in_file = "(In `rtl/bcd_counter.v`.)"
    assert (
        "# Fifo.count_at_most_nine (rtl/bcd_counter.v); refuted when proposed, so CI fails on it as it stands\n"
        "[requested_properties.count_at_most_nine]\n"
        'kind = "natural_language"\n'
        f'property = "{at_most_nine} {in_file}"\n'
        "\n"
        "# Fifo.reset_clears (rtl/bcd_counter.v); proved when proposed\n"
        "[requested_properties.reset_clears]\n"
        'kind = "natural_language"\n'
        f'property = "{reset_clears} {in_file}"\n'
        "\n"
        "# Fifo.count-at-most-ten (rtl/bcd_counter.v); proved when proposed; Aristotle suggested it on its own, and "
        f"its description went on: {remark}\n"
        "[requested_properties.count-at-most-ten]\n"
        'kind = "natural_language"\n'
        f'property = "{at_most_ten} {in_file}"\n'
    ) in text
    written = manifest.load(repo / "aristotle.toml").properties
    assert [p.id for p in written] == ["count_at_most_nine", "reset_clears", "count-at-most-ten"]
    for p in written:
        assert f"\n  {p.id}: {p.statement}\n" in caplog.text
    refused = (
        f"Aristotle already refuted count_at_most_nine, so `aristotle ci` fails on it as it stands. {REFUTED_RULE}"
    )
    assert refused in caplog.messages
    assert (
        "Check count-at-most-ten before you commit: Aristotle suggested it on its own, and its statement is only the "
        "start of Aristotle's description. Its comment has the rest, in case the statement needs it."
    ) in caplog.messages


@pytest.mark.parametrize(
    ("description", "rest"),
    [
        ("Suggestion: count never exceeds 10.", ""),
        ("Suggested (unrequested): (2) Count never exceeds 10. It wraps at 10.", "It wraps at 10."),
        ("Suggestion: count resets to 4'd0, and Aristotle's bound is 4'd10. It wraps.", "It wraps."),
        ("Suggestion: count is at most 10, cf. Section 3. It wraps.", "It wraps."),
        ("Suggestion: count is small, eg. Ten or less. It wraps.", "It wraps."),
        ("Suggestion: count is small, ie. Ten or less. It wraps.", "It wraps."),
        ("Suggestion: q is stable w.r.t. clk while en is low. It is gated.", "It is gated."),
        ("Suggestion: sum resp. carry is the low resp. high bit. It adds.", "It adds."),
        ("Suggestion: grant goes to A vs. B by priority. It is fixed.", "It is fixed."),
        ("Suggestion: grant goes to A resp. B by priority. It is fixed.", "It is fixed."),
        ("Suggestion: count is at most 10, Cf. Section 3. It wraps.", "It wraps."),
        ("Suggestion: the low bit is A, Resp. B. It adds.", "It adds."),
        # Not after a word that only ends like an abbreviation, nor before one that only starts like "Else".
        ("Suggestion: count is held in a reg. It wraps.", "It wraps."),
        ("Suggestion: count is at most 10. Elsewhere it holds.", "Elsewhere it holds."),
        # A note in parentheses saying it wasn't asked for is part of the lead-in.
        ("Suggestion(not requested): count never exceeds 10.", ""),
        ("Suggestion (Not requested): count never exceeds 10.", ""),
        ("Suggestion (optional): count never exceeds 10. It wraps.", "It wraps."),
        ("Suggestion: y equals sel ? A : B in every cycle. It is a mux.", "It is a mux."),
        ("Suggestion: count is at most 10 in rtl/bcd_counter.v. This is the bound.", "This is the bound."),
        ("Suggestion: count equals u_fifo.q. This is the bound.", "This is the bound."),
        ("Suggestion: for every i in 0 .. N-1, entry i is valid. It is checked.", "It is checked."),
        ("Suggestion: the pointer stays in 0 ... DEPTH-1. It wraps.", "It wraps."),
        ("Suggestion: count is at most 10.\nThe RTL wraps at 10. Assumes: en is high.", "The RTL wraps at 10."),
        # What follows the break may hold anything.
        ("Suggestion: count is at most 10. `count` wraps at 10.", "`count` wraps at 10."),
        ('Suggestion: count is at most 10. "Wrap" happens at 10.', '"Wrap" happens at 10.'),
        ("Suggestion: count is at most 10. “Wrap” happens at 10.", "“Wrap” happens at 10."),
        ("Suggestion: count is at most 10. ‘Wrap’ happens at 10.", "‘Wrap’ happens at 10."),
        ("Suggestion: count is at most 10. It wraps from 4'd10 (not 4'd9).", "It wraps from 4'd10 (not 4'd9)."),
        # A sentence that starts "Then", "Otherwise" or "Else" goes on with the one before it.
        (
            "Suggestion: Let t0 be the first cycle with rst high. Then count is at most 10 after t0. It wraps at 10.",
            "It wraps at 10.",
        ),
        (
            "Suggestion: If count is 9, next count is 0. Otherwise count goes up by 1. Else it holds. It is a BCD "
            "digit.",
            "It is a BCD digit.",
        ),
        # Any other is cut off, and the warning says to check what the comment keeps.
        (
            "Suggestion: Let t0 be the first cycle with rst high. In every later cycle, count is at most 10.",
            "In every later cycle, count is at most 10.",
        ),
        # A quote, backtick or bracket before the first break keeps the whole text, as the break may fall inside it,
        # and another warning says to check it for remarks.
        ('Suggestion: report prints "Error. Retry later" and returns -1. It is the fallback.', None),
        ("Suggestion: report prints “Error. Retry later” and returns -1. It is the fallback.", None),
        ("Suggestion: report prints 'Error. Retry later' and returns -1. It is the fallback.", None),
        ("Suggestion: report prints 'Error. Retry later ' and returns. It is the fallback.", None),
        ("Suggestion: report sets msg='Error. Retry later' and returns -1. It is the fallback.", None),
        ("Suggestion: report prints f'Error. Retry later' and returns -1. It is the fallback.", None),
        ("Suggestion: report prints f’Error. Retry later’ and returns -1. It is the fallback.", None),
        ("Suggestion: report prints `` `Error. Retry` `` and returns. It is the fallback.", None),
        ('Suggestion: count stays bounded (report prints "]" on failure. The count is unchanged). It wraps.', None),
        ("Suggestion: count is at most 10 (it wraps at 10. Not at 9). It is the bound.", None),
        ("Suggestion: In `bcd_counter`, count is at most 10. This is the bound.", None),
        ("Suggestion: count stays in [0, 10). This is the bound the RTL keeps.", None),
        ("Suggestion: count stays in (0, 10]. This is the bound the RTL keeps.", None),
        ("Suggestion: count resets to 'b0. Aristotle's bound is 10.", None),
        ("Suggestion: the counters' reset holds. It is kept.", None),
        # So is one whose next sentence opens with a lowercase name, a parenthesis or a straight single quote, before
        # which no break is found.
        ("Suggestion: count is at most 10. (It wraps at 10.)", None),
        ("Suggestion: count is at most 10. rst is synchronous.", None),
        ("Suggestion: count is at most 10. 'b0 resets it.", None),
        # And one whose first sentence ends inside a closing quote or bracket.
        ('Suggestion: count never reads "11." This is the bound the RTL actually keeps.', None),
        (
            "Suggestion: count is at most 10 after t0 (the first cycle with rst high.) This is the bound.",
            None,
        ),
        # No sentence may end after an exclamation mark, an abbreviation or a range, or before a "Then".
        ("Suggestion: fact(n) returns n! For n > 12 it overflows.", ""),
        ("Suggestion: count is small, e.g. ten or less.", ""),
        ("Suggestion: for every i in 0 .. n-1, entry i is valid.", ""),
        ("Suggestion: Let t0 be the first cycle with rst high. Then count is at most 10 after t0.", ""),
    ],
)
async def test_a_suggestion_beside_requested_properties_is_stated_by_its_first_sentence(
    repo: Path, caplog, description: str, rest: str | None
):
    declarations = [_requested(_proposal("asked", "It holds.", 1)), _proposal("suggested", description, 2)]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations)

    head = description.partition(": ")[2].removeprefix("(2) ")
    expected = head.partition(rest)[0].strip() if rest else head
    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == ["It holds.", expected]
    if rest:
        went_on = f", and its description went on: {rest}"
    elif rest is None:
        went_on = ", and its statement is all of its description, which may end with remarks on it"
    else:
        went_on = ""
    assert f"# Fifo.suggested; proved when proposed; Aristotle suggested it on its own{went_on}\n" in text
    assert ("only the start of Aristotle's description" in caplog.text) == bool(rest)
    whole = (
        "Check suggested before you commit: Aristotle suggested it on its own, and its statement is all of Aristotle's "
        "description, which may end with remarks, such as why the property holds. Remove any you find."
    )
    assert (whole in caplog.messages) == (rest is None)


def test_a_quote_backtick_or_bracket_of_any_kind_before_the_first_break_keeps_a_suggestion_whole():
    for mark in "\"“”‘’'`()[]{}«»‹›„‚":
        text = f"count is {mark}10. It wraps."
        assert _first_sentence(text) == (text, None), mark
    # So does a quote straight after a string literal's prefix, which an apostrophe within a word otherwise is not.
    for prefix in ["b", "f", "r", "t", "u", "l", "n", "e", "x", "br", "fr", "rb", "rf", "rt", "tr", "u8", "F", "Rb"]:
        text = f"report prints {prefix}'Error. Retry later' and returns -1. It is the fallback."
        assert _first_sentence(text) == (text, None), prefix


def test_a_full_stop_before_a_closing_quote_or_bracket_may_end_a_suggestions_first_sentence():
    for mark in "\"”’'`)]}»›":
        text = f"count is at most 10.{mark} It wraps."
        assert _first_sentence(text) == (text, None), mark


async def test_the_warnings_name_every_suggestion_cut_short_or_kept_whole_but_one_written_as_its_assertion(
    rtl: Path, caplog
):
    on_overflow = {"source_file": "rtl/fifo.v", "source_anchor": NO_OVERFLOW_ASSERTION}
    declarations = [
        _requested(_proposal("asked", "It holds.", 1)),
        _proposal("bounded", "Suggestion: count never exceeds DEPTH. It is a 3-bit register.", 2),
        _proposal("whole", "Suggestion: pop on empty is ignored.", 3),
        _proposal("guarded", "Suggestion: The assertion a_no_overflow holds. It guards push.", 4, **on_overflow),
        _proposal("emptied", "Suggested: count is 0 after reset. Reset is synchronous.", 5),
        _proposal("quoted", 'Suggestion: report prints "Error. Retry later". It is the fallback.', 6),
        _proposal("spanned", "Suggestion: `count` is at most 10. It wraps.", 7),
    ]
    # The repository has the file the assertion is in, so no comment says it lacks it.
    subprocess.run(["git", "-C", str(rtl), "add", "-A"], check=True, capture_output=True)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(rtl, {}, declarations)

    assert (
        "Check bounded, emptied before you commit: Aristotle suggested them on its own, and each statement is only the "
        "start of Aristotle's description. Each comment has the rest, in case the statement needs it."
    ) in caplog.messages
    assert (
        "Check quoted, spanned before you commit: Aristotle suggested them on its own, and each statement is all of "
        "Aristotle's description, which may end with remarks, such as why the property holds. Remove any you find."
    ) in caplog.messages
    assert (
        "# Fifo.guarded (rtl/fifo.v); proved when proposed; Aristotle suggested it on its own; Aristotle describes it "
        "as: The assertion a_no_overflow holds. It guards push.\n"
        "[requested_properties.guarded]\n"
        'kind = "sva"\n'
        'identifier = "fifo.a_no_overflow"\n'
    ) in text


async def test_from_writes_the_manifest_an_aristotle_ci_run_checked_as_committed_beside_its_suggestions(
    repo: Path, caplog
):
    committed = (
        manifest.RequestedProperty("asked", manifest.Kind.NATURAL_LANGUAGE, "Suggestion: count is small. It wraps."),
        manifest.RequestedProperty("other", manifest.Kind.NATURAL_LANGUAGE, "Pop on empty is ignored."),
    )
    declarations = [
        _requested(_proposal("asked", "Suggestion: count is small. It wraps.", 1)),
        _proposal("bounded", "Suggestion (not requested): count is at most 10. This is the bound.", 2),
        # A manifest entry registered as Aristotle's own after a suggestion, with a lead-in and a remark of its own.
        _proposal("other", "Suggestion (not requested): Pop on empty is ignored. It is checked.", 3),
        _proposal("quoted", 'Suggestion: report prints "Error. Retry later". It is the fallback.', 4),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations, task=_ci_run(*committed), uploaded=_uploaded(*committed))

    written = {p.id: p.statement for p in manifest.load(repo / "aristotle.toml").properties}
    assert written == {
        "asked": "Suggestion: count is small. It wraps.",
        "bounded": "count is at most 10.",
        "other": "Pop on empty is ignored.",
        "quoted": 'report prints "Error. Retry later". It is the fallback.',
    }
    assert "# Fifo.asked; proved when proposed\n[requested_properties.asked]\n" in text
    assert "# Fifo.other; proved when proposed\n[requested_properties.other]\n" in text
    assert "; Aristotle suggested it on its own, and its description went on: This is the bound.\n" in text
    assert [m.split(" before you commit")[0] for m in caplog.messages if "suggested" in m] == [
        "Check bounded",
        "Check quoted",
    ]


@pytest.mark.parametrize(
    ("argv", "description"),
    [
        # A fresh run cuts nothing, whatever its task's description.
        ([], None),
        # As the server keeps a setup run's prompt for its task: cut short, from the first `ci setup` on.
        (["--from", PROJECT_ID], "Read this repository and propose the properties..."),
    ],
    ids=["run", "from"],
)
async def test_a_setup_run_keeps_every_sentence_of_a_suggestion_beside_one_registered_as_the_users(
    repo: Path, caplog, argv: list[str], description: str | None
):
    declarations = [
        _requested(_proposal("asked", "It holds.", 1)),
        _proposal("bounded", "Suggested: count never exceeds 4. This holds from any value of count.", 2),
    ]
    setup = _task(description=description)

    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code, _ = await _setup(argv, declarations, task=setup)

    assert code == EXIT_SUCCESS
    statements = [p.statement for p in manifest.load(repo / "aristotle.toml").properties]
    assert statements == ["It holds.", "count never exceeds 4. This holds from any value of count."]
    assert "suggested it on its own" not in (repo / "aristotle.toml").read_text()
    assert "before you commit" not in caplog.text


async def test_from_keeps_a_setup_runs_proposal_a_later_run_updated_whole_and_cuts_that_runs_own_suggestion(
    repo: Path, caplog
):
    setup = _task(description="Read this repository and propose the properties...")
    follow_up = _task(description="Also check that pop on empty is ignored.")
    follow_up.created_at = datetime(2026, 1, 1, 0, 20)
    # Each was last updated by the follow-up, which registered the second as the user's and suggested the third.
    declarations = [
        _proposal("bounded", "Suggested: count never exceeds 4. This holds from any value of count.", 5),
        _requested(_proposal("asked", "Pop on empty is ignored.", 30)),
        _proposal("ten", "Suggestion (not requested): count is at most 10. This is the bound the RTL keeps.", 31),
    ]
    args, action = _parse(["setup", "--from", PROJECT_ID])

    assert action.preflight(args) is None
    with (
        patch.object(Project, "_resolve", AsyncMock(return_value=(PROJECT_ID, None))),
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([follow_up, setup], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations)),
        caplog.at_level(logging.INFO, logger="aristotle"),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    statements = [p.statement for p in manifest.load(repo / "aristotle.toml").properties]
    assert statements == [
        "count never exceeds 4. This holds from any value of count.",
        "Pop on empty is ignored.",
        "count is at most 10.",
    ]
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert "# Fifo.bounded; proved when proposed\n" in text
    assert (
        "# Fifo.ten; proved when proposed; Aristotle suggested it on its own, and its description went on: This is the "
        "bound the RTL keeps.\n"
    ) in text
    assert "Check ten before you commit" in caplog.text


async def test_a_suggestion_expected_to_fail_is_noted_so_before_what_its_description_went_on_to_say(repo: Path, caplog):
    description = "Suggestion: count is at most 9. It wraps at 10. Expected to fail: the RTL wraps at 10."
    declarations = [
        _requested(_proposal("asked", "It holds.", 1)),
        _proposal("nine", description, 2, status=DeclarationStatus.IN_PROGRESS),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations)

    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == [
        "It holds.",
        "count is at most 9.",
    ]
    assert (
        "# Fifo.nine; Aristotle expects it to be refuted: the RTL wraps at 10; Aristotle suggested it on its own, and "
        "its description went on: It wraps at 10.\n"
    ) in text
    assert "Aristotle expects nine to be refuted" in caplog.text


async def test_from_a_run_that_registered_no_property_as_the_users_cuts_no_suggestion(repo: Path, caplog):
    declarations = [
        _proposal("first", "It holds.", 1),
        _proposal("unrequested", "Suggested (not requested): In module fifo, count wraps. This holds from reset.", 2),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(repo, {}, declarations)

    statements = [p.statement for p in manifest.load(repo / "aristotle.toml").properties]
    assert statements == ["It holds.", "In module fifo, count wraps. This holds from reset."]
    assert "suggested it on its own" not in text
    assert "before you commit" not in caplog.text


@pytest.mark.parametrize(
    ("description", "source"),
    [
        # A property Aristotle added without a lead-in may take several sentences to state.
        ("Helper `take` is memory safe. In the refusal phase it returns MORE.", DeclarationSource.AGENT),
        ("Claim that count wraps at 15. This holds from any value of bin.", DeclarationSource.AGENT),
        ("Suggestion: count wraps at 15. This holds from any value of bin.", DeclarationSource.USER),
        # Another note in parentheses may say what the property is about, so it makes no lead-in.
        ("Suggested (for module fifo): count is at most DEPTH. It is a register.", DeclarationSource.AGENT),
    ],
)
async def test_a_property_without_a_suggestion_lead_in_or_one_requested_keeps_every_sentence(
    repo: Path, description: str, source: DeclarationSource
):
    declarations = [
        _requested(_proposal("asked", "It holds.", 1)),
        _proposal("other", description, 2).model_copy(update={"source": source}),
    ]

    text = await _setup_from(repo, {}, declarations)

    statement = manifest.load(repo / "aristotle.toml").properties[1].statement
    assert statement == re.sub(r"^(?:Claim that|Suggestion:) ", "", description)
    assert "suggested it on its own" not in text


async def test_a_property_that_names_the_labelled_assertion_it_is_on_is_written_as_that_assertion(rtl: Path, caplog):
    on_overflow = {"source_file": "rtl/fifo.v", "source_anchor": NO_OVERFLOW_ASSERTION}
    on_underflow = {"source_file": "rtl/fifo.v", "source_anchor": NO_UNDERFLOW_ASSERTION}
    declarations = [
        _proposal(
            "no_underflow",
            "(2) The SystemVerilog assertion `a_no_underflow` in module `fifo` holds: a pop when empty leaves it empty.",
            2,
            **on_underflow,
        ),
        _proposal("a_no_overflow", "A push when full is held off.", 3, **on_overflow),
        _proposal("again", "The assertion a_no_overflow holds.", 5, **on_overflow),
        _proposal(
            "bounded",
            "count never exceeds DEPTH.",
            6,
            source_file="rtl/fifo.v",
            source_anchor="assert property (@(posedge clk) count <= DEPTH);",
        ),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    in_fifo = "(Module `fifo` in `rtl/fifo.v`.)"
    assert [(p.id, p.kind, p.statement) for p in manifest.load(rtl / "aristotle.toml").properties] == [
        ("no_underflow", manifest.Kind.SVA, "fifo.a_no_underflow"),
        ("a_no_overflow", manifest.Kind.SVA, "fifo.a_no_overflow"),
        ("again", manifest.Kind.NATURAL_LANGUAGE, f"The assertion a_no_overflow holds. {in_fifo}"),
        ("bounded", manifest.Kind.NATURAL_LANGUAGE, f"count never exceeds DEPTH. {in_fifo}"),
    ]
    assert (
        "# Fifo.no_underflow (rtl/fifo.v); proved when proposed; Aristotle describes it as: The SystemVerilog "
        "assertion `a_no_underflow` in module `fifo` holds: a pop when empty leaves it empty.\n"
        "[requested_properties.no_underflow]\n"
    ) in (rtl / "aristotle.toml").read_text()
    assert "  no_underflow (sva): fifo.a_no_underflow\n" in caplog.text


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("The assertion a_no_overflow holds.", "fifo.a_no_overflow"),
        ("The SystemVerilog assertion `fifo.a_no_overflow` holds: a full FIFO takes no push.", "fifo.a_no_overflow"),
        (
            "The SystemVerilog assertion `a_no_overflow` in module `fifo` holds: a full FIFO takes no push.",
            "fifo.a_no_overflow",
        ),
        ("The assertion `a_no_overflow` in module `fifo` of `rtl/fifo.v` holds.", "fifo.a_no_overflow"),
        ("top.u_fifo.a_no_overflow holds.", "fifo.a_no_overflow"),
        ("a_no_overflow holds only while rst is low.", None),
        ("a_no_overflow is not vacuous: full and push are both high in some cycle.", None),
        ("The assertion a_no_overflow holds even without its disable iff.", None),
        ("Only while rst is low, a_no_overflow holds.", None),
        ("Even without its disable iff, the assertion a_no_overflow holds.", None),
        ("Assuming a_no_overflow holds: count never exceeds DEPTH.", None),
        ("a_no_overflow holds; consequently count never exceeds DEPTH.", None),
        ("A full FIFO takes no push.", None),
    ],
)
def test_a_property_on_an_assertion_is_that_assertion_only_when_it_says_it_holds(
    description: str, expected: str | None
):
    declaration = make_declaration(
        name="Fifo.p", description=description, source_file="rtl/fifo.v", source_anchor=NO_OVERFLOW_ASSERTION
    )

    assert _assertion(declaration, "fifo", description) == expected


async def test_the_module_is_the_one_open_at_the_property_line(repo: Path):
    (repo / "top.sv").write_text(
        "module stub; endmodule\n`define V 4\n(* keep *) module top (input clk);\n"
        "  wire w; /* nor endmodule here */\n  reg r;\nendmodule\n`define W 8\n"
    )
    declarations = [
        _proposal("no_ports", "It has no ports.", 1, source_file="top.sv", source_anchor="module stub; endmodule"),
        _proposal("v", "V is 4.", 2, source_file="top.sv", source_anchor="`define V 4"),
        _proposal("r_held", "r is held.", 3, source_file="top.sv", source_anchor="reg r;"),
        _proposal("width", "W is 8.", 4, source_file="top.sv", source_anchor="`define W 8"),
    ]

    code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == [
        "It has no ports. (Module `stub` in `top.sv`.)",
        "V is 4. (In `top.sv`.)",
        "r is held. (Module `top` in `top.sv`.)",
        "W is 8. (In `top.sv`.)",
    ]


async def test_module_headers_and_terminators_in_block_comments_are_not_code(repo: Path):
    (repo / "actual.sv").write_text(
        "module actual (input clk);\n/* For instance:\nmodule obsolete;\n*/\n"
        "  a_ok: assert property (@(posedge clk) 1);\n/*\nendmodule\n*/\n"
        "  /* b_old: assert property (@(posedge clk) 0);\n  b_old: assert property (@(posedge clk) 0); */\n"
        "  reg r;\nendmodule\n"
    )
    declarations = [
        _proposal(
            "ok",
            "The assertion a_ok holds.",
            1,
            source_file="actual.sv",
            source_anchor="a_ok: assert property (@(posedge clk) 1);",
        ),
        _proposal("r_held", "r is held.", 2, source_file="actual.sv", source_anchor="reg r;"),
        _proposal(
            "old",
            "The assertion b_old holds.",
            3,
            source_file="actual.sv",
            source_anchor="b_old: assert property (@(posedge clk) 0); */",
        ),
    ]

    code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [(p.kind, p.statement) for p in manifest.load(repo / "aristotle.toml").properties] == [
        (manifest.Kind.SVA, "actual.a_ok"),
        (manifest.Kind.NATURAL_LANGUAGE, "r is held. (Module `actual` in `actual.sv`.)"),
        (manifest.Kind.NATURAL_LANGUAGE, "The assertion b_old holds. (Module `actual` in `actual.sv`.)"),
    ]


async def test_a_directory_named_like_the_module_does_not_name_it(repo: Path):
    (repo / "rtl" / "fifo").mkdir(parents=True)
    (repo / "rtl" / "fifo" / "fifo.v").write_text("module fifo;\nendmodule\n")

    code, _ = await _setup(
        [], [_proposal("p", "In `rtl/fifo/fifo.v`, count never exceeds DEPTH.", 1, source_file="rtl/fifo/fifo.v")]
    )

    assert code == EXIT_SUCCESS
    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == [
        "In `rtl/fifo/fifo.v`, count never exceeds DEPTH. (Module `fifo`.)"
    ]


async def test_a_property_aristotle_expects_to_fail_is_marked_and_warned_about(repo: Path, caplog):
    declarations = [
        _proposal(
            "full_flag",
            "In module `fifo` of `fifo.v`, full rises with the push that fills the FIFO. Expected to fail: full is "
            "registered, so it rises a cycle late.",
            1,
            status=DeclarationStatus.IN_PROGRESS,
            source_file="fifo.v",
        ),
        _proposal(
            "failover",
            "In module `fifo` of `fifo.v`, a stalled read is expected to fail over to the spare port.",
            2,
            status=DeclarationStatus.IN_PROGRESS,
            source_file="fifo.v",
        ),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [p.statement for p in manifest.load(repo / "aristotle.toml").properties] == [
        "In module `fifo` of `fifo.v`, full rises with the push that fills the FIFO.",
        "In module `fifo` of `fifo.v`, a stalled read is expected to fail over to the spare port.",
    ]
    text = (repo / "aristotle.toml").read_text()
    assert (
        "# Fifo.full_flag (fifo.v); Aristotle expects it to be refuted: full is registered, so it rises a cycle late.\n"
    ) in text
    assert "# Fifo.failover (fifo.v)\n" in text
    assert (
        "Aristotle expects full_flag to be refuted, though its run didn't settle it: `aristotle ci` fails on it if "
        "Aristotle refutes it, and if it gets no verdict only with --fail-on no-verdict. A refuted property means the "
        "code or the property is wrong" in caplog.text
    )
    assert [p.expect_refuted for p in manifest.load(repo / "aristotle.toml").properties] == [False, False]


async def test_a_deliberate_counterexample_is_marked_unless_a_checked_proof_settles_it(repo: Path, caplog):
    shows = "A full FIFO takes no write. Deliberate counterexample: it overwrites."
    declarations = [
        _proposal("demo", shows, 1, status=DeclarationStatus.REFUTED, evidence=DeclarationEvidence.NEGATION_PROVED),
        _proposal("fixed", shows, 2, status=DeclarationStatus.PROVED),
        _proposal("pending", shows, 3, status=DeclarationStatus.IN_PROGRESS),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [p.expect_refuted for p in manifest.load(repo / "aristotle.toml").properties] == [True, False, True]
    text = (repo / "aristotle.toml").read_text()
    assert "# Fifo.demo; refuted when proposed, a deliberate counterexample: it overwrites.\n" in text
    assert "# Fifo.fixed; proved when proposed\n" in text
    assert "# Fifo.pending; a deliberate counterexample, Aristotle says: it overwrites.\n" in text
    assert 'unless it is marked expect = "refuted", and on a proved one that is.' in text.splitlines()[2]
    assert "already refuted" not in caplog.text and "expects" not in caplog.text
    assert (
        'Aristotle says demo, pending show counterexamples on purpose, so they are written with expect = "refuted"'
        in caplog.text
    )
    assert "Make sure each one is deliberate: if not, remove that line." in caplog.text


@pytest.mark.parametrize(
    "description",
    [
        "Full is set. Expected to fail: it is late. Deliberate counterexample: a demo.",
        "Full is set. Deliberate counterexample: a demo. Expected to fail: it is late.",
    ],
)
def test_an_expectation_and_a_deliberate_counterexample_split_in_either_order(description: str):
    assert _endings(description) == ("Full is set.", None, "it is late.", "a demo.")


async def test_a_deliberate_counterexample_keeps_what_it_assumes(repo: Path):
    description = "Full is set. Assumes: pop is low. Deliberate counterexample: the demo registers full."

    code, _ = await _setup([], [_proposal("full", description, 1, status=DeclarationStatus.IN_PROGRESS)])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.statement, written.assumptions, written.expect_refuted) == ("Full is set.", "pop is low.", True)


async def test_a_counterexample_aristotle_also_expects_to_fail_is_not_marked(repo: Path, caplog):
    description = "Full is set. Expected to fail: it is late. Deliberate counterexample: a demo."

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], [_proposal("full", description, 1, status=DeclarationStatus.IN_PROGRESS)])

    assert code == EXIT_SUCCESS
    assert [p.expect_refuted for p in manifest.load(repo / "aristotle.toml").properties] == [False]
    assert (
        "# Fifo.full; Aristotle expects it to be refuted: it is late; Aristotle also calls it a deliberate counterexample: "
        "a demo.\n" in (repo / "aristotle.toml").read_text()
    )
    assert "Aristotle expects full to be refuted, though its run didn't settle it:" in caplog.text
    assert "on purpose" not in caplog.text


async def test_what_a_property_assumes_goes_under_assumptions_for_either_kind(rtl: Path, caplog):
    on_overflow = {"source_file": "rtl/fifo.v", "source_anchor": NO_OVERFLOW_ASSERTION}
    in_fifo = {"source_file": "rtl/fifo.v", "source_anchor": "reg [2:0] count;"}
    declarations = [
        _proposal(
            "a_no_overflow",
            "The assertion a_no_overflow holds. Assumes: push is held low while rst is high.",
            1,
            **on_overflow,
        ),
        _proposal(
            "bounded",
            "In module `fifo` of `rtl/fifo.v`, count never exceeds DEPTH. assumes: DEPTH is 4. Expected to fail: count "
            "is three bits wide.",
            2,
            status=DeclarationStatus.IN_PROGRESS,
            **in_fifo,
        ),
        _proposal("plain", "In module `fifo` of `rtl/fifo.v`, count resets to 0.", 3, **in_fifo),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [(p.kind, p.statement, p.assumptions) for p in manifest.load(rtl / "aristotle.toml").properties] == [
        (manifest.Kind.SVA, "fifo.a_no_overflow", "push is held low while rst is high."),
        (manifest.Kind.NATURAL_LANGUAGE, "In module `fifo` of `rtl/fifo.v`, count never exceeds DEPTH.", "DEPTH is 4."),
        (manifest.Kind.NATURAL_LANGUAGE, "In module `fifo` of `rtl/fifo.v`, count resets to 0.", None),
    ]
    assert "  a_no_overflow (sva): fifo.a_no_overflow Assumes: push is held low while rst is high.\n" in caplog.text
    assert "Aristotle expects bounded to be refuted, though its run didn't settle it:" in caplog.text


async def test_assumes_and_expected_to_fail_split_in_either_order(rtl: Path, caplog):
    in_fifo = {
        "source_file": "rtl/fifo.v",
        "source_anchor": "reg [2:0] count;",
        "status": DeclarationStatus.IN_PROGRESS,
    }
    declarations = [
        _proposal(
            "bounded",
            "Count never exceeds DEPTH. Expected to fail: count is 3 bits. Assumes: DEPTH is 8.",
            1,
            **in_fifo,
        ),
        _proposal(
            "full",
            "Full is set with the push that fills the FIFO. Assumes: no pop. Expected to fail: late.",
            2,
            **in_fifo,
        ),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup([], declarations)

    assert code == EXIT_SUCCESS
    assert [(p.id, p.assumptions) for p in manifest.load(rtl / "aristotle.toml").properties] == [
        ("bounded", "DEPTH is 8."),
        ("full", "no pop."),
    ]
    text = (rtl / "aristotle.toml").read_text()
    assert "Aristotle expects it to be refuted: count is 3 bits.\n" in text
    assert "Aristotle expects it to be refuted: late.\n" in text
    assert (
        "Aristotle expects bounded, full to be refuted, though its run didn't settle them: `aristotle ci` fails on one "
        "if Aristotle refutes it, and if it gets no verdict only with --fail-on no-verdict."
    ) in caplog.text


class _FullDisk:
    """A file whose writes fail as on a full disk."""

    def __init__(self, f):
        self.f = f

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.f.close()

    def write(self, _text):
        raise OSError(28, "No space left on device")


async def test_a_failed_write_leaves_no_partial_manifest_behind(repo: Path, caplog):
    real_open = open

    def full_disk(path, mode, **kwargs):
        return _FullDisk(real_open(path, mode, **kwargs))

    with patch("aristotlelib.cli.ci_setup.open", side_effect=full_disk, create=True):
        code, _ = await _setup([], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert "No space left on device" in caplog.text


async def test_a_failed_forced_write_keeps_the_old_manifest(repo: Path):
    (repo / "aristotle.toml").write_text("# mine\n")

    with patch("aristotlelib.cli.ci_setup.os.replace", side_effect=OSError(13, "Permission denied")):
        code, _ = await _setup(["--force"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert (repo / "aristotle.toml").read_text() == "# mine\n"
    assert sorted(p.name for p in repo.iterdir() if p.name.endswith(".tmp")) == []


async def test_an_api_error_after_the_run_says_how_to_write_the_manifest_later(repo: Path, caplog):
    args, action = _parse(["setup"])
    assert action.preflight(args) is None

    with (
        patch.object(Project, "create", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(side_effect=AristotleAPIError("Bad Gateway", 502))),
    ):
        code = await action.run_action(args)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert f"aristotle ci setup --from {PROJECT_ID}" in caplog.text


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--manifest", "a" * 300 + "/aristotle.toml"], "is not a directory"),
        (["--manifest", "a" * 300 + ".toml"], "its name is longer than the file system takes"),
        (["--directory", "a" * 300], f"--directory: {'a' * 300} is not a directory."),
    ],
    ids=["manifest folder", "manifest name", "directory"],
)
async def test_a_path_too_long_for_the_file_system_is_refused(repo: Path, caplog, argv: list[str], expected: str):
    code, create = await _setup(argv, [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert expected in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="the limit a POSIX file system reports")
@pytest.mark.parametrize(("limit", "fits"), [(255, False), (400, True), (0, True)], ids=["255", "400", "unknown"])
def test_a_manifest_name_fits_within_the_limit_the_file_system_reports(limit: int, fits: bool, monkeypatch, tmp_path):
    monkeypatch.setattr("aristotlelib.cli.ci_setup.os.pathconf", lambda path, name: limit)

    assert _name_fits(tmp_path, "a" * 300 + ".toml") is fits


@pytest.mark.parametrize(
    ("name", "fits"),
    [("a" * 255, True), ("a" * 256, False), ("\U0001f600" * 128, False), ("a\udc80.toml", True)],
    ids=["255 units", "256 units", "128 emoji in 256 units", "lone surrogate"],
)
def test_a_manifest_name_fits_within_255_utf16_code_units_on_windows(name: str, fits: bool, tmp_path, monkeypatch):
    with monkeypatch.context() as windows:
        windows.setattr("aristotlelib.cli.ci_setup.os.name", "nt")
        result = _name_fits(tmp_path, name)

    assert result is fits


@pytest.mark.skipif(os.name == "nt", reason="Windows' 260-character path limit")
async def test_a_forced_write_takes_a_manifest_name_as_long_as_the_file_system_takes(repo: Path):
    name = "a" * 250 + ".toml"
    (repo / name).write_text("# mine\n")

    code, _ = await _setup(["--manifest", name, "--force"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert [p.id for p in manifest.load(repo / name).properties] == ["p"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--manifest", "locked/aristotle.toml"], "Cannot write locked/aristotle.toml: locked is not writable."),
        (["--manifest", "sealed/aristotle.toml"], "Cannot write sealed/aristotle.toml: sealed is not writable."),
        (["--directory", "sealed"], "--directory: sealed can't be read."),
    ],
    ids=["manifest in a read-only folder", "manifest in a folder that can't be entered", "directory"],
)
async def test_a_path_that_cannot_be_written_or_entered_is_refused_before_the_run(
    repo: Path, caplog, argv: list[str], expected: str
):
    (repo / "locked").mkdir()
    (repo / "locked").chmod(0o555)
    (repo / "sealed").mkdir()
    (repo / "sealed").chmod(0o000)

    try:
        code, create = await _setup(argv, [])
    finally:
        (repo / "locked").chmod(0o755)
        (repo / "sealed").chmod(0o755)

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert expected in caplog.text


@pytest.mark.parametrize("linked", [False, True], ids=["a folder", "a link to a folder"])
async def test_a_manifest_path_that_is_a_directory_is_refused_even_with_force(repo: Path, caplog, linked: bool):
    """--manifest names it, so even a link to one is a folder named in place of a file, not one to replace."""
    if linked:
        (repo / "shared" / "cfg").mkdir(parents=True)
        _link(repo / "ci", Path("shared", "cfg"), folder=True)
    else:
        (repo / "ci").mkdir()

    code, create = await _setup(["--manifest", "ci", "--force"], [])

    assert code == EXIT_USAGE_ERROR
    assert create is None
    assert "ci is a directory" in caplog.text
    assert (repo / "ci").is_symlink() is linked


async def test_the_next_steps_are_shell_quoted(repo: Path, caplog):
    (repo / "sub dir").mkdir()
    (repo / "sub dir" / "alu.v").write_text("module alu;\nendmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(["--directory", "sub dir"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert f"  {_line('aristotle', 'ci', '--dry-run', '--directory', 'sub dir')}\n" in caplog.text
    assert f"  {_line('git', '-C', 'sub dir', 'add', '--', 'aristotle.toml')}\n" in caplog.text
    assert f"  {_line('git', '-C', 'sub dir', 'commit', '-m', 'Add aristotle.toml')}" in caplog.text


async def test_the_check_step_repeats_both_the_directory_and_the_manifest(repo: Path, caplog):
    (repo / "hw").mkdir()
    (repo / "hw" / "alu.v").write_text("module alu;\nendmodule\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(["--directory", "hw", "--manifest", "hw/ci.toml"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert "  aristotle ci --dry-run --directory hw --manifest hw/ci.toml\n" in caplog.text


async def test_a_manifest_outside_the_working_directory_is_committed_from_its_own_directory(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(["--directory", str(repo)], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    directory = _path_arg(repo.resolve())
    assert f"  {_line('git', '-C', directory, 'add', '--', 'aristotle.toml')}\n" in caplog.text
    assert f"  {_line('git', '-C', directory, 'commit', '-m', 'Add aristotle.toml')}" in caplog.text


@pytest.mark.parametrize(
    ("argv", "named"),
    [
        (["--timeout", "5", "setup"], "--timeout is an option"),
        (["--no-junit", "--fail-on", "never", "setup"], "--no-junit, --fail-on are options"),
        (["--timeout", "5", "--dry-run", "--timeout", "6", "setup"], "--timeout, --dry-run are options"),
        (["--project", "1a2b3c4d", "setup"], "--project is an option"),
    ],
)
def test_ci_options_before_setup_are_refused_rather_than_ignored(repo: Path, capsys, argv: list[str], named: str):
    args, action = _parse(argv)

    with pytest.raises(SystemExit) as exited:
        action.preflight(args)

    assert exited.value.code == EXIT_USAGE_ERROR
    assert f"error: {named} of `aristotle ci`, not of `aristotle ci setup`." in capsys.readouterr().err


def test_ci_defaults_from_the_environment_do_not_count_as_options_given(repo: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ARISTOTLE_TIMEOUT", "45")
    monkeypatch.setenv("ARISTOTLE_FAIL_ON", "never")
    args, action = _parse(["setup"])

    assert action.preflight(args) is None


def test_printed_paths_use_forward_slashes_on_windows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("aristotlelib.cli.ci_setup.os.name", "nt")

    assert _path_arg("hw\\sub dir") == "hw/sub dir"


@pytest.mark.parametrize(
    "get_tasks",
    [AsyncMock(return_value=([], None)), AsyncMock(side_effect=AristotleAPIError("Internal Server Error", 500))],
    ids=["no task", "listing fails"],
)
async def test_a_run_that_cannot_be_followed_says_how_to_write_the_manifest_later(repo: Path, caplog, get_tasks):
    args, action = _parse(["setup"])
    assert action.preflight(args) is None

    with (
        patch.object(Project, "create", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", get_tasks),
    ):
        code = await action.run_action(args)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert caplog.messages[-1].endswith(f"aristotle ci setup --from {PROJECT_ID}")


async def test_an_option_like_manifest_name_is_never_printed_as_an_option(repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code, _ = await _setup(["--manifest=-A"], [_proposal("p", "It holds.", 1)])

    assert code == EXIT_SUCCESS
    assert (repo / "-A").is_file()
    assert "  aristotle ci --dry-run --manifest ./-A\n" in caplog.text
    assert "  git add -- ./-A\n" in caplog.text


def test_a_path_argument_never_starts_with_a_dash():
    assert _path_arg("-hw") == "./-hw"
    assert _path_arg("hw/-x") == "hw/-x"


def test_a_ci_option_given_with_its_default_value_is_still_refused(repo: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    monkeypatch.setenv("ARISTOTLE_TIMEOUT", "45")
    args, action = _parse(["--timeout", "45", "--fail-on", "failure", "setup"])

    with pytest.raises(SystemExit) as exited:
        action.preflight(args)

    assert exited.value.code == EXIT_USAGE_ERROR
    assert "error: --timeout, --fail-on are options" in capsys.readouterr().err


async def test_an_upload_over_the_size_limit_is_refused_naming_the_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog
):
    monkeypatch.setattr("aristotlelib.ci.runner.local_file_utils.MAX_FILE_SIZE_BYTES", 100)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code, create = await _setup([], [])

    assert code == EXIT_USAGE_ERROR
    assert create is not None
    create.assert_not_awaited()
    [message] = caplog.messages
    assert message.startswith(f"The upload of {repo.resolve()} is too large: ")


LEAN_STATEMENT = (
    "/-- The FIFO never accepts a write while full. -/\n@[expose] public def no_overflow : Prop :=\n  NoOverflow"
)
PUBLISHED = {
    "Spec/Property.lean": (
        "module\n\npublic import AristotleHWOut.Public.Fifo\npublic import Spec.Setup\n\n" + LEAN_STATEMENT + "\n"
    ),
    "Spec/Setup.lean": "module\n\n@[expose] public def NoOverflow : Prop := True\n",
    "AristotleHWOut/Public/Fifo.lean": "-- Generated each run from the code.\n",
}
"""The files a run published: its property's statement, the helper it imports, and a generated interface."""


def _stating(
    declaration_id: str = "no_overflow",
    lean_code: str | None = LEAN_STATEMENT,
    minute: int = 1,
    description: str = "The FIFO never accepts a write while full.",
    **kwargs,
):
    """A property whose Lean statement is ``lean_code`` in Spec/Property.lean."""
    return _proposal(declaration_id, description, minute, lean_code=lean_code, **kwargs)


def _helper():
    """The public definition the statement uses, registered in Spec/Setup.lean."""
    return _proposal(
        "no_overflow_def",
        "What overflowing means.",
        0,
        declaration_type=DeclarationType.DEFINITION,
        filename="Spec/Setup.lean",
        lean_code="@[expose] public def NoOverflow : Prop := True",
    )


def _serving(files: dict[str, str | bytes], asked: list[str] | None = None):
    """A stand-in for Project.save_files that saves each of ``files`` it is asked for, its text as UTF-8, noting each in
    ``asked``."""

    async def save_files(self, file_paths, folder):
        for path in file_paths:
            if asked is not None:
                asked.append(path)
            if path not in files:
                yield path, None
                continue
            target = Path(folder, *path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            content = files[path]
            target.write_bytes(content.encode() if isinstance(content, str) else content)
            yield path, target

    return save_files


async def _from(declarations, files: dict[str, str | bytes] = PUBLISHED, argv: tuple[str, ...] = (), asked=None) -> int:
    """``aristotle ci setup --from`` a finished project with ``declarations`` that published ``files``."""
    args, action = _parse(["setup", "--from", PROJECT_ID, *argv])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=declarations)),
        patch.object(Project, "save_files", _serving(files, asked)),
    ):
        return await action.run_action(args)


async def test_from_writes_a_lean_property_for_a_published_statement_and_saves_its_files(repo: Path, caplog):
    asked: list[str] = []

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_helper(), _stating(), _proposal("in_prose", "Reads return data.", 2)], asked=asked)

    assert code == EXIT_SUCCESS
    written = manifest.load(repo / "aristotle.toml")
    assert written.properties[0] == manifest.RequestedProperty(
        "no_overflow", manifest.Kind.LEAN, "Fifo.no_overflow", file="Spec/Property.lean"
    )
    assert [(p.id, p.kind) for p in written.properties[1:]] == [("in_prose", manifest.Kind.NATURAL_LANGUAGE)]
    # The generated interface it imports holds no declaration of the run's, so it is never asked for.
    assert asked == ["Spec/Property.lean", "Spec/Setup.lean"]
    assert (repo / "Spec" / "Property.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Property.lean"]
    assert (repo / "Spec" / "Setup.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Setup.lean"]
    assert not (repo / "AristotleHWOut").exists()
    assert "  no_overflow (lean): Fifo.no_overflow in Spec/Property.lean" in caplog.text
    assert (
        "Saved the files of its Lean statements from the run: Spec/Property.lean, Spec/Setup.lean. Commit them as they "
        "are: Aristotle checks a lean property only on the statement it published, unchanged." in caplog.text
    )
    assert (
        "then stage it with the files of its Lean statements, which `aristotle ci` reads only once git tracks them:\n"
        "  git add -- aristotle.toml Spec/Property.lean Spec/Setup.lean\n"
        "check it without starting a run:\n"
        "  aristotle ci --dry-run\n"
        "and commit them:\n"
        f"  {_line('git', 'commit', '-m', 'Add aristotle.toml', '--', 'aristotle.toml', *STATEMENT_FILES)}\n"
    ) in caplog.text
    assert "Aristotle describes it as: The FIFO never accepts a write while full." in (
        repo / "aristotle.toml"
    ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("files", "entry", "comment"),
    [
        (
            PUBLISHED,
            manifest.RequestedProperty(
                "no_overflow", manifest.Kind.LEAN, "Fifo.no_overflow", file="Spec/Property.lean"
            ),
            "Aristotle suggested it on its own; Aristotle describes it as: The FIFO never accepts a write while full. "
            "It guards push.",
        ),
        # Without the file its statement imports, it is no lean entry, and is cut as any suggestion in prose is.
        (
            {path: text for path, text in PUBLISHED.items() if path != "Spec/Setup.lean"},
            manifest.RequestedProperty(
                "no_overflow", manifest.Kind.NATURAL_LANGUAGE, "The FIFO never accepts a write while full."
            ),
            "Aristotle suggested it on its own, and its description went on: It guards push; not a lean property, as "
            "its Lean statement in Spec/Property.lean imports Spec/Setup.lean, which the project doesn't hold",
        ),
    ],
    ids=["published", "without its import"],
)
async def test_a_suggestion_whose_statement_was_published_is_a_lean_entry_its_comment_marks(
    repo: Path, caplog, files: dict[str, str | bytes], entry: manifest.RequestedProperty, comment: str
):
    description = "Suggestion (not requested): The FIFO never accepts a write while full. It guards push."
    declarations = [
        _helper(),
        _requested(_proposal("asked", "It holds.", 1)),
        _stating(minute=2, description=description),
    ]

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from(declarations, files)

    assert code == EXIT_SUCCESS
    assert manifest.load(repo / "aristotle.toml").properties[1] == entry
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert f"# Fifo.no_overflow; proved when proposed; {comment}\n" in text
    shortened = (
        "Check no_overflow before you commit: Aristotle suggested it on its own, and its statement is only the start"
    )
    assert (shortened in caplog.text) == (entry.kind is manifest.Kind.NATURAL_LANGUAGE)


async def test_from_a_statement_saved_with_crlf_line_endings_leaves_it_as_published(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_bytes(PUBLISHED["Spec/Property.lean"].replace("\n", "\r\n").encode())
    (repo / "Spec" / "Setup.lean").write_text(PUBLISHED["Spec/Setup.lean"])
    before = (repo / "Spec" / "Property.lean").read_bytes()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_SUCCESS
    assert (repo / "Spec" / "Property.lean").read_bytes() == before
    assert (
        "The files of its Lean statements are already there as published: Spec/Property.lean, Spec/Setup.lean."
        in caplog.text
    )


@pytest.mark.parametrize(
    ("declaration", "files"),
    [
        (_stating(lean_code="@[expose] public def no_overflow : Prop := True"), PUBLISHED),
        (_stating(), {}),
        (_stating(), {"Spec/Property.lean": PUBLISHED["Spec/Property.lean"].encode() + b"-- caf\xe9\n"}),
        (_stating(filename="../Spec/Property.lean"), PUBLISHED),
        (_stating(lean_code=None), PUBLISHED),
        (_stating(filename=""), PUBLISHED),
    ],
    ids=["statement-not-in-file", "file-not-published", "not-the-statement", "path-out", "no-statement", "no-file"],
)
async def test_from_writes_prose_for_a_property_with_no_statement_its_published_file_holds(
    repo: Path, declaration, files: dict[str, str]
):
    code = await _from([declaration], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.NATURAL_LANGUAGE, None)
    assert not (repo / "Spec").exists()


async def test_from_writes_one_lean_property_for_a_statement_two_properties_register(repo: Path):
    again = _stating("no_overflow_again", minute=2).model_copy(update={"name": "Fifo.no_overflow"})

    code = await _from([_helper(), _stating(), again])

    assert code == EXIT_SUCCESS
    kinds = [(p.id, p.kind) for p in manifest.load(repo / "aristotle.toml").properties]
    assert kinds == [("no_overflow", manifest.Kind.LEAN), ("no_overflow_again", manifest.Kind.NATURAL_LANGUAGE)]


def _specified(lines: tuple[int, int] | None, declaration_id: str = "no_overflow", minute: int = 1):
    """A conversation's property under the label it was stated under, for which the project gives ``lines`` of
    Spec/Property.lean, its public specification, instead of Lean text."""
    declaration = _proposal(declaration_id, "The FIFO never accepts a write while full.", minute)
    declaration = declaration.model_copy(update={"name": "fifo.no_overflow"})
    declaration._lean_lines = lines
    return declaration


@pytest.mark.parametrize("lines", [(6, 8), (7, 8)], ids=["with its docstring", "without its docstring"])
async def test_from_a_conversation_writes_a_lean_property_for_the_lines_of_its_public_specification(
    repo: Path, caplog, lines: tuple[int, int]
):
    asked: list[str] = []

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_specified(lines)], asked=asked)

    assert code == EXIT_SUCCESS
    # Under the name its declaration there declares, not the label.
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written == manifest.RequestedProperty(
        "no_overflow", manifest.Kind.LEAN, "no_overflow", file="Spec/Property.lean"
    )
    assert asked == ["Spec/Property.lean", "Spec/Setup.lean"]
    assert (repo / "Spec" / "Property.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Property.lean"]
    assert (repo / "Spec" / "Setup.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Setup.lean"]
    assert "  no_overflow (lean): no_overflow in Spec/Property.lean" in caplog.text
    assert (
        "# fifo.no_overflow; proved when proposed; Aristotle describes it as: The FIFO never accepts a write while "
        "full.\n"
    ) in (repo / "aristotle.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("lines", "files"),
    [
        ((7, 7), PUBLISHED),
        ((3, 4), PUBLISHED),
        ((6, 9), PUBLISHED),
        ((20, 30), PUBLISHED),
        ((6, 8), {}),
        (None, PUBLISHED),
    ],
    ids=[
        "part-of-its-declaration",
        "no-declaration",
        "partly-past-the-end",
        "past-the-end",
        "file-not-published",
        "no-lines",
    ],
)
async def test_from_a_conversation_writes_prose_where_the_lines_of_its_public_specification_hold_no_statement(
    repo: Path, lines: tuple[int, int] | None, files: dict[str, str]
):
    asked: list[str] = []

    code = await _from([_specified(lines)], files, asked=asked)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written == manifest.RequestedProperty(
        "no_overflow", manifest.Kind.NATURAL_LANGUAGE, "The FIFO never accepts a write while full."
    )
    assert not (repo / "Spec").exists()
    # A row with no lines names no statement to download.
    assert ("Spec/Property.lean" in asked) is (lines is not None)


async def test_from_a_conversation_writes_one_lean_property_for_a_public_specification_two_properties_share(repo: Path):
    code = await _from([_specified((6, 8)), _specified((7, 8), "no_overflow_again", minute=2)])

    assert code == EXIT_SUCCESS
    kinds = [(p.id, p.kind) for p in manifest.load(repo / "aristotle.toml").properties]
    assert kinds == [("no_overflow", manifest.Kind.LEAN), ("no_overflow_again", manifest.Kind.NATURAL_LANGUAGE)]


SPEC_HEADER = "module\n\npublic import Spec.Setup\n\n"
"""The lines of a specification file before its statements: a statement after them starts at line 5."""


@pytest.mark.parametrize(
    ("text", "statement"),
    [
        (f"{SPEC_HEADER}namespace Fifo\n\n{LEAN_STATEMENT}\n\nend Fifo\n", "Fifo.no_overflow"),
        (
            f"{SPEC_HEADER}namespace Fifo\n\n{LEAN_STATEMENT.replace(' no_overflow', ' _root_.no_overflow')}\n\nend Fifo\n",
            "no_overflow",
        ),
        (
            f'{SPEC_HEADER}namespace Fifo\ndef label : String := "fifo"\n{LEAN_STATEMENT}\n\nend Fifo\n',
            "Fifo.no_overflow",
        ),
        (f"{SPEC_HEADER}end Fifo\n\n{LEAN_STATEMENT}\n", None),
        # A name written with «» quotes, which Lean prints only for some names.
        (f"{SPEC_HEADER}namespace «Fifo-spec»\n\n{LEAN_STATEMENT}\n\nend «Fifo-spec»\n", None),
        (
            f"{SPEC_HEADER}namespace Fifo\n\n{LEAN_STATEMENT.replace(' no_overflow', ' «no overflow»')}\n\nend Fifo\n",
            None,
        ),
    ],
    ids=["in-a-namespace", "from-the-root", "below-a-string", "end-of-no-namespace", "quoted-namespace", "quoted-name"],
)
async def test_from_a_conversation_names_a_lean_property_with_the_namespace_around_its_declaration(
    repo: Path, text: str, statement: str | None
):
    code = await _from(
        [_specified((7, 9))], {"Spec/Property.lean": text, "Spec/Setup.lean": PUBLISHED["Spec/Setup.lean"]}
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    if statement is None:
        assert (written.kind, written.statement) == (manifest.Kind.NATURAL_LANGUAGE, _specified(None).description)
    else:
        assert (written.kind, written.statement, written.file) == (manifest.Kind.LEAN, statement, "Spec/Property.lean")


@pytest.mark.parametrize(
    ("lines", "kind"),
    [((7, 10), manifest.Kind.LEAN), ((8, 10), manifest.Kind.NATURAL_LANGUAGE)],
    ids=["from-its-docstring", "inside-its-docstring"],
)
async def test_from_a_conversation_reads_no_statement_from_lines_that_start_inside_a_comment(
    repo: Path, lines: tuple[int, int], kind: manifest.Kind
):
    # The docstring's second line reads as declaring "of", which no statement of the file is.
    statement = LEAN_STATEMENT.replace("full. -/", "full,\nfor each instance of the queue. -/")
    text = f"{SPEC_HEADER}namespace Fifo\n\n{statement}\n\nend Fifo\n"

    code = await _from(
        [_specified(lines)], {"Spec/Property.lean": text, "Spec/Setup.lean": PUBLISHED["Spec/Setup.lean"]}
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.statement) == (
        (kind, "Fifo.no_overflow") if kind is manifest.Kind.LEAN else (kind, _specified(None).description)
    )


async def test_from_a_conversation_writes_a_lean_property_for_each_of_two_statements_one_name_declares(repo: Path):
    other = LEAN_STATEMENT.replace("  NoOverflow", "  NoOverflow ∧ True")
    text = f"{SPEC_HEADER}namespace A\n\n{LEAN_STATEMENT}\n\nend A\n\nnamespace B\n\n{other}\n\nend B\n"
    declarations = [_specified((7, 9)), _specified((15, 17), "no_overflow_b", minute=2)]

    code = await _from(declarations, {"Spec/Property.lean": text, "Spec/Setup.lean": PUBLISHED["Spec/Setup.lean"]})

    assert code == EXIT_SUCCESS
    assert [(p.id, p.kind, p.statement) for p in manifest.load(repo / "aristotle.toml").properties] == [
        ("no_overflow", manifest.Kind.LEAN, "A.no_overflow"),
        ("no_overflow_b", manifest.Kind.LEAN, "B.no_overflow"),
    ]


LEAN_ENTRY = manifest.RequestedProperty(
    "no_overflow", manifest.Kind.LEAN, "Fifo.no_overflow", file="Spec/Property.lean"
)


@pytest.mark.parametrize("published", [PUBLISHED, {}], ids=["its file published", "its file not published"])
async def test_from_an_aristotle_ci_project_keeps_its_manifests_lean_entry_as_committed(
    repo: Path, published: dict[str, str | bytes]
):
    text = await _setup_from(
        repo, {}, [_helper(), _stating()], task=_ci_run(LEAN_ENTRY), uploaded=_uploaded(LEAN_ENTRY), published=published
    )

    assert manifest.load(repo / "aristotle.toml").properties == [LEAN_ENTRY]
    assert "check it before you commit" not in text


async def test_from_an_aristotle_ci_conversation_keeps_its_lean_entry_under_the_uuid_it_registered_it_with(
    repo: Path,
):
    entry = manifest.RequestedProperty("no_overflow", manifest.Kind.LEAN, "no_overflow", file="Spec/Property.lean")
    # A conversation reports a property under its UUID and label, and its statement as lines of its file.
    registered = _stating(lean_code=None).model_copy(
        update={"declaration_id": runner.property_uuid("no_overflow"), "name": "fifo_no_overflow"}
    )
    registered._lean_lines = (6, 8)

    text = await _setup_from(
        repo,
        {},
        [_helper(), registered],
        task=_ci_run(entry),
        uploaded=_uploaded(entry),
        published=PUBLISHED,
        conversation=True,
    )

    assert manifest.load(repo / "aristotle.toml").properties == [entry]
    assert "check it before you commit" not in text


async def test_from_an_aristotle_ci_project_writes_no_second_lean_entry_for_a_statement_its_manifest_names(repo: Path):
    again = _stating("no_overflow_again", minute=2).model_copy(update={"name": "Fifo.no_overflow"})

    await _setup_from(
        repo,
        {},
        [_helper(), _stating(), again],
        task=_ci_run(LEAN_ENTRY),
        uploaded=_uploaded(LEAN_ENTRY),
        published=PUBLISHED,
    )

    kinds = [(p.id, p.kind) for p in manifest.load(repo / "aristotle.toml").properties]
    assert kinds == [("no_overflow", manifest.Kind.LEAN), ("no_overflow_again", manifest.Kind.NATURAL_LANGUAGE)]


async def test_from_an_aristotle_ci_project_notes_a_lean_statement_only_on_the_suggestion_that_has_it(repo: Path):
    entry = manifest.RequestedProperty("never_overflows", manifest.Kind.NATURAL_LANGUAGE, "Writes while full drop.")
    files = {path: text for path, text in PUBLISHED.items() if path != "Spec/Setup.lean"}

    text = await _setup_from(
        repo,
        {},
        [_stating(), _proposal("never_overflows", "In fifo, a write while full is dropped.", 2)],
        task=_ci_run(entry),
        uploaded=_uploaded(entry),
        published=files,
    )

    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.id, p.kind) for p in written] == [
        ("no_overflow", manifest.Kind.NATURAL_LANGUAGE),
        ("never_overflows", manifest.Kind.NATURAL_LANGUAGE),
    ]
    assert text.count("not a lean property, as its Lean statement in Spec/Property.lean imports") == 1


@pytest.mark.parametrize(
    ("reported", "update"),
    [
        (
            {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.STATEMENT_CHECK_FAILED},
            {"failure_message": "unknown identifier 'NoOverflow'"},
        ),
        (
            {"status": DeclarationStatus.IN_PROGRESS, "description": "Doesn't build: unknown identifier 'NoOverflow'"},
            {},
        ),
        (
            {
                "status": DeclarationStatus.FAILED,
                "failure_reason": DeclarationFailureReason.STATEMENT_CHECK_FAILED,
                "lean_code": None,
            },
            {"failure_message": "unknown identifier 'NoOverflow'", "filename": ""},
        ),
    ],
    ids=["by its failure reason", "by its description", "on a row with no statement or file of its own"],
)
async def test_from_an_aristotle_ci_project_warns_of_its_lean_entry_whose_statement_the_run_says_doesnt_build(
    repo: Path, caplog, reported: dict, update: dict
):
    failed = _stating(**reported).model_copy(update=update)

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo,
            {},
            [_helper(), failed],
            task=_ci_run(LEAN_ENTRY),
            uploaded=_uploaded(LEAN_ENTRY),
            published=PUBLISHED,
        )

    assert manifest.load(repo / "aristotle.toml").properties == [LEAN_ENTRY]
    assert (
        "; Aristotle reports its Lean statement in Spec/Property.lean doesn't build: unknown identifier 'NoOverflow'\n"
        in text
    )
    assert (
        "Aristotle reports that the committed statement of no_overflow no longer builds against the code, so "
        "`aristotle ci` fails on it as it stands. Make the code fit it again, or replace the property: in plain "
        "language, or with a statement a new run publishes for the code as it is now."
    ) in caplog.text
    # The build error isn't what the property says.
    assert "describes it as: Doesn't build" not in text


@pytest.mark.parametrize(
    "registered",
    [
        {"name": "Fifo.other"},
        {"filename": "Spec/Other.lean"},
        {"lean_code": "@[expose] public def no_overflow : Prop := False"},
    ],
    ids=["another name", "another file", "another text"],
)
async def test_from_an_aristotle_ci_project_says_nothing_of_a_build_report_on_another_statement_than_its_lean_entrys(
    repo: Path, caplog, registered: dict
):
    other = _stating(**CHECK_FAILED).model_copy(update={**registered, "failure_message": "unknown identifier 'Nope'"})

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo,
            {},
            [_helper(), other],
            task=_ci_run(LEAN_ENTRY),
            uploaded=_uploaded(LEAN_ENTRY),
            published=PUBLISHED,
        )

    assert manifest.load(repo / "aristotle.toml").properties == [LEAN_ENTRY]
    # `aristotle ci` fails it as not the committed statement, which says nothing of whether the committed one builds.
    assert "doesn't build" not in text
    assert "doesn't build" not in caplog.text


@pytest.mark.parametrize(
    "ended",
    [TaskStatus.FAILED, TaskStatus.CANCELED, TaskStatus.OUT_OF_BUDGET],
    ids=["failed", "cancelled", "out of budget"],
)
async def test_from_an_aristotle_ci_project_takes_no_build_report_from_a_run_that_stopped_short(
    repo: Path, caplog, ended: TaskStatus
):
    run = _ci_run(LEAN_ENTRY)
    run.status = ended
    failed = _stating(**CHECK_FAILED).model_copy(update={"failure_message": "unknown identifier 'NoOverflow'"})

    with caplog.at_level(logging.INFO, logger="aristotle"):
        text = await _setup_from(
            repo, {}, [_helper(), failed], task=run, uploaded=_uploaded(LEAN_ENTRY), published=PUBLISHED
        )

    assert manifest.load(repo / "aristotle.toml").properties == [LEAN_ENTRY]
    # `aristotle ci` takes no such report from the run either, as it may have stopped before it registered the statement.
    assert "doesn't build" not in text
    assert "no longer builds" not in caplog.text


async def test_from_an_aristotle_ci_project_leaves_a_lean_entry_a_later_run_changed_to_its_restated_warning(
    repo: Path, caplog
):
    run = _ci_run(LEAN_ENTRY)
    run.agent_task_id = "ci-run"
    follow_up = _task()
    follow_up.agent_task_id = "follow-up"
    follow_up.created_at = datetime(2026, 1, 3)
    failed = _stating(**CHECK_FAILED).model_copy(
        update={"failure_message": "unknown identifier 'NoOverflow'", "last_updated": datetime(2026, 1, 4)}
    )

    with caplog.at_level(logging.INFO, logger="aristotle"):
        await _setup_from_listing([_helper(), failed], [follow_up, run], run, _uploaded(LEAN_ENTRY), PUBLISHED)

    text = (repo / "aristotle.toml").read_text()
    assert manifest.load(repo / "aristotle.toml").properties == [LEAN_ENTRY]
    assert "a later run changed it after the `aristotle ci` run" in text
    # That run's failure is of its own statement, which may not be the committed one.
    assert "doesn't build" not in text
    assert "doesn't build" not in caplog.text


async def test_from_warns_only_of_a_copied_lean_entry_whose_statement_doesnt_build(repo: Path, caplog):
    unbuilt = _stating(**CHECK_FAILED).model_copy(update={"failure_message": "unknown identifier 'NoOverflow'"})

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_helper(), unbuilt])

    assert code == EXIT_SUCCESS
    # Written from its description, it isn't a lean property, so `aristotle ci` doesn't fail it on the build.
    assert "not a lean property, as Aristotle reports" in (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert "no longer builds against the code" not in caplog.text


async def test_from_writes_no_missing_file_note_on_a_lean_property(repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_helper(), _stating(source_file="original/fifo.v")])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.LEAN
    # Its statement is its file's, which names no design file.
    assert "isn't in the repository" not in (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert "isn't in the repository" not in caplog.text


async def test_from_notes_what_aristotle_says_a_lean_property_assumes(repo: Path):
    stated = _stating(description="The FIFO never accepts a write while full. Assumes: rst is high in cycle 0.")

    code = await _from([_helper(), stated])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.assumptions is None
    assert "; Aristotle says it assumes: rst is high in cycle 0." in (repo / "aristotle.toml").read_text(
        encoding="utf-8"
    )


async def test_from_writes_nothing_while_a_statement_file_there_differs_from_the_published_one(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_text("-- Mine.\n")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_USAGE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert (repo / "Spec" / "Property.lean").read_text(encoding="utf-8") == "-- Mine.\n"
    assert not (repo / "Spec" / "Setup.lean").exists()
    assert caplog.messages[-1].startswith(
        f"{Path('Spec', 'Property.lean')} already exists, and differs from the file Aristotle published there, so "
        "nothing was written. To replace it:"
    )
    assert f"aristotle ci setup --from {PROJECT_ID} --force" in caplog.messages[-1]


async def test_from_with_force_replaces_a_statement_file_that_differs(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_text("-- Mine.\n")

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_helper(), _stating()], argv=("--force",))

    assert code == EXIT_SUCCESS
    assert (repo / "Spec" / "Property.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Property.lean"]
    assert "Saved the files of its Lean statements from the run: Spec/Property.lean, Spec/Setup.lean." in caplog.text


async def test_from_writes_nothing_while_a_statement_file_there_is_a_link_even_to_the_published_text(
    repo: Path, caplog
):
    """`aristotle ci` refuses a link in a statement file's place, whatever it leads to."""
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Elsewhere.lean").write_text(PUBLISHED["Spec/Property.lean"])
    _link(repo / "Spec" / "Property.lean", Path("Elsewhere.lean"))

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_USAGE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert (repo / "Spec" / "Property.lean").is_symlink()
    assert caplog.messages[-1].startswith(
        f"{Path('Spec', 'Property.lean')} is a symbolic link, where `aristotle ci` needs the file Aristotle published, "
        "so nothing was written. To replace it:"
    )
    assert f"aristotle ci setup --from {PROJECT_ID} --force" in caplog.messages[-1]


async def test_from_names_a_statement_file_that_differs_and_a_link_in_one_error(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Elsewhere.lean").write_text(PUBLISHED["Spec/Property.lean"])
    _link(repo / "Spec" / "Property.lean", Path("Elsewhere.lean"))
    (repo / "Spec" / "Setup.lean").write_text("-- Mine.\n")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith(
        f"{Path('Spec', 'Setup.lean')} already exists, and differs from the file Aristotle published there, and "
        f"{Path('Spec', 'Property.lean')} is a symbolic link, where `aristotle ci` needs the file Aristotle published, "
        "so nothing was written. To replace them:"
    )


async def test_from_with_force_replaces_a_link_with_the_published_statement_file(repo: Path):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Elsewhere.lean").write_text(PUBLISHED["Spec/Property.lean"])
    _link(repo / "Spec" / "Property.lean", Path("Elsewhere.lean"))

    code = await _from([_helper(), _stating()], argv=("--force",))

    assert code == EXIT_SUCCESS
    assert not (repo / "Spec" / "Property.lean").is_symlink()
    assert (repo / "Spec" / "Property.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Property.lean"]
    assert (repo / "Spec" / "Elsewhere.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Property.lean"]


async def test_from_writes_nothing_beyond_a_folder_that_is_a_link_even_with_force(repo: Path, caplog):
    """git tracks no file beyond a link, so its `git add` line couldn't stage the statement files."""
    (repo / "Real").mkdir()
    _link(repo / "Spec", Path("Real"), folder=True)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()], argv=("--force",))

    assert code == EXIT_USAGE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert list((repo / "Real").iterdir()) == []
    assert caplog.messages[-1].startswith(
        "Could not save the Lean statements' files, so the manifest was not written: Spec is a symbolic link, and git "
        f"tracks no file beyond one, such as {Path('Spec', 'Property.lean')}\n"
    )


async def test_from_writes_nothing_when_a_statement_file_cannot_be_downloaded(repo: Path, caplog):
    async def save_files(self, file_paths, folder):
        raise AristotleAPIError("Aristotle is unavailable.", status_code=503)
        yield  # An async generator, as Project.save_files is.

    args, action = _parse(["setup", "--from", PROJECT_ID])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_stating()])),
        patch.object(Project, "save_files", save_files),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        code = await action.run_action(args)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert caplog.messages[-1].startswith(
        f"The files of project {PROJECT_ID}'s Lean statements couldn't be downloaded, so nothing was written: "
        "Aristotle is unavailable.\nOnce that is fixed, run it again with:"
    )


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(404, json={"detail": "Not Found"}), EXIT_SUCCESS),
        # A proxy's or a gateway's 404 as an HTML page, where Aristotle's is JSON.
        (httpx.Response(404, html="<html><title>404 Not Found</title></html>"), EXIT_NOT_FOUND),
    ],
    ids=["Aristotle's 404", "a proxy's HTML 404"],
)
async def test_from_takes_a_file_the_project_lacks_as_missing_but_writes_nothing_at_a_proxys_html_404_on_one(
    repo: Path, api_server, caplog, answer: httpx.Response, code: int
):
    def published(request: httpx.Request) -> httpx.Response:
        path = request.url.params["file_path"]
        if path == "Spec/Setup.lean":
            return answer
        content = PUBLISHED[path].encode()
        return httpx.Response(200, content=content, headers={"content-type": "application/octet-stream"})

    requests = api_server(published, published)
    args, action = _parse(["setup", "--from", PROJECT_ID])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "from_id", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_stating()])),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        assert await action.run_action(args) == code

    assert [request.url.params["file_path"] for request in requests] == list(STATEMENT_FILES)
    if code == EXIT_SUCCESS:
        [written] = manifest.load(repo / "aristotle.toml").properties
        assert written.kind == manifest.Kind.NATURAL_LANGUAGE
        assert "imports Spec/Setup.lean, which the project doesn't hold" in (repo / "aristotle.toml").read_text(
            encoding="utf-8"
        )
    else:
        assert not (repo / "aristotle.toml").exists()
        assert not (repo / "Spec").exists()
        assert caplog.messages[-1].startswith(
            f"The files of project {PROJECT_ID}'s Lean statements couldn't be downloaded, so nothing was written: "
            "Error: request "
        )
        assert "404 Not Found" in caplog.messages[-1] and "proxy" in caplog.messages[-1]


async def test_a_setup_run_writes_a_lean_property_for_a_statement_it_published(repo: Path):
    args, action = _parse(["setup"])
    assert action.preflight(args) is None
    with (
        patch.object(Project, "create", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_helper(), _stating()])),
        patch.object(Project, "save_files", _serving(PUBLISHED)),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Property.lean")
    assert (repo / "Spec" / "Setup.lean").exists()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
async def test_from_writes_nothing_where_a_statement_file_would_land_outside_the_folder(
    repo: Path, tmp_path_factory, caplog
):
    outside = tmp_path_factory.mktemp("outside")
    (repo / "Spec").symlink_to(outside, target_is_directory=True)

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_USAGE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert list(outside.iterdir()) == []
    assert caplog.messages[-1].startswith(
        "Could not save the Lean statements' files, so the manifest was not written: "
    )
    assert "is outside" in caplog.messages[-1]


async def test_from_writes_no_manifest_when_a_statement_file_cannot_be_saved(repo: Path, caplog):
    (repo / "Spec").write_text("A file where the statements' folder goes.\n")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_helper(), _stating()])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert caplog.messages[-1].startswith(
        "Could not save the Lean statements' files, so the manifest was not written: "
    )


async def test_from_saves_a_spec_file_the_statement_imports_though_no_declaration_is_in_it(repo: Path):
    asked: list[str] = []

    code = await _from([_stating()], asked=asked)

    assert code == EXIT_SUCCESS
    assert asked == ["Spec/Property.lean", "Spec/Setup.lean"]
    assert (repo / "Spec" / "Setup.lean").read_text(encoding="utf-8") == PUBLISHED["Spec/Setup.lean"]


async def test_from_writes_prose_for_a_registered_statement_that_is_only_part_of_its_declaration(repo: Path):
    code = await _from([_stating(lean_code="@[expose] public def no_overflow : Prop :=")])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE


async def test_from_writes_prose_for_a_statement_importing_a_file_the_project_does_not_hold(repo: Path):
    files = {path: text for path, text in PUBLISHED.items() if path != "Spec/Setup.lean"}

    code = await _from([_stating()], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.NATURAL_LANGUAGE, None)
    assert (
        "; not a lean property, as its Lean statement in Spec/Property.lean imports Spec/Setup.lean, which the "
        "project doesn't hold"
    ) in (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert not (repo / "Spec").exists()


async def test_from_notes_a_missing_import_only_where_it_alone_keeps_the_statement_out(repo: Path):
    files = {path: text for path, text in PUBLISHED.items() if path != "Spec/Setup.lean"}

    code = await _from([_stating(lean_code="@[expose] public def no_overflow : Prop :=")], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    assert "not a lean property" not in (repo / "aristotle.toml").read_text(encoding="utf-8")


CHECK_FAILED = {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.STATEMENT_CHECK_FAILED}


@pytest.mark.parametrize(
    ("unbuilt", "statement", "said"),
    [
        (
            {
                **CHECK_FAILED,
                "failure_message": (
                    "Spec/Property.lean:5:31: unknown identifier 'count'\n\nSpec/Setup.lean:3:4: Lean rejects this line"
                ),
            },
            "The FIFO never accepts a write while full.",
            ": Spec/Property.lean:5:31: unknown identifier 'count'; Spec/Setup.lean:3:4: Lean rejects this line",
        ),
        (CHECK_FAILED, "The FIFO never accepts a write while full.", ""),
        (
            {"status": DeclarationStatus.IN_PROGRESS, "description": "Doesn't build: unknown identifier 'count'"},
            "Fifo.no_overflow",
            ": unknown identifier 'count'",
        ),
        (
            {
                "status": DeclarationStatus.IN_PROGRESS,
                "description": "Doesn't build:\n```\nSpec/Property.lean:5:31: unknown identifier 'count'\n```",
            },
            "Fifo.no_overflow",
            ": Spec/Property.lean:5:31: unknown identifier 'count'",
        ),
        (
            {
                "status": DeclarationStatus.FAILED,
                "failure_reason": DeclarationFailureReason.INCOMPLETE,
                "failure_message": "ran out of steps",
                "description": "Doesn't build: unknown identifier 'count'",
            },
            "Fifo.no_overflow",
            ": unknown identifier 'count'",
        ),
    ],
    ids=[
        "statement-check",
        "statement-check-without-error",
        "description",
        "fenced-description",
        "description-with-another-reason",
    ],
)
async def test_from_writes_a_statement_aristotle_reports_does_not_build_as_before_saying_so(
    repo: Path, unbuilt: dict, statement: str, said: str
):
    message = unbuilt.get("failure_message")
    stated = _stating(**{key: value for key, value in unbuilt.items() if key != "failure_message"})

    code = await _from([stated.model_copy(update={"failure_message": message})])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.statement, written.file) == (manifest.Kind.NATURAL_LANGUAGE, statement, None)
    assert (
        f"; not a lean property, as Aristotle reports its Lean statement in Spec/Property.lean doesn't build{said}\n"
    ) in (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert not (repo / "Spec").exists()


async def test_from_gives_a_build_report_after_the_missing_import_that_keeps_a_statement_out(repo: Path):
    files = {path: text for path, text in PUBLISHED.items() if path != "Spec/Setup.lean"}
    unbuilt = _stating(**CHECK_FAILED).model_copy(
        update={"failure_message": "Spec/Property.lean:5:31: unknown identifier 'count'"}
    )

    code = await _from([unbuilt], files)

    assert code == EXIT_SUCCESS
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert (
        "; not a lean property, as its Lean statement in Spec/Property.lean imports Spec/Setup.lean, which the project "
        "doesn't hold; Aristotle reports its Lean statement in Spec/Property.lean doesn't build: "
        "Spec/Property.lean:5:31: unknown identifier 'count'\n"
    ) in text
    assert text.count("not a lean property, as") == 1


ROOTED_STATEMENT = (
    "/-- nibble returns a digit below 16. -/\ndef nibble_below_16 (operations : Operations) : Prop :=\n  True"
)
ROOTED_FILE = "Spec/Nibble/Statements.lean"
ROOTED = {
    ROOTED_FILE: f"module\n\npublic import Nibble.Operations\n\n{ROOTED_STATEMENT}\n",
    "Spec/Nibble/Operations.lean": "module\n\npublic import Nibble.Rust\n\nstructure Operations where\n",
    "Spec/Nibble/Rust.lean": "module\n\npublic import Std\n",
}
"""The files a run published whose statement's imports take Spec/ as the root of the Lean sources, as in
``Nibble.Operations`` for Spec/Nibble/Operations.lean."""


def _rooted(declaration_id: str = "nibble_below_16", lean_code: str = ROOTED_STATEMENT, **kwargs):
    """A property whose Lean statement is ``lean_code`` in the file of ROOTED that imports the others."""
    return _proposal(
        declaration_id, "nibble returns a digit below 16.", 1, lean_code=lean_code, filename=ROOTED_FILE, **kwargs
    )


async def test_from_writes_prose_for_a_statement_whose_imports_take_its_folder_as_the_root_of_the_lean_sources(
    repo: Path, caplog
):
    asked: list[str] = []

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_rooted()], ROOTED, asked=asked)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.statement, written.file) == (
        manifest.Kind.NATURAL_LANGUAGE,
        "nibble returns a digit below 16.",
        None,
    )
    assert (
        "; not a lean property, as its Lean statement in Spec/Nibble/Statements.lean imports Nibble.Operations from "
        "Spec/Nibble/Operations.lean, which takes Spec/ as the root of the Lean sources, a layout `aristotle ci` "
        "doesn't set up\n"
    ) in (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert (
        "nibble_below_16 isn't written as a lean property: its Lean statement imports modules that Lean finds only "
        "when the statement's top folder, such as Spec/, is the root of the Lean sources. `aristotle ci` builds from "
        "the top of the repository, so the statement wouldn't build in a run. Its comment names those modules and their "
        "files. To check it as a lean property, set up from a new run, whose statements import modules from the top of "
        "the repository."
    ) in caplog.messages
    assert "Saved the files of its Lean statements" not in caplog.text
    assert not (repo / "Spec").exists()
    # The module is looked for under the folder, then, found there, from the top, and neither file's imports are followed.
    assert asked == [ROOTED_FILE, "Spec/Nibble/Operations.lean", "Nibble/Operations.lean"]


async def test_from_names_each_property_and_import_that_a_layout_rooted_at_its_folder_keeps_out(repo: Path, caplog):
    second = "def nibble_total (operations : Operations) : Prop :=\n  True"
    files = {
        **ROOTED,
        ROOTED_FILE: f"module\n\npublic import Nibble.Operations\npublic import Nibble.Rust\n\n{ROOTED_STATEMENT}\n\n"
        f"{second}\n",
    }

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        code = await _from([_rooted(), _rooted("nibble_total", second)], files)

    assert code == EXIT_SUCCESS
    assert [p.kind for p in manifest.load(repo / "aristotle.toml").properties] == [manifest.Kind.NATURAL_LANGUAGE] * 2
    assert (repo / "aristotle.toml").read_text(encoding="utf-8").count(
        "imports Nibble.Operations from Spec/Nibble/Operations.lean, Nibble.Rust from Spec/Nibble/Rust.lean, which "
        "take Spec/ as the root of the Lean sources, a layout `aristotle ci` doesn't set up\n"
    ) == 2
    assert (
        "nibble_below_16, nibble_total aren't written as lean properties: each Lean statement imports modules that "
        "Lean finds only when the statement's top folder, such as Spec/, is the root of the Lean sources. "
        "`aristotle ci` builds from the top of the repository, so the statements wouldn't build in a run. Each comment "
        "names those modules and their files. To check them as lean properties, set up from a new run, whose "
        "statements import modules from the top of the repository."
    ) in caplog.messages


async def test_from_gives_a_build_report_after_the_rooted_imports_that_keep_a_statement_out(repo: Path):
    unbuilt = _rooted(**CHECK_FAILED).model_copy(update={"failure_message": "unknown identifier 'Operations'"})

    code = await _from([unbuilt], ROOTED)

    assert code == EXIT_SUCCESS
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert (
        "a layout `aristotle ci` doesn't set up; Aristotle reports its Lean statement in Spec/Nibble/Statements.lean "
        "doesn't build: unknown identifier 'Operations'\n"
    ) in text
    assert text.count("not a lean property, as") == 1


async def test_from_notes_only_the_missing_import_of_a_statement_that_also_imports_from_a_rooted_layout(
    repo: Path, caplog
):
    files = {
        **ROOTED,
        ROOTED_FILE: f"module\n\npublic import Spec.Gone\npublic import Nibble.Operations\n\n{ROOTED_STATEMENT}\n",
    }

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        code = await _from([_rooted()], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert (
        "; not a lean property, as its Lean statement in Spec/Nibble/Statements.lean imports Spec/Gone.lean, which the "
        "project doesn't hold\n"
    ) in text
    assert "root of the Lean sources" not in text
    assert "written as a lean property" not in caplog.text


async def test_a_setup_run_writes_prose_for_a_statement_whose_imports_take_its_folder_as_the_root(repo: Path, caplog):
    args, action = _parse(["setup"])
    assert action.preflight(args) is None
    with (
        caplog.at_level(logging.WARNING, logger="aristotle"),
        patch.object(Project, "create", AsyncMock(return_value=_project())),
        patch.object(Project, "get_tasks", AsyncMock(return_value=([_task()], None))),
        patch.object(Project, "get_declarations", AsyncMock(return_value=[_rooted()])),
        patch.object(Project, "save_files", _serving(ROOTED)),
    ):
        code = await action.run_action(args)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    assert caplog.messages[-1] == (
        "nibble_below_16 isn't written as a lean property: its Lean statement imports modules that Lean finds only "
        "when the statement's top folder, such as Spec/, is the root of the Lean sources. `aristotle ci` builds from "
        "the top of the repository, so the statement wouldn't build in a run. Its comment names those modules and their "
        "files."
    )
    assert not (repo / "Spec").exists()


async def test_from_an_aristotle_ci_project_keeps_its_manifests_lean_entry_whose_imports_are_rooted(repo: Path):
    entry = manifest.RequestedProperty("nibble_below_16", manifest.Kind.LEAN, "Fifo.nibble_below_16", file=ROOTED_FILE)

    await _setup_from(repo, {}, [_rooted()], task=_ci_run(entry), uploaded=_uploaded(entry), published=ROOTED)

    assert manifest.load(repo / "aristotle.toml").properties == [entry]


async def test_from_writes_a_lean_property_for_a_rust_statement_that_imports_its_interface_from_the_top(repo: Path):
    statement = "def nibble_below_16 : Property := fun S =>\n  True"
    files = {
        "Spec/Nibble.lean": f"module\n\npublic import Spec.Rust\npublic import SepLogic.Public\npublic import "
        f"Mathlib.Tactic\n\n{statement}\n",
        "Spec/Rust.lean": "-- Generated each run from the crate.\n",
        "SepLogic/Public.lean": "-- Installed each run.\n",
    }
    asked: list[str] = []

    code = await _from(
        [_proposal("nibble_below_16", "It returns a digit.", 1, lean_code=statement, filename="Spec/Nibble.lean")],
        files,
        asked=asked,
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Nibble.lean")
    assert asked == ["Spec/Nibble.lean"]
    assert sorted(path.relative_to(repo).as_posix() for path in (repo / "Spec").rglob("*")) == ["Spec/Nibble.lean"]


async def test_from_writes_a_lean_property_for_a_statement_whose_module_is_also_at_its_path_from_the_top(repo: Path):
    statement = "def clamp_range : Prop :=\n  True"
    files = {
        "Spec/Clamp/Range.lean": f"module\n\npublic import Clamp.Public\n\n{statement}\n",
        "Clamp/Public.lean": "-- Generated each run from clamp.c.\n",
        "Spec/Clamp/Public.lean": "-- Another file of the folder.\n",
    }
    asked: list[str] = []

    code = await _from(
        [_proposal("clamp_range", "It clamps.", 1, lean_code=statement, filename="Spec/Clamp/Range.lean")],
        files,
        asked=asked,
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Clamp/Range.lean")
    assert asked == ["Spec/Clamp/Range.lean", "Spec/Clamp/Public.lean", "Clamp/Public.lean"]


async def test_from_reads_the_imports_of_a_statement_file_another_one_imports_from_a_rooted_layout(repo: Path):
    first = "def a_holds : Prop :=\n  True"
    second = "def b_holds : Prop :=\n  True"
    files = {
        "Spec/Crate/Statements/A.lean": f"module\n\npublic import Crate.Statements.B\n\n{first}\n",
        "Spec/Crate/Statements/B.lean": f"module\n\npublic import Crate.Ops\n\n{second}\n",
        "Spec/Crate/Ops.lean": "module\n",
    }
    declarations = [
        _proposal("a_holds", "A holds.", 1, lean_code=first, filename="Spec/Crate/Statements/A.lean"),
        _proposal("b_holds", "B holds.", 2, lean_code=second, filename="Spec/Crate/Statements/B.lean"),
    ]

    code = await _from(declarations, files)

    assert code == EXIT_SUCCESS
    written = manifest.load(repo / "aristotle.toml").properties
    assert [(p.id, p.kind) for p in written] == [
        ("a_holds", manifest.Kind.NATURAL_LANGUAGE),
        ("b_holds", manifest.Kind.NATURAL_LANGUAGE),
    ]
    assert "imports Crate.Ops from Spec/Crate/Ops.lean, which takes Spec/" in (repo / "aristotle.toml").read_text(
        encoding="utf-8"
    )


async def test_from_looks_for_a_followed_file_from_the_top_once_a_module_is_found_there_too(repo: Path):
    statement = "def holds : Prop :=\n  True"
    files = {
        "Spec/Stmt.lean": f"module\n\npublic import Spec.Setup\n\n{statement}\n",
        "Spec/Setup.lean": "module\n\npublic import Spec.Other\n",
        "Spec/Other.lean": "module\n\npublic import Setup\n",
        "Setup.lean": "module\n",
    }
    asked: list[str] = []

    code = await _from(
        [_proposal("holds", "It holds.", 1, lean_code=statement, filename="Spec/Stmt.lean")], files, asked=asked
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Stmt.lean")
    assert asked == ["Spec/Stmt.lean", "Spec/Setup.lean", "Spec/Other.lean", "Setup.lean"]


async def test_from_reads_the_imports_of_a_followed_file_that_a_module_is_also_rooted_at(repo: Path):
    statement = "def holds : Prop :=\n  True"
    files = {
        "Spec/Stmt.lean": f"module\n\npublic import Spec.Setup\npublic import Setup\n\n{statement}\n",
        "Spec/Setup.lean": "module\n\npublic import Spec.Types\n",
        "Spec/Types.lean": "module\n",
    }

    code = await _from([_proposal("holds", "It holds.", 1, lean_code=statement, filename="Spec/Stmt.lean")], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert "imports Setup from Spec/Setup.lean, which takes Spec/ as the root of the Lean sources" in text
    assert "doesn't hold" not in text


async def test_from_writes_an_sva_property_whose_statement_is_rooted_and_says_why_it_isnt_lean(repo: Path, caplog):
    on_assertion = _proposal(
        "nibble_below_16",
        "The assertion a_no_overflow holds.",
        1,
        lean_code=ROOTED_STATEMENT,
        filename=ROOTED_FILE,
        source_file="rtl/fifo.v",
        source_anchor="a_no_overflow: assert property (@(posedge clk) !(push && full));",
    )

    with caplog.at_level(logging.WARNING, logger="aristotle"):
        code = await _from([on_assertion], ROOTED)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.statement) == (manifest.Kind.SVA, "a_no_overflow")
    assert "; not a lean property, as its Lean statement in Spec/Nibble/Statements.lean imports Nibble.Operations" in (
        repo / "aristotle.toml"
    ).read_text(encoding="utf-8")
    assert "nibble_below_16 isn't written as a lean property" in caplog.text


async def test_from_writes_a_lean_property_for_a_statement_importing_a_library_named_like_a_file_of_its_folder(
    repo: Path,
):
    statement = "def holds : Prop :=\n  True"
    files = {
        "Spec/Stmt.lean": f"module\n\nimport Std\nimport Spec.Std\n\n{statement}\n",
        "Spec/Std.lean": "module\n",
    }
    asked: list[str] = []

    code = await _from(
        [_proposal("holds", "It holds.", 1, lean_code=statement, filename="Spec/Stmt.lean")], files, asked=asked
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Stmt.lean")
    assert asked == ["Spec/Stmt.lean", "Spec/Std.lean"]


async def test_from_writes_prose_for_a_rooted_statement_whose_crate_is_named_like_a_library(repo: Path):
    statement = "def parses : Prop :=\n  True"
    files = {
        "Spec/Cli/Statements/Parse.lean": f"module\n\npublic import Cli.Operations\n\n{statement}\n",
        "Spec/Cli/Operations.lean": "module\n",
    }

    code = await _from(
        [_proposal("parses", "It parses.", 1, lean_code=statement, filename="Spec/Cli/Statements/Parse.lean")], files
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    assert "imports Cli.Operations from Spec/Cli/Operations.lean, which takes Spec/" in (
        repo / "aristotle.toml"
    ).read_text(encoding="utf-8")


async def test_from_writes_a_lean_property_for_a_statement_named_like_the_module_it_imports(repo: Path):
    statement = "def basic_holds : Prop :=\n  True"
    files = {"Spec/Foo/Basic.lean": f"module\n\npublic import Foo.Basic\n\n{statement}\n"}
    asked: list[str] = []

    code = await _from(
        [_proposal("basic_holds", "It holds.", 1, lean_code=statement, filename="Spec/Foo/Basic.lean")],
        files,
        asked=asked,
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.file) == (manifest.Kind.LEAN, "Spec/Foo/Basic.lean")
    assert asked == ["Spec/Foo/Basic.lean"]


async def test_from_writes_a_lean_property_for_a_statement_in_a_folder_importing_an_interface_from_the_top(
    repo: Path,
):
    statement = "def clamp_range : Prop :=\n  True"
    files = {
        "Spec/Clamp/Range.lean": f"module\n\npublic import Clamp.Public\n\n{statement}\n",
        "Clamp/Public.lean": "-- Generated each run from clamp.c.\n",
    }
    asked: list[str] = []

    code = await _from(
        [_proposal("clamp_range", "It clamps.", 1, lean_code=statement, filename="Spec/Clamp/Range.lean")],
        files,
        asked=asked,
    )

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written == manifest.RequestedProperty(
        "clamp_range", manifest.Kind.LEAN, "Fifo.clamp_range", file="Spec/Clamp/Range.lean"
    )
    assert asked == ["Spec/Clamp/Range.lean", "Spec/Clamp/Public.lean"]
    assert not (repo / "Clamp").exists()


@pytest.mark.parametrize(
    ("filename", "where"), [("Spec/Property.lean", " in Spec/Property.lean"), ("", "")], ids=["unpublished", "no-file"]
)
async def test_from_says_why_it_left_out_a_description_that_reports_a_build_error(
    repo: Path, filename: str, where: str
):
    unbuilt = _stating(
        status=DeclarationStatus.IN_PROGRESS, description="Doesn't build: unknown identifier 'count'", filename=filename
    )

    code = await _from([unbuilt], {})

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert (written.kind, written.statement) == (manifest.Kind.NATURAL_LANGUAGE, "Fifo.no_overflow")
    text = (repo / "aristotle.toml").read_text(encoding="utf-8")
    assert f"; Aristotle reports its Lean statement{where} doesn't build: unknown identifier 'count'\n" in text
    assert "not a lean property" not in text


async def test_from_writes_a_lean_property_whose_description_only_starts_like_a_build_error(repo: Path):
    stated = _stating(status=DeclarationStatus.IN_PROGRESS, description="Doesn't build a new entry when full.")

    code = await _from([stated])

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.LEAN


async def test_from_without_a_lean_property_has_the_manifest_checked_before_it_is_staged(repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_stating(lean_code=None)])

    assert code == EXIT_SUCCESS
    assert (
        "Review them and edit the file as you see fit, then check it without starting a run:\n"
        "  aristotle ci --dry-run\n"
        "and commit it:\n"
        "  git add -- aristotle.toml\n"
        f"  {_line('git', 'commit', '-m', 'Add aristotle.toml')}\n"
    ) in caplog.text


async def test_from_names_the_manifest_to_edit_once_it_saved_statements(repo: Path, caplog):
    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_stating()])

    assert code == EXIT_SUCCESS
    assert "Review the properties and edit aristotle.toml as you see fit, then stage it with the files of its" in (
        caplog.text
    )


async def test_from_says_which_statement_files_it_saved_and_which_were_there(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Setup.lean").write_text(PUBLISHED["Spec/Setup.lean"])

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_stating()])

    assert code == EXIT_SUCCESS
    assert (
        "Saved the files of its Lean statements from the run: Spec/Property.lean. Already there as published: "
        "Spec/Setup.lean." in caplog.text
    )


async def test_from_names_every_statement_file_that_differs(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_text("-- Mine.\n")
    (repo / "Spec" / "Setup.lean").write_text("-- Also mine.\n")

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_stating()])

    assert code == EXIT_USAGE_ERROR
    assert caplog.messages[-1].startswith(
        f"{Path('Spec', 'Property.lean')}, {Path('Spec', 'Setup.lean')} already exist, and differ from the files "
        "Aristotle published there, so nothing was written. To replace them:"
    )


async def test_from_a_subfolder_names_the_statement_files_from_the_manifests_folder(repo: Path, caplog):
    (repo / "hw").mkdir()

    with caplog.at_level(logging.INFO, logger="aristotle"):
        code = await _from([_stating()], argv=("--directory", "hw"))

    assert code == EXIT_SUCCESS
    assert (repo / "hw" / "Spec" / "Property.lean").exists()
    assert "git -C hw add -- aristotle.toml Spec/Property.lean Spec/Setup.lean" in caplog.text


async def test_a_save_that_fails_names_the_file(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Setup.lean").mkdir()

    with caplog.at_level(logging.ERROR, logger="aristotle"):
        code = await _from([_stating()])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert caplog.messages[-1].startswith(
        f"Could not save the Lean statements' files, so the manifest was not written: {Path('Spec', 'Setup.lean')}: "
    )


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
async def test_a_replacement_that_fails_names_the_lean_file_not_its_temporary_copy(repo: Path, caplog):
    (repo / "Spec").mkdir()
    (repo / "Spec" / "Property.lean").write_text("-- Mine.\n")
    (repo / "Spec" / "Setup.lean").write_text(PUBLISHED["Spec/Setup.lean"])
    (repo / "Spec").chmod(0o500)
    try:
        with caplog.at_level(logging.ERROR, logger="aristotle"):
            code = await _from([_stating()], argv=("--force",))
    finally:
        (repo / "Spec").chmod(0o755)

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert caplog.messages[-1].startswith(
        "Could not save the Lean statements' files, so the manifest was not written: Spec/Property.lean: "
    )
    assert ".aristotle-" not in caplog.messages[-1]


async def test_from_writes_prose_for_a_statement_in_a_generated_interface(repo: Path):
    files = {
        **PUBLISHED,
        "AristotleHWOut/Public/Fifo.lean": "@[expose] public def no_overflow : Prop :=\n  NoOverflow\n",
    }
    in_interface = _stating(
        filename="AristotleHWOut/Public/Fifo.lean", lean_code="@[expose] public def no_overflow : Prop :=\n  NoOverflow"
    )

    code = await _from([in_interface], files)

    assert code == EXIT_SUCCESS
    [written] = manifest.load(repo / "aristotle.toml").properties
    assert written.kind == manifest.Kind.NATURAL_LANGUAGE
    assert not (repo / "AristotleHWOut").exists()


async def test_from_writes_nothing_when_a_statement_file_cannot_be_saved_to_read(repo: Path, caplog):
    with (
        patch("aristotlelib.cli.ci_setup._published", AsyncMock(side_effect=OSError(28, "No space left on device"))),
        caplog.at_level(logging.ERROR, logger="aristotle"),
    ):
        code = await _from([_stating()])

    assert code == EXIT_INFRASTRUCTURE_ERROR
    assert not (repo / "aristotle.toml").exists()
    assert caplog.messages[-1].startswith(
        f"The files of project {PROJECT_ID}'s Lean statements couldn't be downloaded, so nothing was written: No space "
        "left on device\n"
    )
