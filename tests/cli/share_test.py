"""Tests for aristotlelib.cli.command.share."""

import argparse
import json
import logging
from datetime import datetime
from typing import Literal
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from aristotlelib import api_request
from aristotlelib.api_request import AristotleAPIError, _IntermediaryError
from aristotlelib.cli.command.share import ShareAction, UnshareAction
from aristotlelib.cli.controller import main
from aristotlelib.project import Project, ProjectStatus, project_web_url

PROJECT_ID = "3f1002f7-0b6c-4c1e-9d8e-2a4b5c6d7e8f"
SET_VISIBILITY_BY_ID = "aristotlelib.cli.command.share.Project.set_visibility_by_id"


def _action(cls: type[ShareAction] | type[UnshareAction]) -> ShareAction | UnshareAction:
    parser = argparse.ArgumentParser()
    action = cls(parser.add_subparsers())
    action.add_action_arguments()
    return action


def _project(visibility: Literal["public", "private"] | None, description: str | None = "SQLite bitvec.c") -> Project:
    return Project(
        project_id=PROJECT_ID,
        status=ProjectStatus.RUNNING,
        created_at=datetime(2026, 12, 12),
        last_updated=datetime(2026, 12, 12, 11, 42),
        description=description,
        has_input=True,
        has_files=True,
        visibility=visibility,
    )


async def test_share_makes_the_project_public_and_gives_its_link(caplog, capsys):
    action = _action(ShareAction)

    with (
        patch(SET_VISIBILITY_BY_ID, AsyncMock(return_value=_project("public"))) as share,
        caplog.at_level(logging.INFO),
    ):
        assert await action.run_action(action.parser.parse_args([PROJECT_ID])) is None

    share.assert_awaited_once_with(PROJECT_ID, "public")
    assert caplog.messages == [
        f'"SQLite bitvec.c" is public. Anyone with this link can view and download it:\n{project_web_url(PROJECT_ID)}'
    ]
    assert capsys.readouterr().out == ""


async def test_unshare_makes_the_project_private_and_names_it_by_id_without_a_name(caplog):
    action = _action(UnshareAction)

    with (
        patch(SET_VISIBILITY_BY_ID, AsyncMock(return_value=_project("private", description=None))) as unshare,
        caplog.at_level(logging.INFO),
    ):
        assert await action.run_action(action.parser.parse_args([PROJECT_ID])) is None

    unshare.assert_awaited_once_with(PROJECT_ID, "private")
    assert caplog.messages == [
        f"Project {PROJECT_ID} is private. Only you, and your organization if it shares projects, can open it."
    ]


async def test_share_looks_a_name_up_among_your_projects(resolve_project):
    action = _action(ShareAction)
    resolve_project.side_effect = lambda reference, archived=False: (PROJECT_ID, None)

    with patch(SET_VISIBILITY_BY_ID, AsyncMock(return_value=_project("public"))) as share:
        await action.run_action(action.parser.parse_args(["bitvec"]))

    resolve_project.assert_awaited_once_with("bitvec", archived=False)
    share.assert_awaited_once_with(PROJECT_ID, "public")


async def test_share_json_prints_the_project_with_its_visibility(capsys):
    action = _action(ShareAction)

    with patch(SET_VISIBILITY_BY_ID, AsyncMock(return_value=_project("public"))):
        await action.run_action(action.parser.parse_args([PROJECT_ID, "--json"]))

    project = json.loads(capsys.readouterr().out)
    assert (project["project_id"], project["visibility"]) == (PROJECT_ID, "public")


NOT_FOUND = AristotleAPIError("API request failed with status 404: Project not found", status_code=404)


@pytest.mark.parametrize(("cls", "verb"), [(ShareAction, "share"), (UnshareAction, "unshare")])
async def test_a_project_aristotle_cant_find_exits_4(cls, verb, caplog, capsys):
    action = _action(cls)

    with (
        patch(SET_VISIBILITY_BY_ID, AsyncMock(side_effect=NOT_FOUND)),
        patch.object(Project, "from_id", AsyncMock(side_effect=NOT_FOUND)),
    ):
        assert await action.run_action(action.parser.parse_args([PROJECT_ID, "--json"])) == 4

    assert caplog.messages == [f"Project {PROJECT_ID} not found, or not yours to {verb}."]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("cls", "verb"), [(ShareAction, "share"), (UnshareAction, "unshare")])
