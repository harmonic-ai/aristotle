"""Tests for aristotlelib.cli.tasks module."""

import argparse
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from aristotlelib.agent_task import AgentTask, TaskStatus
from aristotlelib.cli.api_action import task_from_reference
from aristotlelib.cli.command.tasks import TasksAction
from aristotlelib.project import Project


async def test_tasks_action_default():
    """Test listing tasks with default parameters."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = TasksAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["project-123"])

    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"

    mock_tasks = [
        AgentTask(
            project_id="project-123",
            agent_task_id="task-1",
            status=TaskStatus.COMPLETE,
            created_at=datetime.now(),
            last_updated_at=datetime.now(),
            percent_complete=100,
            file_name=None,
            description="First task",
            output_summary=None,
        ),
        AgentTask(
            project_id="project-123",
            agent_task_id="task-2",
            status=TaskStatus.IN_PROGRESS,
            created_at=datetime.now(),
            last_updated_at=datetime.now(),
            percent_complete=50,
            file_name=None,
            description="Second task",
            output_summary=None,
        ),
    ]

    mock_project.get_tasks = AsyncMock(return_value=(mock_tasks, None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project) as mock_from_id:
        await action.run_action(args)

    mock_from_id.assert_called_once_with("project-123")
    mock_project.get_tasks.assert_called_once()
    call_args = mock_project.get_tasks.call_args
    assert call_args[1]["limit"] == 10
    assert call_args[1]["pagination_key"] is None


async def test_tasks_action_with_custom_limit():
    """Test listing tasks with custom limit."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = TasksAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["project-123", "--limit", "25"])

    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"
    mock_project.get_tasks = AsyncMock(return_value=([], None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        await action.run_action(args)

    call_args = mock_project.get_tasks.call_args
    assert call_args[1]["limit"] == 25


async def test_tasks_action_with_pagination_key():
    """Test listing tasks with pagination key."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = TasksAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["project-123", "--pagination-key", "next-page-token"])

    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"
    mock_project.get_tasks = AsyncMock(return_value=([], None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        await action.run_action(args)

    call_args = mock_project.get_tasks.call_args
    assert call_args[1]["pagination_key"] == "next-page-token"


async def test_tasks_action_with_empty_results():
    """Test listing tasks when no tasks are found."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = TasksAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["project-empty"])

    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-empty"
    mock_project.get_tasks = AsyncMock(return_value=([], None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        # Should not raise error
        await action.run_action(args)


async def test_tasks_action_with_pagination_key_in_response():
    """Test listing tasks when pagination key is returned."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = TasksAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["project-123"])

    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"

    mock_tasks = [
        AgentTask(
            project_id="project-123",
            agent_task_id="task-1",
            status=TaskStatus.COMPLETE,
            created_at=datetime.now(),
            last_updated_at=datetime.now(),
            percent_complete=100,
            file_name=None,
            description=None,
            output_summary=None,
        ),
    ]

    pagination_key = "next-page-key-12345"
    mock_project.get_tasks = AsyncMock(return_value=(mock_tasks, pagination_key))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        # Should print the pagination key for user to use
        await action.run_action(args)


PROMPT = "Here is the final version:\n\n  Prove that\tthe FIFO never overflows,\n  and that it never underflows.\n"

TASK_IDS = [
    "4d5e6f70-8192-4a3b-8c4d-5e6f708192a3",
    "0a1b2c3d-41f5-4e2a-8c6b-9d0e1f2a3b4c",
    "7e8f9a0b-1c2d-4e3f-8a4b-5c6d7e8f9a0b",
]
"""Task ids apart in their first 8 characters."""

SHARED = [
    "0a1b2c3d-41f5-4e2a-8c6b-9d0e1f2a3b4c",
    "7e8f9a0b-1c2d-4e3f-8a4b-5c6d7e8f9a0b",
    "0a1b2c3d-42a6-4f3b-9d7c-0e1f2a3b4c5d",
]
"""Task ids, the first and last alike in their first 10 characters."""


def _project_listing(tasks: list[AgentTask]) -> Mock:
    """A project of id ``project-123`` whose every listing is ``tasks``."""
    project = Mock(spec=Project, conversation=False)
    project.project_id = "project-123"
    project.get_tasks = AsyncMock(return_value=(tasks, None))
    return project


def _tasks(descriptions: list[str | None], ids: list[str]) -> list[AgentTask]:
    # Created "3 hours ago", which keeps the columns' widths from changing with the date.
    created = datetime.now(timezone.utc) - timedelta(hours=3, minutes=1)
    return [
        AgentTask(
            project_id="project-123",
            agent_task_id=task_id,
            status=TaskStatus.COMPLETE,
            created_at=created,
            last_updated_at=created,
            file_name=None,
            description=description,
            output_summary=None,
        )
        for task_id, description in zip(ids, descriptions)
    ]


async def _table(
    capsys, descriptions: list[str | None], columns: int | None, *argv: str, ids: list[str] = TASK_IDS
) -> list[str]:
    """The lines of the table of tasks with ``descriptions`` and ``ids``, at a terminal ``columns`` wide, or piped for
    None, as `aristotle tasks` with ``argv`` prints it."""
    parser = argparse.ArgumentParser()
    action = TasksAction(parser.add_subparsers())
    action.add_action_arguments()

    with (
        patch("aristotlelib.project.Project.from_id", return_value=_project_listing(_tasks(descriptions, ids))),
        patch("aristotlelib.cli.table.terminal_width", return_value=columns),
    ):
        await action.run_action(action.parser.parse_args(["project-123", *argv]))

    return capsys.readouterr().out.splitlines()


async def test_piped_output_shows_80_characters_of_a_prompt_on_its_row(capsys):
    lines = await _table(capsys, [PROMPT, None], columns=None)

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert [line[name:status].rstrip() for line in lines[2:]] == [
        "Here is the final version: Prove that the FIFO never overflows, and that it n...",
        "-",
    ]
    assert [line[status:] for line in lines[2:]] == ["COMPLETE", "COMPLETE"]


async def test_a_prompt_is_cut_to_80_characters_after_its_control_characters_are_escaped(capsys):
    lines = await _table(capsys, ["\x1b" * 100], columns=None)

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert lines[2][name:status].rstrip() == "\\x1b" * 19 + "\\..."


async def test_a_terminal_shows_no_more_than_80_characters_of_a_prompt(capsys):
    lines = await _table(capsys, ["x" * 500], columns=300)

    assert lines[2].split()[-2] == "x" * 77 + "..."


async def test_a_terminal_cuts_prompts_to_fit_its_width(capsys):
    lines = await _table(capsys, [PROMPT, "Also prove reset"], 100, "--full-ids")

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert [line[name:status].rstrip() for line in lines[2:]] == [
        "Here is the final version: Prove that ...",
        "Also prove reset",
    ]
    assert max(map(len, lines)) == 99


async def test_at_80_columns_the_table_shows_8_characters_of_each_id_and_fits(capsys):
    lines = await _table(capsys, [PROMPT, "Also prove reset", None], columns=80)

    assert [line.split()[0] for line in lines[2:]] == ["4d5e6f70", "0a1b2c3d", "7e8f9a0b"]
    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert [line[name:status].rstrip() for line in lines[2:]] == [
        "Here is the final version: Prove that the FIFO...",
        "Also prove reset",
        "-",
    ]
    assert max(map(len, lines)) == 79


@pytest.mark.parametrize(
    ("columns", "argv", "shown"),
    [
        (80, (), ["4d5e6f70", "0a1b2c3d", "7e8f9a0b"]),
        (None, (), TASK_IDS),
        (80, ("--full-ids",), TASK_IDS),
        (None, ("--full-ids",), TASK_IDS),
    ],
    ids=["terminal", "piped", "terminal --full-ids", "piped --full-ids"],
)
async def test_ids_show_8_characters_at_a_terminal_and_in_full_piped_or_with_full_ids(
    columns: int | None, argv: tuple[str, ...], shown: list[str], capsys
):
    lines = await _table(capsys, [PROMPT, "Also prove reset", None], columns, *argv)

    assert [line.split()[0] for line in lines[2:]] == shown


async def test_ids_alike_in_their_first_8_characters_show_as_many_more_as_tell_them_apart(capsys):
    lines = await _table(capsys, ["one", "two", "three"], 80, ids=SHARED)

    assert [line.split()[0] for line in lines[2:]] == ["0a1b2c3d-41", "7e8f9a0b", "0a1b2c3d-42"]


async def test_each_id_the_table_shows_finds_its_task(api_server, capsys):
    shown = [line.split()[0] for line in (await _table(capsys, ["one", "two", "three"], 80, ids=SHARED))[2:]]
    page = {"agent_tasks": [task.model_dump(mode="json") for task in _tasks(["x"] * 3, SHARED)], "pagination_key": None}
    api_server(*[httpx.Response(200, json=page) for _ in shown])

    assert [(await task_from_reference("project-123", short_id)).agent_task_id for short_id in shown] == SHARED


@pytest.mark.parametrize("argv", [("--json",), ("--json", "--full-ids")], ids=["--json", "with --full-ids"])
async def test_json_keeps_each_id_in_full(argv: tuple[str, ...], capsys):
    lines = await _table(capsys, ["one", "two", "three"], 80, *argv, ids=SHARED)

    assert [record["agent_task_id"] for record in json.loads("\n".join(lines))["tasks"]] == SHARED


@pytest.mark.parametrize("limit", ["0", "101"])
async def test_an_out_of_range_limit_is_refused_before_any_request(limit: str, capsys, resolve_project):
    parser = argparse.ArgumentParser()
    action = TasksAction(parser.add_subparsers())
    action.add_action_arguments()

    with (
        patch("aristotlelib.project.Project.from_id") as request,
        pytest.raises(SystemExit) as exited,
    ):
        action.preflight(action.parser.parse_args(["project-123"] + ["--limit", limit]))

    assert exited.value.code == 2
    assert "--limit must be between 1 and 100" in capsys.readouterr().err
    request.assert_not_called()
    resolve_project.assert_not_awaited()


async def test_json_prints_the_records_and_keeps_the_pagination_key_on_stderr(capsys, caplog):
    parser = argparse.ArgumentParser()
    action = TasksAction(parser.add_subparsers())
    action.add_action_arguments()
    task = AgentTask(
        project_id="project-123",
        agent_task_id="task-1",
        status=TaskStatus.COMPLETE_WITH_ERRORS,
        created_at=datetime(2026, 9, 1, 12, 0),
        last_updated_at=datetime(2026, 9, 1, 13, 0),
        percent_complete=100,
        file_name=None,
        description="Prove it",
        output_summary="Two of three proved.",
    )
    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"
    mock_project.get_tasks = AsyncMock(return_value=([task], "next-page"))

    with (
        patch("aristotlelib.project.Project.from_id", return_value=mock_project),
        caplog.at_level(logging.INFO),
    ):
        await action.run_action(action.parser.parse_args(["project-123", "--json"]))

    page = json.loads(capsys.readouterr().out)
    assert list(page) == ["project_id", "tasks", "pagination_key"]
    assert page["pagination_key"] == "next-page"
    [record] = page["tasks"]
    assert record["agent_task_id"] == "task-1"
    assert record["status"] == "COMPLETE_WITH_ERRORS"
    assert record["output_summary"] == "Two of three proved."
    assert caplog.messages == ["\nPagination key for next page: next-page"]


async def test_the_table_shows_a_run_that_ended_complete_with_errors_as_the_web_app_does(capsys):
    parser = argparse.ArgumentParser()
    action = TasksAction(parser.add_subparsers())
    action.add_action_arguments()
    tasks = [
        AgentTask(
            project_id="project-123",
            agent_task_id=f"task-{number}",
            status=status,
            created_at=datetime(2026, 9, 1, 12, 0),
            last_updated_at=datetime(2026, 9, 1, 13, 0),
            file_name=None,
            description="Prove it",
            output_summary=None,
        )
        for number, status in enumerate([TaskStatus.COMPLETE_WITH_ERRORS, TaskStatus.COMPLETE, TaskStatus.FAILED])
    ]
    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-123"
    mock_project.get_tasks = AsyncMock(return_value=(tasks, None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        await action.run_action(action.parser.parse_args(["project-123"]))

    lines = capsys.readouterr().out.splitlines()
    status_column = lines[0].index("STATUS")
    assert [line[status_column:].rstrip() for line in lines[2:]] == ["REVIEW SUGGESTED", "COMPLETE", "FAILED"]


async def test_json_with_no_tasks_is_an_empty_page(capsys):
    parser = argparse.ArgumentParser()
    action = TasksAction(parser.add_subparsers())
    action.add_action_arguments()
    mock_project = Mock(spec=Project, conversation=False)
    mock_project.project_id = "project-empty"
    mock_project.get_tasks = AsyncMock(return_value=([], None))

    with patch("aristotlelib.project.Project.from_id", return_value=mock_project):
        await action.run_action(action.parser.parse_args(["project-empty", "--json"]))

    assert json.loads(capsys.readouterr().out) == {"project_id": "project-empty", "tasks": [], "pagination_key": None}
