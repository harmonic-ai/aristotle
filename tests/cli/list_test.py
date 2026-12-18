"""Tests for aristotlelib.cli.list module."""

import argparse
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
import pytest

from aristotlelib.agent_task import TaskStatus
from aristotlelib.api_request import AristotleAPIError
from aristotlelib.cli.command.list import ListAction, _Organization
from aristotlelib.cli.controller import main
from aristotlelib.project import Project, ProjectStatus


async def test_list_action_default():
    """Test listing projects with default parameters."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args([])

    mock_projects = [
        Project(
            project_id="proj-1",
            status=ProjectStatus.IDLE,
            created_at=datetime.now(),
            last_updated=datetime.now(),
            description="First project",
            has_input=True,
            has_files=True,
        ),
        Project(
            project_id="proj-2",
            status=ProjectStatus.RUNNING,
            created_at=datetime.now(),
            last_updated=datetime.now(),
            description="Second project",
            has_input=True,
            has_files=False,
        ),
    ]

    with patch(
        "aristotlelib.cli.command.list.Project.list_projects",
        return_value=(mock_projects, None),
    ) as mock_list:
        await action.run_action(args)

    # Verify list_projects was called with default limit
    mock_list.assert_called_once()
    call_args = mock_list.call_args
    assert call_args[1]["limit"] == 10
    assert call_args[1]["pagination_key"] is None


async def test_list_action_with_custom_limit():
    """Test listing projects with custom limit."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["--limit", "25"])

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)) as mock_list:
        await action.run_action(args)

    call_args = mock_list.call_args
    assert call_args[1]["limit"] == 25


async def test_list_action_with_pagination_key():
    """Test listing projects with pagination key."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["--pagination-key", "next-page-token"])

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)) as mock_list:
        await action.run_action(args)

    call_args = mock_list.call_args
    assert call_args[1]["pagination_key"] == "next-page-token"


async def test_list_action_with_single_status_filter():
    """Test listing projects with single status filter."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(["--status", "IDLE"])

    mock_projects = [
        Project(
            project_id="proj-idle",
            status=ProjectStatus.IDLE,
            created_at=datetime.now(),
            last_updated=datetime.now(),
            description=None,
            has_input=True,
            has_files=True,
        ),
    ]

    with patch(
        "aristotlelib.cli.command.list.Project.list_projects",
        return_value=(mock_projects, None),
    ) as mock_list:
        await action.run_action(args)

    call_args = mock_list.call_args
    # Should be a list with one status
    assert call_args[1]["status"] == [ProjectStatus.IDLE]


@pytest.mark.parametrize(
    "argv",
    [["--status", "IDLE", "RUNNING"], ["--status", "IDLE", "--status", "RUNNING"]],
    ids=["one flag", "repeated"],
)
async def test_list_action_with_multiple_status_filters(argv):
    """Test listing projects with multiple status filters."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args(argv)

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)) as mock_list:
        await action.run_action(args)

    call_args = mock_list.call_args
    assert call_args[1]["status"] == [
        ProjectStatus.IDLE,
        ProjectStatus.RUNNING,
    ]


async def test_list_action_with_empty_results():
    """Test listing projects when no projects are found."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args([])

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)):
        # Should not raise error
        await action.run_action(args)