async def test_a_teammates_project_says_whose_it_is_and_exits_4(cls, verb, caplog):
    teammates = _project("private").model_copy(update={"read_only": True, "owner_initials": "AL"})
    action = _action(cls)

    with (
        patch(SET_VISIBILITY_BY_ID, AsyncMock(side_effect=NOT_FOUND)),
        patch.object(Project, "from_id", AsyncMock(return_value=teammates)) as from_id,
    ):
        assert await action.run_action(action.parser.parse_args([PROJECT_ID])) == 4

    assert caplog.messages == [
        f"You can read project {PROJECT_ID} (AL's), but only its owner can {verb} it, with a key from its organization."
    ]
    from_id.assert_awaited_once_with(PROJECT_ID)


async def test_a_404_from_something_other_than_aristotle_is_raised_again():
    action = _action(ShareAction)
    proxy = _IntermediaryError("API request failed with status 404: Not Found", status_code=404)

    with patch(SET_VISIBILITY_BY_ID, AsyncMock(side_effect=proxy)), pytest.raises(_IntermediaryError):
        await action.run_action(action.parser.parse_args([PROJECT_ID]))


async def test_share_warns_and_succeeds_where_the_reply_doesnt_say_whether_the_project_is_public(caplog, capsys):
    action = _action(ShareAction)

    with patch(SET_VISIBILITY_BY_ID, AsyncMock(return_value=_project(None))):
        assert await action.run_action(action.parser.parse_args([PROJECT_ID, "--json"])) is None

    assert caplog.messages == [
        'Aristotle took the request to make "SQLite bitvec.c" public, but its answer doesn\'t say that it is. '
        f"Its page shows whether it is: https://aristotle.harmonic.fun/projects/{PROJECT_ID}"
    ]
    assert json.loads(capsys.readouterr().out)["visibility"] is None


@pytest.mark.parametrize(
    ("command", "sharing_enabled", "asked", "replied"),
    [("unshare", 2, "private", "public"), ("share", 1, "public", "private")],
)
def test_a_reply_that_says_the_project_is_the_other_visibility_exits_4_with_nothing_on_stdout(
    command, sharing_enabled, asked, replied, api_server, caplog, capsys
):
    answer = {**_project(None).model_dump(mode="json"), "sharing_enabled": sharing_enabled}
    answer.pop("visibility")
    api_server(httpx.Response(200, json=answer))

    with patch("sys.argv", ["aristotle", command, PROJECT_ID, "--json"]), caplog.at_level(logging.INFO):
        assert main() == 4

    assert caplog.messages == [f"Aristotle's answer says \"SQLite bitvec.c\" is {replied}, so it wasn't made {asked}."]
    assert capsys.readouterr().out == ""


async def test_share_leaves_other_api_errors_to_the_generic_handler():
    action = _action(ShareAction)
    server_error = AristotleAPIError("API request failed with status 500", status_code=500)

    with patch(SET_VISIBILITY_BY_ID, AsyncMock(side_effect=server_error)), pytest.raises(AristotleAPIError):
        await action.run_action(action.parser.parse_args([PROJECT_ID]))


@pytest.mark.parametrize(
    ("command", "sharing_enabled", "visibility"), [("share", 2, "public"), ("unshare", 1, "private")]
)
def test_share_and_unshare_send_the_sharing_setting_and_read_it_back(
    command, sharing_enabled, visibility, api_server, caplog, capsys
):
    answer = {**_project(None).model_dump(mode="json"), "sharing_enabled": sharing_enabled}
    answer.pop("visibility")
    sent = api_server(httpx.Response(200, json=answer))

    with patch("sys.argv", ["aristotle", command, PROJECT_ID, "--json"]), caplog.at_level(logging.INFO):
        assert main() == 0

    (request,) = sent
    assert (request.method, request.url.path) == ("POST", f"/api/v{api_request.API_VERSION}/project/{PROJECT_ID}/share")
    assert json.loads(request.content) == {"sharing_enabled": sharing_enabled}
    assert any(message.startswith(f'"SQLite bitvec.c" is {visibility}.') for message in caplog.messages)
    # Read back from the reply's sharing_enabled, which the message alone wouldn't show.
    assert json.loads(capsys.readouterr().out)["visibility"] == visibility