async def test_list_action_with_pagination_key_in_response():
    """Test listing projects when pagination key is returned."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = ListAction(subparsers)
    action.add_action_arguments()

    args = action.parser.parse_args([])

    mock_projects = [
        Project(
            project_id="proj-1",
            status=ProjectStatus.IDLE,
            created_at=datetime.now(),
            last_updated=datetime.now(),
            description=None,
            has_input=True,
            has_files=True,
        ),
    ]

    pagination_key = "next-page-key-12345"

    with patch(
        "aristotlelib.cli.command.list.Project.list_projects",
        return_value=(mock_projects, pagination_key),
    ):
        # Should print the pagination key for user to use
        await action.run_action(args)


@pytest.mark.parametrize("limit", ["0", "101"])
async def test_an_out_of_range_limit_is_refused_before_any_request(limit: str, capsys):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()

    with (
        patch("aristotlelib.cli.command.list.Project.list_projects") as request,
        pytest.raises(SystemExit) as exited,
    ):
        action.preflight(action.parser.parse_args([] + ["--limit", limit]))

    assert exited.value.code == 2
    assert "--limit must be between 1 and 100" in capsys.readouterr().err
    request.assert_not_called()


def _project(project_id: str, status: ProjectStatus) -> Project:
    return Project(
        project_id=project_id,
        status=status,
        created_at=datetime(2026, 9, 1, 12, 0),
        last_updated=datetime(2026, 9, 1, 13, 0),
        description="FIFO overflow",
        has_input=True,
        has_files=False,
    )


async def test_json_prints_the_records_and_keeps_the_pagination_key_on_stderr(capsys, caplog):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()
    projects = [_project("proj-1", ProjectStatus.RUNNING), _project("proj-2", ProjectStatus.IDLE)]

    with (
        patch("aristotlelib.cli.command.list.Project.list_projects", return_value=(projects, "next-page")),
        caplog.at_level(logging.INFO),
    ):
        await action.run_action(action.parser.parse_args(["--json"]))

    page = json.loads(capsys.readouterr().out)
    assert list(page) == ["projects", "pagination_key"]
    assert page["pagination_key"] == "next-page"
    records = page["projects"]
    assert [r["project_id"] for r in records] == ["proj-1", "proj-2"]
    assert records[0] == {
        "project_id": "proj-1",
        "created_at": "2026-09-01T12:00:00+00:00",
        "last_updated": "2026-09-01T13:00:00+00:00",
        "name": "FIFO overflow",
        "status": 1,
        "latest_run_status": None,
        "has_input": True,
        "has_files": False,
        "archived_at": None,
        "visibility": None,
        "owner": None,
        "read_only": False,
        "status_name": "RUNNING",
    }
    # For a person reading stderr, the key is printed there too.
    assert caplog.messages == ["\nPagination key for next page: next-page"]


async def test_json_with_no_projects_is_an_empty_page(capsys, caplog):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()

    with (
        patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)),
        caplog.at_level(logging.INFO),
    ):
        await action.run_action(action.parser.parse_args(["--json"]))

    assert json.loads(capsys.readouterr().out) == {"projects": [], "pagination_key": None}
    assert caplog.messages == []


@pytest.mark.parametrize(("argv", "archived"), [(["--archived"], True), ([], False)], ids=["archived", "default"])
async def test_archived_lists_archived_projects_alone(argv: list[str], archived: bool):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)) as mock_list:
        await action.run_action(action.parser.parse_args(argv))

    assert mock_list.call_args[1]["archived"] is archived


@pytest.mark.parametrize(
    ("argv", "message"), [(["--archived"], "No archived projects found."), ([], "No projects found.")]
)
async def test_an_empty_list_says_which_projects_it_found_none_of(argv: list[str], message: str, caplog):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()

    with (
        patch("aristotlelib.cli.command.list.Project.list_projects", return_value=([], None)),
        caplog.at_level(logging.INFO),
    ):
        await action.run_action(action.parser.parse_args(argv))

    assert caplog.messages == [message]


async def test_the_table_says_how_each_projects_latest_run_stands_or_ended(capsys):
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()
    projects = [
        _project("proj-1", ProjectStatus.IDLE).model_copy(
            update={"latest_run_status": TaskStatus.FAILED, "visibility": "private"}
        ),
        _project("proj-2", ProjectStatus.RUNNING).model_copy(
            update={"latest_run_status": TaskStatus.IN_PROGRESS, "visibility": "public"}
        ),
        _project("proj-3", ProjectStatus.IDLE),
        _project("proj-4", ProjectStatus.IDLE).model_copy(
            update={"latest_run_status": TaskStatus.COMPLETE_WITH_ERRORS}
        ),
    ]

    with patch("aristotlelib.cli.command.list.Project.list_projects", return_value=(projects, None)):
        await action.run_action(action.parser.parse_args([]))

    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["ID", "CREATED", "NAME", "STATUS", "LAST", "RUN", "PUBLIC"]
    status_column, last_run_column = lines[0].index("STATUS"), lines[0].index("LAST RUN")
    public_column = lines[0].index("PUBLIC")
    # An idle project doesn't say whether its run passed; LAST RUN does.
    assert [
        (line[status_column:last_run_column].rstrip(), line[last_run_column:public_column].rstrip())
        for line in lines[2:]
    ] == [
        ("IDLE", "FAILED"),
        ("RUNNING", "IN_PROGRESS"),
        ("IDLE", "-"),
        ("IDLE", "REVIEW SUGGESTED"),
    ]
    # Only a project `share` made public says so, and one Aristotle doesn't say of isn't shown as private.
    assert [line[public_column:].rstrip() for line in lines[2:]] == ["-", "yes", "?", "?"]
    assert max(map(len, lines)) <= 120


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ({"latest_run_status": "COMPLETE_WITH_ERRORS"}, "COMPLETE_WITH_ERRORS"),
        ({"latest_run_status": None}, None),
        ({}, None),
    ],
    ids=["named", "no run yet", "older server"],
)
def test_a_project_carries_its_latest_runs_status_as_the_api_names_it(sent, expected):
    record = _project("proj-1", ProjectStatus.IDLE).model_dump(mode="json")
    record.pop("latest_run_status")

    project = Project.model_validate({**record, **sent})

    assert project.model_dump(mode="json")["latest_run_status"] == expected


def test_a_run_status_this_version_does_not_know_reads_as_unknown_without_a_warning(caplog):
    """Such as the NOT_STARTED of a run whose upload never finished, which every listing would otherwise warn about."""
    record = _project("proj-1", ProjectStatus.RUNNING).model_dump(mode="json")

    with caplog.at_level(logging.WARNING):
        project = Project.model_validate({**record, "latest_run_status": "NOT_STARTED"})

    assert project.latest_run_status == TaskStatus.UNKNOWN
    assert caplog.records == []


CI_RUNS = [
    "acme-hw/fifo-controller: ci @ fix/overflow-guard 9be41d0",
    "acme-hw/fifo-controller: ci @ main 3f2a9c1",
]

IDS = [
    "5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e2f",
    "9be41d07-6c2a-4f3e-b5d6-1a8c7e9f2b40",
    "c3f1e8a2-5d4b-4a6c-9e0f-7b2d8c1a3e65",
]
"""Project ids apart in their first 8 characters."""


async def _table(capsys, names: list[str | None], columns: int | None, *argv: str, ids: list[str] = IDS) -> list[str]:
    """The lines of the table of projects named ``names``, with ``ids``, at a terminal ``columns`` wide, or piped for
    None, as `aristotle list` with ``argv`` prints it."""
    parser = argparse.ArgumentParser()
    action = ListAction(parser.add_subparsers())
    action.add_action_arguments()
    # Created "3 hours ago", which keeps the columns' widths from changing with the date.
    created = datetime.now(timezone.utc) - timedelta(hours=3, minutes=1)
    projects = [
        _project(project_id, ProjectStatus.IDLE).model_copy(update={"description": name, "created_at": created})
        for project_id, name in zip(ids, names)
    ]

    with (
        patch("aristotlelib.cli.command.list.Project.list_projects", return_value=(projects, None)),
        patch("aristotlelib.cli.table.terminal_width", return_value=columns),
    ):
        await action.run_action(action.parser.parse_args(list(argv)))

    return capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("columns", [None, 200], ids=["piped", "terminal"])
async def test_a_name_over_several_lines_stays_on_its_row(columns: int | None, capsys):
    lines = await _table(capsys, ["Here is the final version:\n\n  Prove that\tthe FIFO never overflows.\n"], columns)

    [row] = lines[2:]
    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert row[name:status] == "Here is the final version: Prove that the FIFO never overflows. "
    assert row[status:].split() == ["IDLE", "-", "?"]


async def test_piped_output_prints_every_name_in_full(capsys):
    lines = await _table(capsys, [*CI_RUNS, None], columns=None)

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert [line[name:status].rstrip() for line in lines[2:]] == [*CI_RUNS, "-"]
    assert all(line[status:].startswith("IDLE") for line in lines[2:])


async def test_a_terminal_sizes_the_name_column_to_its_width(capsys):
    lines = await _table(capsys, [*CI_RUNS, "counter saturation"], 110, "--full-ids")

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    names = [line[name:status].rstrip() for line in lines[2:]]
    assert names == [
        "acme-hw/fifo-controller: ci @ fix/...",
        "acme-hw/fifo-controller: ci @ main...",
        "counter saturation",
    ]
    assert max(map(len, lines)) == 109


@pytest.mark.parametrize(
    ("columns", "shown"),
    [(89, "acme-hw/fifo-..."), (88, "acme-hw/fifo-controller: ci...")],
    ids=["fits with 16 characters", "can't fit, so 30 and wrap"],
)
async def test_names_keep_16_characters_to_fit_the_terminal_and_30_where_it_cant(columns: int, shown: str, capsys):
    lines = await _table(capsys, CI_RUNS, columns, "--full-ids")

    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    assert [line[name:status].rstrip() for line in lines[2:]] == [shown] * 2


async def test_at_80_columns_the_table_shows_8_characters_of_each_id_and_fits(capsys):
    lines = await _table(capsys, [*CI_RUNS, "counter saturation"], columns=80)

    assert [line.split()[0] for line in lines[2:]] == ["5f0c1d2e", "9be41d07", "c3f1e8a2"]
    name, status = lines[0].index("NAME"), lines[0].index("STATUS")
    names = [line[name:status].rstrip() for line in lines[2:]]
    assert names == ["acme-hw/fifo-controller: ci @ fi...", "acme-hw/fifo-controller: ci @ ma...", "counter saturation"]
    assert max(map(len, lines)) == 79


@pytest.mark.parametrize(
    ("columns", "argv", "shown"),
    [
        (80, (), ["5f0c1d2e", "9be41d07", "c3f1e8a2"]),
        (None, (), IDS),
        (80, ("--full-ids",), IDS),
        (None, ("--full-ids",), IDS),
        (80, ("--archived",), IDS),
    ],
    ids=["terminal", "piped", "terminal --full-ids", "piped --full-ids", "terminal --archived"],
)
async def test_ids_show_8_characters_at_a_terminal_and_in_full_piped_with_full_ids_or_archived(
    columns: int | None, argv: tuple[str, ...], shown: list[str], capsys
):
    lines = await _table(capsys, [*CI_RUNS, "counter saturation"], columns, *argv)

    assert [line.split()[0] for line in lines[2:]] == shown


SHARED = ["2fa30605-6b1e-4c9d-8a7f-3e5d1c0b9a82", "2fa30605-6b2f-4d0e-9b8a-4f6e2d1c0b93"]
"""Two project ids alike in their first 11 characters."""


async def test_ids_alike_in_their_first_8_characters_show_as_many_more_as_tell_them_apart(capsys):
    lines = await _table(capsys, ["one", "two", "three"], 80, ids=[SHARED[0], IDS[1], SHARED[1]])

    assert [line.split()[0] for line in lines[2:]] == ["2fa30605-6b1", "9be41d07", "2fa30605-6b2"]


@pytest.mark.usefixtures("project_lookup")
async def test_each_id_the_table_shows_finds_its_project(api_server, capsys):
    ids = [SHARED[0], IDS[1], SHARED[1]]
    shown = [line.split()[0] for line in (await _table(capsys, ["one", "two", "three"], 80, ids=ids))[2:]]
    page = {"projects": [_project(project_id, ProjectStatus.IDLE).model_dump(mode="json") for project_id in ids]}
    api_server(*[httpx.Response(200, json={**page, "pagination_key": None}) for _ in shown])

    assert [await Project.resolve_id(short_id) for short_id in shown] == ids


@pytest.mark.parametrize("argv", [("--json",), ("--json", "--full-ids")], ids=["--json", "with --full-ids"])
async def test_json_keeps_each_id_in_full(argv: tuple[str, ...], capsys):
    ids = [SHARED[0], IDS[1], SHARED[1]]
    lines = await _table(capsys, ["one", "two", "three"], 80, *argv, ids=ids)

    assert [record["project_id"] for record in json.loads("\n".join(lines))["projects"]] == ids


SHARING = _Organization(organization_type=2, projects_shared=True)
"""An organization whose members share projects."""


def _owned(
    project_id: str,
    owner: str | None,
    read_only: bool = True,
    name: str = "counter saturation",
    age: int = 1,
    conversation: bool = False,
) -> Project:
    """A project of the organization's, someone else's unless not ``read_only``, as its list gives it, ``owner`` named
    by their display name, made 3 hours and ``age`` minutes ago."""
    created = datetime.now(timezone.utc) - timedelta(hours=3, minutes=age)
    record = _project(project_id, ProjectStatus.IDLE).model_dump(mode="json")
    named = None if owner is None else {"display_name": owner, "initials": None, "picture": None}
    record |= {"description": name, "created_at": created.isoformat(), "owner": named, "read_only": read_only}
    return Project.model_validate({**record, "conversation": conversation})


async def _listed(
    capsys, projects: list[Project], *argv: str, organization: _Organization = SHARING, columns: int | None = None
) -> tuple[int | None, list[str], AsyncMock]:
    """What `aristotle list` with ``argv`` returns and prints of ``projects`` for a key of ``organization``, at a
    terminal ``columns`` wide or piped for None, and the mock of the list it asked for."""
    action = ListAction(argparse.ArgumentParser().add_subparsers())
    action.add_action_arguments()
    listing = AsyncMock(return_value=(projects, None))
    with (
        patch("aristotlelib.cli.command.list._organization", AsyncMock(return_value=organization)),
        patch("aristotlelib.cli.command.list.Project.list_projects", listing),
        patch("aristotlelib.cli.table.terminal_width", return_value=columns),
    ):
        code = await action.run_action(action.parser.parse_args(list(argv)))
    return code, capsys.readouterr().out.splitlines(), listing


async def test_organization_lists_the_organizations_projects_with_you_or_each_ones_owner(capsys):
    projects = [
        _owned(IDS[0], "Jo Example", read_only=False, age=1),
        _owned(IDS[1], "Ada Lovelace", age=2),
        _owned(IDS[2], None, age=3),
        _owned(SHARED[0], None, read_only=False, age=4, conversation=True),
    ]

    code, lines, listing = await _listed(capsys, projects, "--organization")

    assert code is None
    assert lines[0].split() == ["ID", "CREATED", "OWNER", "NAME", "STATUS", "LAST", "RUN", "PUBLIC"]
    owner, name = lines[0].index("OWNER"), lines[0].index("NAME")
    # A conversation project of the caller's, which its own list gives with no owner, is theirs too.
    assert [line[owner:name].rstrip() for line in lines[2:]] == ["you", "Ada Lovelace", "-", "you"]
    assert listing.await_args.kwargs["organization"] is True


async def test_without_organization_the_table_has_no_owner_column(capsys):
    _, lines, listing = await _listed(capsys, [_owned(IDS[0], "Jo Example", read_only=False)])

    assert "OWNER" not in lines[0]
    assert listing.await_args.kwargs["organization"] is False


async def test_at_a_terminal_ids_show_in_full_and_a_long_owner_is_cut_to_fit(capsys):
    """Other commands take a teammate's project only by its full id."""
    email = "a.very.long.name@example-organization.com"

    _, lines, _ = await _listed(capsys, [_owned(IDS[1], email)], "--organization", columns=110)

    owner, name = lines[0].index("OWNER"), lines[0].index("NAME")
    [row] = lines[2:]
    assert row.split()[0] == IDS[1]
    shown = row[owner:name].rstrip()
    assert shown.endswith("...") and email.startswith(shown[:-3])
    assert max(map(len, lines)) <= 109


async def test_at_80_columns_ids_stay_whole_and_the_owner_and_name_take_30_characters_and_wrap(capsys):
    email = "a.very.long.name@example-organization.com"

    _, lines, _ = await _listed(capsys, [_owned(IDS[1], email, name=CI_RUNS[0])], "--organization", columns=80)

    owner, name, status = (lines[0].index(header) for header in ("OWNER", "NAME", "STATUS"))
    [row] = lines[2:]
    assert row.split()[0] == IDS[1]
    assert (row[owner:name].rstrip(), row[name:status].rstrip()) == (email[:27] + "...", CI_RUNS[0][:27] + "...")


async def test_organization_json_gives_whose_each_project_is(capsys):
    projects = [_owned(IDS[0], "Jo Example", read_only=False, age=1), _owned(IDS[1], "Ada Lovelace", age=2)]

    _, lines, _ = await _listed(capsys, projects, "--organization", "--json")

    records = json.loads("\n".join(lines))["projects"]
    # The caller's own names no owner, so their name stays out of the JSON.
    assert [(record["project_id"], record["owner"], record["read_only"]) for record in records] == [
        (IDS[0], None, False),
        (IDS[1], "Ada Lovelace", True),
    ]


@pytest.mark.parametrize("argv", [(), ("--json",)], ids=["table", "--json"])
@pytest.mark.parametrize(
    ("organization", "says"),
    [
        (
            _Organization(organization_type=2, projects_shared=False),
            "Your organization doesn't share projects between its members, so you can see only your own. List them "
            "with:\n  aristotle list",
        ),
        (
            _Organization(organization_type=1, projects_shared=False),
            "This key is for your personal organization, which has no other members. List your own projects with:\n"
            "  aristotle list",
        ),
    ],
    ids=["organization", "personal"],
)
async def test_an_organization_that_shares_no_projects_says_so_and_lists_none(organization, says, argv, capsys, caplog):
    code, lines, listing = await _listed(
        capsys, [_owned(IDS[0], "Jo Example")], "--organization", *argv, organization=organization
    )

    assert code == 4
    assert lines == []
    assert caplog.messages == [says]
    listing.assert_not_awaited()


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        ((), "No projects found in your organization."),
        (("--archived",), "No archived projects found in your organization."),
    ],
    ids=["projects", "archived"],
)
async def test_an_empty_organization_list_says_whose_projects_it_found_none_of(argv, message, capsys, caplog):
    caplog.set_level(logging.INFO)

    code, lines, _ = await _listed(capsys, [], "--organization", *argv)

    assert (code, lines) == (None, [])
    assert caplog.messages == [message]


DOESNT_SAY = (
    "Aristotle doesn't say whether your organization shares projects between its members. List your own with:\n"
    "  aristotle list"
)


async def test_an_organization_aristotle_says_nothing_of_sharing_lists_none(capsys, caplog):
    code, lines, listing = await _listed(capsys, [], "--organization", organization=_Organization(organization_type=2))

    assert (code, lines, caplog.messages) == (4, [], [DOESNT_SAY])
    listing.assert_not_awaited()


async def test_a_server_with_no_answer_about_the_organization_lists_none(capsys, caplog):
    action = ListAction(argparse.ArgumentParser().add_subparsers())
    action.add_action_arguments()
    no_answer = AristotleAPIError("API request failed with status 404: Not Found", 404)

    with (
        patch("aristotlelib.cli.command.list._organization", AsyncMock(side_effect=no_answer)),
        patch("aristotlelib.cli.command.list.Project.list_projects") as listing,
    ):
        assert await action.run_action(action.parser.parse_args(["--organization"])) == 4

    assert caplog.messages == [DOESNT_SAY]
    assert capsys.readouterr().out == ""
    listing.assert_not_called()


async def test_an_organization_that_cant_be_read_fails_the_listing(capsys):
    action = ListAction(argparse.ArgumentParser().add_subparsers())
    action.add_action_arguments()
    unavailable = AristotleAPIError("API request failed with status 503", 503)

    with (
        patch("aristotlelib.cli.command.list._organization", AsyncMock(side_effect=unavailable)),
        patch("aristotlelib.cli.command.list.Project.list_projects") as listing,
        pytest.raises(AristotleAPIError),
    ):
        await action.run_action(action.parser.parse_args(["--organization"]))

    listing.assert_not_called()
    assert capsys.readouterr().out == ""


def test_org_asks_aristotle_for_the_organizations_projects(api_server, capsys):
    organization = {"organization_id": "org-1", "name": "Acme", "organization_type": 2, "role": 2}
    teammates = {
        **_owned(IDS[1], None).model_dump(mode="json"),
        "owner": {"display_name": "Ada Lovelace", "initials": "AL", "picture": None},
        "read_only": True,
    }
    sent = api_server(
        httpx.Response(200, json={**organization, "projects_shared": True}),
        httpx.Response(200, json={"projects": [teammates], "pagination_key": None}),
    )

    with patch("sys.argv", ["aristotle", "list", "--organization", "--json"]):
        assert main() == 0

    assert [request.url.path for request in sent] == ["/api/v3/organization", "/api/v3/project"]
    assert parse_qs(sent[1].url.query.decode()) == {"limit": ["10"], "scope": ["organization"]}
    [record] = json.loads(capsys.readouterr().out)["projects"]
    assert (record["project_id"], record["owner"]) == (IDS[1], "Ada Lovelace")


@pytest.mark.parametrize(
    ("refusal", "says"),
    [
        (httpx.Response(403, json={"detail": "You are not a member of this organization"}), "doesn't have access"),
        (httpx.Response(404, text="<title>Denied by proxy</title>", headers={"content-type": "text/html"}), "proxy"),
    ],
    ids=["not a member", "a proxy's page"],
)
def test_a_refusal_of_the_organizations_read_other_than_aristotles_404_is_shown_as_it_is(
    refusal, says, api_server, capsys, caplog
):
    sent = api_server(refusal)

    with patch("sys.argv", ["aristotle", "list", "--organization"]):
        assert main() == 4

    assert len(sent) == 1
    assert says in caplog.text
    assert "doesn't say" not in caplog.text
    assert capsys.readouterr().out == ""


async def test_an_unshared_organizations_archived_projects_point_to_your_own_archived_ones(capsys, caplog):
    personal = _Organization(organization_type=1, projects_shared=False)

    code, lines, _ = await _listed(capsys, [], "--organization", "--archived", organization=personal)

    assert (code, lines) == (4, [])
    assert caplog.messages == [
        "This key is for your personal organization, which has no other members. List your own projects with:\n"
        "  aristotle list --archived"
    ]
