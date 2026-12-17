"""Tests for how aristotlelib.cli.api_action.APIAction.run reports API errors and picks exit codes."""

import argparse
import asyncio
import errno
import gc
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import httpx
import pytest

from aristotlelib import api_request, local_file_utils
from aristotlelib.agent_task import AgentTask, TaskStatus
from aristotlelib.api_request import AristotleAPIError, AristotleNotFoundError
from aristotlelib.ci import scope
from aristotlelib.cli import controller
from aristotlelib.cli.api_action import (
    AmbiguousTaskError,
    APIAction,
    _missing_key_message,
    _run_loop,
    add_prompt_arguments,
    ci_setup_hint,
    download_hint,
    fetch_tasks,
    interrupts_land_at_waits,
    log_next_steps,
    not_yours,
    read_prompt,
    refused_change,
    resume_commands,
    resume_hint,
    task_exit_code,
    task_from_reference,
)
from aristotlelib.cli.command.cancel import CancelAction
from aristotlelib.cli.command.continue_ import ContinueAction
from aristotlelib.cli.command.download import DownloadAction
from aristotlelib.cli.command.list import ListAction
from aristotlelib.cli.command.questions import QuestionsAction
from aristotlelib.cli.command.review import ReviewAction
from aristotlelib.cli.command.show import ShowAction
from aristotlelib.cli.command.submit import SubmitAction
from aristotlelib.cli.command.tasks import TasksAction
from aristotlelib.cli.login_flow import LoginError
from aristotlelib.declaration import DeclarationStatus
from aristotlelib.exit_codes import EXIT_INFRASTRUCTURE_ERROR
from aristotlelib.project import Project, ProjectStatus, lookup_at_terminal
from aristotlelib.shell import program_word, shell_commands, shell_hint
from tests.ci.conftest import git, make_declaration
from tests.cli.conftest import ci_setup_line
from tests.conftest import (
    FAKE_KEY,
    PADDED_KEYS,
    REFUSED_KEYS,
    cancel_from_the_loop,
    give_key,
    patched_client,
    shown_key_runs,
)


@pytest.fixture(autouse=True)
def api_key(monkeypatch):
    monkeypatch.setattr(api_request, "API_KEY", "test-key")


@pytest.fixture
def stderr_off_a_terminal():
    """Left as it is here, where the lookups' tests make stderr a terminal or not through its isatty."""


@pytest.fixture(autouse=True)
def no_aristotle_settings(monkeypatch):
    """Run as if no ARISTOTLE_* setting were exported: commands read them as defaults when their parser is built."""
    for name in [name for name in os.environ if name.startswith("ARISTOTLE_")]:
        monkeypatch.delenv(name)


UNKNOWN = "3f1002f7-0000-4000-8000-0000000000aa"


def _client_answering(status_code: int) -> AsyncMock:
    """A request client whose every GET fails with this status."""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=AristotleAPIError("Forbidden", status_code=status_code))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


def _top_level() -> argparse.Namespace:
    """What main()'s parser sets before a subcommand parses: its own --api-key, unset."""
    return argparse.Namespace(api_key=None)


def _run(action_cls, argv: list[str], client: AsyncMock):
    parser = argparse.ArgumentParser()
    action = action_cls(parser.add_subparsers())
    action.add_arguments()
    with patched_client(client):
        return action.run(action.parser.parse_args(argv, _top_level()))


@pytest.mark.parametrize(
    ("action_cls", "argv", "message", "requested"),
    [
        (ShowAction, ["p-1"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (ShowAction, ["p-1", "--task", "t-1"], "Task t-1 not found or not accessible.", ["/task/t-1"]),
        (TasksAction, ["p-1"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (DownloadAction, ["p-1"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (ContinueAction, ["p-1", "Prove it"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (CancelAction, ["--project-id", "p-1"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (CancelAction, ["--task-id", "t-1"], "Task t-1 not found or not accessible.", ["/task/t-1"]),
        (
            CancelAction,
            [UNKNOWN],
            f"Project or task {UNKNOWN} not found or not accessible.",
            [f"/project/{UNKNOWN}", f"/task/{UNKNOWN}"],
        ),
        (CancelAction, ["x-1"], "Project x-1 not found or not accessible.", ["/project/x-1"]),
        (ShowAction, ["p-1", "--task", ""], "Task '' not found or not accessible.", []),
        (CancelAction, ["--project-id", ""], "Project '' not found or not accessible.", []),
        (CancelAction, ["--task-id", ""], "Task '' not found or not accessible.", []),
        (QuestionsAction, ["p-1"], "Project p-1 not found or not accessible.", ["/project/p-1"]),
        (QuestionsAction, ["p-1", "--task", ""], "Task '' not found or not accessible.", []),
    ],
    ids=[
        "show",
        "show --task",
        "tasks",
        "download",
        "continue",
        "cancel --project-id",
        "cancel --task-id",
        "cancel",
        "cancel with a project reference",
        "show --task ''",
        "cancel --project-id ''",
        "cancel --task-id ''",
        "questions",
        "questions --task ''",
    ],
)
def test_a_missing_id_is_one_error_line_and_exit_status_4(action_cls, argv, message, requested, caplog, capsys):
    client = _client_answering(403)

    assert _run(action_cls, argv, client) == 4

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.ERROR, message)]
    assert capsys.readouterr().out == ""
    assert [c.args[0] for c in client.get.await_args_list] == requested
    client.post.assert_not_awaited()


@pytest.mark.usefixtures("project_lookup")
def test_a_malformed_project_id_is_looked_up_as_a_name_and_reported_as_missing(caplog):
    client = _client_listing(_project_record(NAMED, "fifo"))

    assert _run(ShowAction, ["not-a-project"], client) == 4

    assert caplog.messages == ["No project is named 'not-a-project'."]
    assert [(c.args[0], "archived" in c.kwargs["params"]) for c in client.get.await_args_list] == [
        ("/project", False),
        ("/project", True),
    ]


def test_other_api_errors_are_one_error_line_and_exit_status_3(caplog, capsys):
    client = _client_answering(500)
    client.get.side_effect = AristotleAPIError("API request failed with status 500: Internal Server Error", 500)

    assert _run(ShowAction, ["p-1"], client) == 3

    assert caplog.messages == ["API request failed with status 500: Internal Server Error"]
    assert capsys.readouterr().out == ""


def test_a_network_error_exits_3(caplog):
    client = _client_answering(500)
    client.get.side_effect = AristotleAPIError("Request failed: [Errno -2] Name or service not known")

    assert _run(TasksAction, ["p-1"], client) == 3

    assert caplog.messages == ["Request failed: [Errno -2] Name or service not known"]


def test_a_rejected_key_exits_5(caplog):
    client = _client_answering(401)

    assert _run(TasksAction, ["p-1"], client) == 5

    assert caplog.messages == [
        "The API key passed with --api-key is not valid. Get one from https://aristotle.harmonic.fun/keys."
    ]


@pytest.mark.parametrize(
    "message",
    [
        "You have too many projects in progress. Cancel a running task or wait for one to complete before starting another.",
        "Too many requests to Aristotle at once. Wait a few seconds and try again.",
    ],
    ids=["projects", "requests"],
)
def test_a_rate_limit_exits_6_with_its_message(message, caplog):
    client = _client_answering(429)
    client.get.side_effect = AristotleAPIError(message, status_code=429)

    assert _run(TasksAction, ["p-1"], client) == 6

    assert caplog.messages == [message]


def test_a_missing_key_exits_5_without_a_request(monkeypatch, caplog):
    monkeypatch.setattr(api_request, "API_KEY", None)
    monkeypatch.delenv("ARISTOTLE_API_KEY", raising=False)
    monkeypatch.setattr("aristotlelib.credentials.read_api_key", lambda: None)
    client = _client_answering(500)

    with patch("sys.stdin.isatty", return_value=False):
        assert _run(TasksAction, ["p-1"], client) == 5

    assert caplog.messages[0].startswith("Aristotle API key not found.")
    client.get.assert_not_awaited()


FORKS = "Pull requests from forks get no secrets, so their jobs have no key."


@pytest.mark.parametrize(
    ("environment", "advice"),
    [
        (
            {},
            "\nLog in with:\n  aristotle login\nFor a script or a CI job, create a key at "
            "https://aristotle.harmonic.fun/keys and either set it in the environment:\n"
            "  export ARISTOTLE_API_KEY=<your-key>\nor pass it for one command:\n  aristotle --api-key <your-key> <command>",
        ),
        (
            {"GITLAB_CI": "true"},
            " Create a key at https://aristotle.harmonic.fun/keys and give it to the job as ARISTOTLE_API_KEY, from a "
            f"secret or a masked variable. {FORKS}",
        ),
        (
            {"GITHUB_ACTIONS": "true"},
            " Create a key at https://aristotle.harmonic.fun/keys and give it to the job as ARISTOTLE_API_KEY, from a "
            f"secret or a masked variable. {FORKS}",
        ),
        (
            {"GITHUB_ACTIONS": "true", "GITHUB_ACTION_REPOSITORY": "acme/setup-and-list"},
            " Create a key at https://aristotle.harmonic.fun/keys and give it to the job as ARISTOTLE_API_KEY, from a "
            f"secret or a masked variable. {FORKS}",
        ),
    ],
    ids=["local", "GitLab", "a GitHub run step", "a command an action runs that the Action doesn't"],
)
def test_a_missing_key_says_how_to_give_one_where_the_command_runs(
    monkeypatch, caplog, environment: dict[str, str], advice: str
):
    """A CI job can't log in or export, so there it says to give the job the key from the CI system's secrets."""
    monkeypatch.setattr(api_request, "API_KEY", None)
    monkeypatch.delenv("ARISTOTLE_API_KEY", raising=False)
    monkeypatch.delenv("ARISTOTLE_WEB_URL", raising=False)
    monkeypatch.delenv("GITHUB_ACTION_REPOSITORY", raising=False)
    monkeypatch.setattr("aristotlelib.credentials.read_api_key", lambda: None)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    with patch("sys.stdin.isatty", return_value=False):
        assert _run(TasksAction, ["p-1"], _client_answering(500)) == 5

    assert caplog.messages == [f"Aristotle API key not found.{advice}"]


@pytest.mark.parametrize("command", ["ci", "review"])
def test_in_the_github_action_a_missing_key_names_its_api_key_input(monkeypatch, command: str):
    monkeypatch.delenv("ARISTOTLE_WEB_URL", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_ACTION_REPOSITORY", "harmonic-ai/aristotle")

    assert _missing_key_message(command) == (
        "Aristotle API key not found. Create a key at https://aristotle.harmonic.fun/keys, store it as a repository "
        f"secret, and pass it to the action's api-key input: `api-key: ${{{{ secrets.ARISTOTLE_API_KEY }}}}`. {FORKS}"
    )


NO_PROJECTS = {"projects": [], "pagination_key": None}


@pytest.mark.parametrize("source", ["--api-key", "environment", "stored"])
@pytest.mark.parametrize("key", PADDED_KEYS)
def test_a_key_with_whitespace_around_it_is_sent_without_it(source, key, api_server, monkeypatch, tmp_path, capsys):
    requests = api_server(httpx.Response(200, json=NO_PROJECTS))
    before = give_key(source, key, monkeypatch, tmp_path)
    monkeypatch.setattr("sys.argv", ["aristotle", *before, "list", "--json"])

    assert controller.main() == 0

    assert [request.headers["X-API-Key"] for request in requests] == [FAKE_KEY]
    assert json.loads(capsys.readouterr().out) == NO_PROJECTS


@pytest.mark.parametrize("command", [["list"], ["list", "--json"], ["submit", "Prove it", "--json"]], ids=" ".join)
@pytest.mark.parametrize(
    ("source", "where"),
    [
        ("--api-key", "given with --api-key"),
        ("environment", "in the ARISTOTLE_API_KEY environment variable"),
        ("stored", "in the credentials file"),
    ],
)
@pytest.mark.parametrize(("key", "problem"), REFUSED_KEYS)
def test_a_key_that_stripping_cannot_fix_exits_5_before_any_request_and_is_never_shown(
    command, source, where, key, problem, api_server, monkeypatch, tmp_path, capsys, caplog
):
    requests = api_server()
    before = give_key(source, key, monkeypatch, tmp_path)
    monkeypatch.setattr("sys.argv", ["aristotle", *before, *command])
    # At a terminal, where a missing key is offered a login.
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)
    monkeypatch.setattr("sys.stdin.readline", Mock(side_effect=AssertionError("must not offer a login")))

    assert controller.main() == 5

    out, err = capsys.readouterr()
    assert [record.levelno for record in caplog.records] == [logging.ERROR]
    assert caplog.messages[0].startswith(f"The API key {where}")
    assert f" {problem}." in caplog.messages[0]
    assert out == ""
    assert shown_key_runs(out + err + caplog.text, key) == []
    assert requests == []


@pytest.mark.parametrize(("returned", "code"), [(None, 0), (0, 0), (4, 4)])
def test_the_run_action_result_is_the_exit_code(returned, code):
    parser = argparse.ArgumentParser()
    action = ShowAction(parser.add_subparsers())
    action.add_arguments()

    with patch.object(ShowAction, "run_action", AsyncMock(return_value=returned)):
        assert action.run(action.parser.parse_args(["p-1"], _top_level())) == code


@pytest.mark.parametrize(
    ("returned", "code", "continued"), [(2, 2, False), (0, 0, False), (None, 0, True)], ids=["2", "0", "None"]
)
def test_a_preflight_exit_code_ends_the_command_before_the_key_is_checked(returned, code, continued):
    parser = argparse.ArgumentParser()
    action = ShowAction(parser.add_subparsers())
    action.add_arguments()
    args = action.parser.parse_args(["p-1"], _top_level())

    with (
        patch.object(ShowAction, "preflight", return_value=returned) as preflight,
        patch.object(ShowAction, "validate", return_value=True) as validate,
        patch.object(ShowAction, "run_action", AsyncMock(return_value=None)) as run_action,
    ):
        assert action.run(args) == code

    preflight.assert_called_once_with(args)
    assert validate.called == continued
    assert run_action.await_count == int(continued)


@pytest.mark.parametrize("action_cls", [ShowAction, ContinueAction, QuestionsAction])
def test_an_interrupt_exits_130_without_a_traceback(action_cls, capsys):
    parser = argparse.ArgumentParser()
    action = action_cls(parser.add_subparsers())
    action.add_arguments()
    argv = ["p-1", "Prove it"] if action_cls is ContinueAction else ["p-1"]

    with patch.object(action_cls, "run_action", side_effect=KeyboardInterrupt):
        assert action.run(action.parser.parse_args(argv, _top_level())) == 130

    assert capsys.readouterr().err == "\n"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (TaskStatus.COMPLETE, 0),
        (TaskStatus.COMPLETE_WITH_ERRORS, 1),
        (TaskStatus.OUT_OF_BUDGET, 1),
        (TaskStatus.FAILED, 3),
        (TaskStatus.CANCELED, 3),
        (TaskStatus.QUEUED, 3),
        (TaskStatus.IN_PROGRESS, 3),
        (TaskStatus.UNKNOWN, 3),
    ],
)
def test_a_waited_on_task_exits_on_its_final_status(status, code):
    assert task_exit_code(status) == code


@pytest.mark.parametrize(
    ("os_name", "words", "forms"),
    [
        ("posix", ["ci", "--directory", "out/"], [(None, ["ci --directory out/"])]),
        ("posix", ["ci", "--directory", "my out/"], [(None, ["ci --directory 'my out/'"])]),
        ("posix", ["rename", "--", "=v2", "a=b"], [(None, ["rename -- '=v2' a=b"])]),
        ("posix", ["rename", "--", "Q3\nfifo"], [(None, ["rename -- 'Q3\nfifo'"])]),
        ("nt", ["ci", "--directory", "C:/runs/out/"], [(None, ["ci --directory C:/runs/out/"])]),
        # Double quotes leave these alone in cmd.exe and PowerShell alike.
        ("nt", ["git", "commit", "-m", "Add aristotle.toml"], [(None, ['git commit -m "Add aristotle.toml"'])]),
        ("nt", ["ci", "--directory", "C:/Bob's runs/"], [(None, ['ci --directory "C:/Bob\'s runs/"'])]),
        ("nt", ["ci", "--directory", "C:/Bob\u2019s runs/"], [(None, ['ci --directory "C:/Bob\u2019s runs/"'])]),
        ("nt", ["ci", "--manifest", "R&D\\fifo"], [(None, ['ci --manifest "R&D\\fifo"'])]),
        ("nt", ["ci", "--manifest", "x^y", "", "a,b"], [(None, ['ci --manifest "x^y" "" "a,b"'])]),
        ("nt", ["git", "-C", "hw", "add", "--", "-ci.toml"], [(None, ['git -C hw add -- "-ci.toml"'])]),
        ("nt", ["ci", "--ci.toml"], [(None, ["ci --ci.toml"])]),
        ("nt", ["rename", "--", "-v2:rc1"], [(None, ['rename -- "-v2:rc1"'])]),
        ("nt", ["rename", "--", "-v2", "-"], [(None, ['rename -- -v2 "-"'])]),
        (
            "nt",
            ["ci", "--directory", "C:/runs/$work"],
            [("cmd.exe", ['ci --directory "C:/runs/$work"']), ("PowerShell", ["ci --directory 'C:/runs/$work'"])],
        ),
        (
            "nt",
            ["ci", "--directory", "C:/runs/`work"],
            [("cmd.exe", ['ci --directory "C:/runs/`work"']), ("PowerShell", ["ci --directory 'C:/runs/`work'"])],
        ),
        *(
            (
                "nt",
                ["ci", "--directory", f"C:/{quote}work"],
                [
                    ("cmd.exe", [f'ci --directory "C:/{quote}work"']),
                    ("PowerShell", [f"ci --directory 'C:/{quote}work'"]),
                ],
            )
            for quote in "\u201c\u201d\u201e"
        ),
        (
            "nt",
            ["ci", "--directory", "C:/Bob's \u2018$draft\u2019 \u201a\u201b"],
            [
                ("cmd.exe", ['ci --directory "C:/Bob\'s \u2018$draft\u2019 \u201a\u201b"']),
                ("PowerShell", ["ci --directory 'C:/Bob''s \u2018\u2018$draft\u2019\u2019 \u201a\u201a\u201b\u201b'"]),
            ],
        ),
        ("nt", ["ci", "--directory", "C:/runs/%work%"], [("PowerShell", ["ci --directory 'C:/runs/%work%'"])]),
        ("nt", ["ci", "--directory", "C:/runs/!work!"], [("PowerShell", ["ci --directory 'C:/runs/!work!'"])]),
        ("nt", ["rename", "--", 'say "hi"'], [("PowerShell", ["rename -- 'say \"hi\"'"])]),
        ("nt", ["rename", "--", "foo\\"], [("PowerShell", ["rename -- 'foo\\'"])]),
        ("nt", ["rename", "--", "--%"], [("PowerShell", ["rename -- @('--%')"])]),
        ("nt", ["rename", "--", "Q3\nfifo"], [("PowerShell", ["rename -- 'Q3\nfifo'"])]),
        ("nt", ["rename", "--", "Q3\rfifo"], [("PowerShell", ["rename -- 'Q3\rfifo'"])]),
    ],
    ids=[
        "posix plain",
        "posix space",
        "posix leading equals",
        "posix newline",
        "windows plain",
        "windows space",
        "windows apostrophe",
        "windows curly apostrophe",
        "windows ampersand",
        "windows caret, empty, comma",
        "windows dash and dot",
        "windows two dashes and dot",
        "windows dash and colon",
        "windows flag and lone dash",
        "windows dollar",
        "windows backtick",
        "windows left curly double quote",
        "windows right curly double quote",
        "windows low curly double quote",
        "windows quotes doubled for powershell",
        "windows percent",
        "windows exclamation mark",
        "windows straight double quote",
        "windows trailing backslash",
        "windows stop-parsing token",
        "windows newline",
        "windows carriage return",
    ],
)
def test_a_command_is_quoted_once_or_for_each_shell_that_reads_it_differently(monkeypatch, os_name, words, forms):
    monkeypatch.setattr("aristotlelib.shell.os.name", os_name)

    assert shell_commands(words) == forms


@pytest.mark.parametrize(
    ("words", "forms"),
    [
        (["rename", "p-1", "--", "v2"], [(None, ["rename p-1 -- v2"])]),
        (["ci", "--directory", "my $work dir/"], [(None, ["ci --directory 'my $work dir/'"])]),
        (
            ["rename", "p-1", "--", "Bob's proj"],
            [("a POSIX shell", ["rename p-1 -- 'Bob'\"'\"'s proj'"]), ("PowerShell", ["rename p-1 -- 'Bob''s proj'"])],
        ),
        (
            ["rename", "p-1", "--", "Bob\u2019s proj"],
            [
                ("a POSIX shell", ["rename p-1 -- 'Bob\u2019s proj'"]),
                ("PowerShell", ["rename p-1 -- 'Bob\u2019\u2019s proj'"]),
            ],
        ),
        (
            ["git", "add", "--", "-ci.toml", "a,b"],
            [("a POSIX shell", ["git add -- -ci.toml a,b"]), ("PowerShell", ["git add -- '-ci.toml' 'a,b'"])],
        ),
        (
            ["rename", "p-1", "--", "--%"],
            [("a POSIX shell", ["rename p-1 -- --%"]), ("PowerShell", ["rename p-1 -- @('--%')"])],
        ),
        (["rename", "p-1", "--", "Q3\nfifo"], [(None, ["rename p-1 -- 'Q3\nfifo'"])]),
    ],
    ids=[
        "plain",
        "space and dollar",
        "apostrophe",
        "curly apostrophe",
        "dash-dot and comma",
        "stop-parsing token",
        "newline",
    ],
)
def test_under_pwsh_outside_windows_powershells_form_follows_when_it_differs(monkeypatch, words, forms):
    monkeypatch.setattr("aristotlelib.shell.os.name", "posix")
    monkeypatch.setenv("PSModulePath", "/opt/microsoft/powershell/7/Modules")

    assert shell_commands(words) == forms


def test_under_pwsh_outside_windows_the_hint_labels_both_forms(monkeypatch):
    monkeypatch.setattr("aristotlelib.shell.os.name", "posix")
    monkeypatch.setenv("PSModulePath", "/opt/microsoft/powershell/7/Modules")

    assert shell_hint("Name it with", ["aristotle", "rename", "p-1", "--", "Bob's proj"]) == (
        "Name it with, in a POSIX shell:\n"
        "  aristotle rename p-1 -- 'Bob'\"'\"'s proj'\n"
        "or, in PowerShell:\n"
        "  aristotle rename p-1 -- 'Bob''s proj'"
    )


@pytest.mark.parametrize(
    ("os_name", "path", "word"),
    [
        ("posix", "/usr/bin/python3", "/usr/bin/python3"),
        ("posix", "/home/a user/.venv/bin/python", "'/home/a user/.venv/bin/python'"),
        ("posix", "=python", "'=python'"),
        ("nt", r"C:\Users\ana\.venv\Scripts\python.exe", r"C:\Users\ana\.venv\Scripts\python.exe"),
        ("nt", r"C:\Program Files\Python312\python.exe", r'"C:\Program Files\Python312\python.exe"'),
        ("nt", r"C:\Users\a=b\python.exe", r'"C:\Users\a=b\python.exe"'),
        ("nt", r"C:\Users\100%\python.exe", r"& 'C:\Users\100%\python.exe'"),
        ("nt", r"C:\Users\Bob's!\python.exe", r"& 'C:\Users\Bob''s!\python.exe'"),
    ],
    ids=[
        "posix, plain",
        "posix, a space",
        "posix, a leading =",
        "plain",
        "a space",
        "an =",
        "a percent",
        "a quote and !",
    ],
)
def test_a_programs_path_is_quoted_as_the_first_word_of_a_command(monkeypatch, os_name, path, word):
    monkeypatch.setattr("aristotlelib.shell.os.name", os_name)

    assert program_word(path) == word


def test_commands_given_together_are_split_for_every_shell_if_one_of_them_needs_it(monkeypatch):
    monkeypatch.setattr("aristotlelib.shell.os.name", "nt")
    add = ["git", "-C", "C:/runs/$work", "add", "--", "aristotle.toml"]
    commit = ["git", "commit", "-m", "Add aristotle.toml"]

    assert shell_hint("and commit it", add, commit) == (
        "and commit it, in cmd.exe:\n"
        '  git -C "C:/runs/$work" add -- aristotle.toml\n'
        '  git commit -m "Add aristotle.toml"\n'
        "or, in PowerShell:\n"
        "  git -C 'C:/runs/$work' add -- aristotle.toml\n"
        "  git commit -m 'Add aristotle.toml'"
    )


_RESUME = "aristotle show p-1 --task t-1 --non-interactive"


@pytest.mark.parametrize(
    ("os_name", "destination", "hint"),
    [
        ("posix", None, f"then carry on waiting with:\n  {_RESUME}"),
        ("posix", "my results/", f"then carry on waiting with:\n  {_RESUME} '--destination=my results/'"),
        ("nt", "C:\\runs\\out\\", f"then carry on waiting with:\n  {_RESUME} --destination=C:/runs/out/"),
        (
            "nt",
            "C:\\my runs\\out\\",
            f'then carry on waiting with:\n  {_RESUME} "--destination=C:/my runs/out/"',
        ),
        (
            "nt",
            "C:\\runs\\$report\\result.tar.gz",
            f'then carry on waiting with, in cmd.exe:\n  {_RESUME} "--destination=C:/runs/$report/result.tar.gz"\n'
            f"or, in PowerShell:\n  {_RESUME} '--destination=C:/runs/$report/result.tar.gz'",
        ),
        (
            "nt",
            "C:\\runs\\%report%\\result.tar.gz",
            f"then carry on waiting with, in PowerShell:\n  {_RESUME} '--destination=C:/runs/%report%/result.tar.gz'",
        ),
    ],
    ids=[
        "no destination",
        "posix",
        "windows plain",
        "windows space",
        "windows needs quoting",
        "windows powershell only",
    ],
)
def test_the_resume_command_carries_the_destination_as_each_shell_reads_it(monkeypatch, os_name, destination, hint):
    monkeypatch.setattr("aristotlelib.cli.api_action.os.name", os_name)

    assert resume_hint(SimpleNamespace(project_id="p-1", agent_task_id="t-1"), destination) == hint


@pytest.mark.parametrize(
    ("os_name", "destination", "hint"),
    [
        ("posix", None, "Get them with:\n  aristotle download p-1"),
        (
            "posix",
            "my results/run 1.tar.gz",
            "Get them with:\n  aristotle download p-1 '--destination=my results/run 1.tar.gz'",
        ),
        (
            "nt",
            "C:\\my runs\\run 1.tar.gz",
            'Get them with:\n  aristotle download p-1 "--destination=C:/my runs/run 1.tar.gz"',
        ),
    ],
    ids=["no destination", "posix space", "windows space"],
)
def test_the_download_command_a_wait_names_keeps_the_destination_as_each_shell_reads_it(
    monkeypatch, os_name, destination, hint
):
    monkeypatch.setattr("aristotlelib.cli.api_action.os.name", os_name)

    assert download_hint("p-1", destination) == hint


@pytest.mark.parametrize(
    ("non_interactive", "json_output", "waits"),
    [(False, False, ["--wait"]), (False, True, ["--wait", "--json"]), (True, True, ["--non-interactive"])],
    ids=["--wait", "--wait --json", "--non-interactive"],
)
def test_the_commands_that_resume_a_project_wait_as_the_wait_did(monkeypatch, non_interactive, json_output, waits):
    monkeypatch.setattr("aristotlelib.cli.api_action.os.name", "posix")
    task = SimpleNamespace(project_id="p-1", agent_task_id="t-1")

    assert resume_commands(task, None, non_interactive=non_interactive, json=json_output) == [
        ["aristotle", "continue", "p-1", "Continue", *waits]
    ]
    # `continue` takes no --destination: `show`, with it, then follows the task `continue` started.
    assert resume_commands(task, "out/", non_interactive=non_interactive, json=json_output) == [
        ["aristotle", "continue", "p-1", "Continue"],
        ["aristotle", "show", "p-1", *waits, "--destination=out/"],
    ]


MISSING = "3f1002f7-0000-4000-8000-000000000000"


@pytest.mark.parametrize(
    "argv",
    [
        ["show", MISSING],
        ["show", MISSING, "--task", MISSING],
        ["tasks", MISSING],
        ["download", MISSING],
        ["continue", MISSING, "Prove it"],
        ["cancel", MISSING],
        ["cancel", "--project-id", MISSING],
        ["cancel", "--task-id", MISSING],
        ["questions", MISSING],
        ["questions", MISSING, "--task", MISSING],
        ["properties", MISSING],
        ["properties", MISSING, "--status", "PROVED"],
        ["property", MISSING, "Spec.Anything"],
        ["rename", MISSING, "New name"],
    ],
    ids=lambda argv: " ".join(a for a in argv if a != MISSING),
)
def test_every_command_exits_4_for_a_missing_project(argv, monkeypatch, caplog):
    client = _client_answering(403)
    client.post = AsyncMock(side_effect=AristotleAPIError("Not found", status_code=404))
    monkeypatch.setattr("sys.argv", ["aristotle", *argv])

    with patched_client(client):
        try:
            code = controller.main()
        except SystemExit as exited:
            code = exited.code

    assert code == 4
    assert "not found" in caplog.text


@pytest.mark.parametrize(
    ("status", "code"),
    [(403, 4), (404, 4), (400, 2), (410, 2), (422, 2), (409, 3), (500, 3), (502, 3)],
)
def test_an_api_error_after_the_lookup_exits_by_status(status, code, caplog):
    """Cancelling a finished task answers 404; continuing a project of another organization, 403."""
    client = AsyncMock()
    task = {
        "project_id": "p-1",
        "agent_task_id": "t-1",
        "status": "COMPLETE",
        "created_at": "2024-01-01T00:00:00",
        "last_updated_at": "2024-01-01T00:00:00",
        "percent_complete": 100,
        "file_name": None,
        "description": None,
        "output_summary": None,
    }
    client.get = AsyncMock(return_value=Mock(json=Mock(return_value=task)))
    message = f"API request failed with status {status}: Agent task cannot be canceled"
    client.post = AsyncMock(side_effect=AristotleAPIError(message, status_code=status))
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    assert _run(CancelAction, ["--task-id", "t-1"], client) == code

    # A 404 is checked against the task, which has finished.
    finished = "Task t-1 has already finished (COMPLETE), so it can't be cancelled."
    assert caplog.messages == [finished if status == 404 else message]


def _at_a_terminal_without_a_key(monkeypatch):
    monkeypatch.setattr(api_request, "API_KEY", None)
    monkeypatch.delenv("ARISTOTLE_API_KEY", raising=False)
    monkeypatch.setattr("aristotlelib.credentials.read_api_key", lambda: None)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stderr.isatty", lambda: True)


def test_ctrl_c_at_the_login_offer_exits_130(monkeypatch, capsys):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", Mock(side_effect=KeyboardInterrupt))
    client = _client_answering(500)

    assert _run(TasksAction, ["p-1"], client) == 130

    assert capsys.readouterr().err.endswith("Log in now? [Y/n] \n")
    client.get.assert_not_awaited()


@pytest.mark.parametrize(("failure", "code"), [(KeyboardInterrupt(), 130), (LoginError("unreachable", exit_code=3), 3)])
def test_an_offered_login_that_is_interrupted_or_cannot_check_the_key_keeps_its_code(failure, code, monkeypatch):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", lambda: "\n")
    monkeypatch.setattr("aristotlelib.cli.api_action.login", AsyncMock(side_effect=failure))

    assert _run(TasksAction, ["p-1"], _client_answering(500)) == code


def test_a_rejected_key_at_the_login_offer_exits_5(monkeypatch, caplog):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", lambda: "\n")
    monkeypatch.setattr("aristotlelib.cli.api_action.login", AsyncMock(side_effect=LoginError("did not accept")))

    assert _run(TasksAction, ["p-1"], _client_answering(500)) == 5

    assert caplog.messages[0] == "did not accept"
    assert caplog.messages[1].startswith("Aristotle API key not found.")


def test_a_json_run_without_a_key_is_not_offered_a_login(monkeypatch, caplog):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", Mock(side_effect=AssertionError("must not read stdin")))

    assert _run(TasksAction, ["p-1", "--json"], _client_answering(500)) == 5

    assert caplog.messages[0].startswith("Aristotle API key not found.")


def test_a_non_interactive_run_without_a_key_is_not_offered_a_login(monkeypatch, caplog):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", Mock(side_effect=AssertionError("must not read stdin")))

    assert _run(ShowAction, ["p-1", "--non-interactive"], _client_answering(500)) == 5

    assert caplog.messages[0].startswith("Aristotle API key not found.")


def test_answering_from_a_script_without_a_key_is_not_offered_a_login(monkeypatch, caplog):
    _at_a_terminal_without_a_key(monkeypatch)
    monkeypatch.setattr("sys.stdin.readline", Mock(side_effect=AssertionError("must not read stdin")))

    assert _run(QuestionsAction, ["p-1", "--answer", "q-1=Yes"], _client_answering(500)) == 5

    assert caplog.messages[0].startswith("Aristotle API key not found.")


NAMED = "3f1002f7-0b6c-4c1e-9d8e-2a4b5c6d7e8f"
SAME_NAME = "3f1002f7-0b6c-4c1e-9d8e-000000000001"


def _project_record(project_id: str, name: str) -> dict:
    return {
        "project_id": project_id,
        "status": 2,
        "created_at": "2026-09-01T00:00:00",
        "last_updated": "2026-09-01T00:00:00",
        "description": name,
        "has_input": False,
        "has_files": False,
    }


def _client_listing(*records: dict) -> AsyncMock:
    """A request client that lists these projects on GET /project, and none when it asks for archived projects, and
    refuses every other request."""

    async def get(endpoint: str, params=None):
        if endpoint == "/project":
            listed = [] if "archived" in (params or {}) else list(records)
            return Mock(json=Mock(return_value={"projects": listed, "pagination_key": None}))
        raise AristotleAPIError("Forbidden", status_code=403)

    client = AsyncMock()
    client.get = AsyncMock(side_effect=get)
    client.post = AsyncMock(side_effect=AristotleAPIError("Not found", status_code=404))
    client.rate_limit_refusals = 0
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


BY_NAME = [
    ["show", "fifo"],
    ["show", "fifo", "--json"],
    ["tasks", "fifo"],
    ["download", "fifo"],
    ["continue", "fifo", "Prove it"],
    ["cancel", "fifo"],
    ["cancel", "--project-id", "fifo"],
    ["questions", "fifo"],
    ["properties", "fifo"],
    ["property", "fifo", "Spec.Anything"],
    ["rename", "fifo", "New name"],
]


def _main(argv: list[str], client: AsyncMock, monkeypatch) -> int:
    monkeypatch.setattr("sys.argv", ["aristotle", *argv])
    with patched_client(client):
        try:
            return controller.main()
        except SystemExit as exited:
            return exited.code  # type: ignore[return-value]


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize("argv", BY_NAME, ids=" ".join)
def test_every_command_looks_a_project_up_by_name_and_uses_its_id(argv, monkeypatch):
    client = _client_listing(_project_record(SAME_NAME, "other"), _project_record(NAMED, "fifo"))

    _main(argv, client, monkeypatch)

    requested = [c.args[0] for c in client.get.await_args_list + client.post.await_args_list]
    assert requested[0] == "/project"
    assert client.get.await_args_list[0].kwargs["params"] == {"name": "fifo", "id_prefix": None, "limit": 100}
    assert any(NAMED in endpoint for endpoint in requested[1:])


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize("argv", BY_NAME, ids=" ".join)
def test_every_command_refuses_an_ambiguous_name_with_exit_2_and_lists_the_matches(argv, monkeypatch, capsys, caplog):
    client = _client_listing(_project_record(NAMED, "fifo"), _project_record(SAME_NAME, "fifo"))

    assert _main(argv, client, monkeypatch) == 2

    assert capsys.readouterr().out == ""
    [message] = caplog.messages
    assert message.startswith("'fifo' matches 2 projects. Give the id of one instead:\n")
    assert f"\n  {NAMED}  fifo (IDLE, created " in message
    assert f"\n  {SAME_NAME}  fifo (IDLE, created " in message
    assert [c.args[0] for c in client.get.await_args_list] == ["/project"]
    client.post.assert_not_awaited()


def _client_with_archived(archived: dict) -> AsyncMock:
    """A request client that lists another project on GET /project, and ``archived`` when asked for archived projects,
    and refuses every other request."""
    client = _client_listing(_project_record(SAME_NAME, "other"))
    unarchived = client.get.side_effect

    async def get(endpoint: str, params=None):
        if "archived" in (params or {}):
            return Mock(json=Mock(return_value={"projects": [archived], "pagination_key": None}))
        return await unarchived(endpoint, params)

    client.get.side_effect = get
    return client


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize("argv", [*BY_NAME, ["archive", "fifo"], ["delete", "fifo", "--yes"]], ids=" ".join)
def test_every_command_says_how_to_unarchive_the_archived_project_only_it_names(argv, monkeypatch, capsys, caplog):
    client = _client_with_archived(_project_record(NAMED, "fifo"))

    assert _main(argv, client, monkeypatch) == 4

    assert capsys.readouterr().out == ""
    assert caplog.messages == [
        f"No project is named 'fifo'.\nArchived project {NAMED} matches 'fifo'. "
        f"Give its full id, or unarchive it with:\n  aristotle unarchive {NAMED}"
    ]
    assert [(c.args[0], "archived" in c.kwargs["params"]) for c in client.get.await_args_list] == [
        ("/project", False),
        ("/project", True),
    ]
    client.post.assert_not_awaited()


def _client_with(record: dict) -> AsyncMock:
    """A request client that lists ``record`` on GET /project, serves it by id with no tasks, and refuses the rest."""
    path = f"/project/{record['project_id']}"

    async def get(endpoint: str, params=None):
        if endpoint == "/project":
            return Mock(json=Mock(return_value={"projects": [record], "pagination_key": None}))
        if endpoint == path:
            return Mock(json=Mock(return_value=record))
        if endpoint == f"{path}/tasks":
            return Mock(json=Mock(return_value={"agent_tasks": [], "pagination_key": None}))
        raise AristotleAPIError("Forbidden", status_code=403)

    client = AsyncMock()
    client.get = AsyncMock(side_effect=get)
    client.post = AsyncMock(side_effect=AristotleAPIError("Not found", status_code=404))
    client.rate_limit_refusals = 0
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize(
    ("argv", "fetches"),
    [
        (["tasks", "fifo"], 0),
        (["cancel", "fifo"], 0),
        (["cancel", "--project-id", "fifo"], 0),
        (["questions", "fifo"], 0),
        # get_files refreshes the project before it downloads.
        (["download", "fifo"], 1),
        # Their output and checks read the project's state, as it stands after the lookup.
        (["show", "fifo"], 1),
        (["continue", "fifo", "Prove it"], 1),
    ],
    ids=["tasks", "cancel", "cancel --project-id", "questions", "download", "show", "continue"],
)
def test_a_command_that_needs_only_the_project_takes_it_as_the_lookup_listed_it(argv, fetches, monkeypatch):
    client = _client_with(_project_record(NAMED, "fifo"))

    _main(argv, client, monkeypatch)

    requested = [c.args[0] for c in client.get.await_args_list]
    assert requested[0] == "/project"
    assert requested.count(f"/project/{NAMED}") == fetches


TASK_IDS = [
    "0a1b2c3d-41f5-4e2a-8c6b-9d0e1f2a3b4c",
    "0a1b2c3d-42a6-4f3b-9d7c-0e1f2a3b4c5d",
    "7e8f9a0b-1c2d-4e3f-8a4b-5c6d7e8f9a0b",
]
"""Project NAMED's tasks, newest first: two alike in their first 10 characters, and one apart."""


def _task_record(task_id: str) -> dict:
    return {
        "project_id": NAMED,
        "agent_task_id": task_id,
        "status": "COMPLETE",
        "created_at": "2026-09-01T00:00:00",
        "last_updated_at": "2026-09-01T01:00:00",
        "file_name": None,
        "description": "Here is the final version:\n\n  Prove it.",
        "output_summary": None,
    }


def _client_with_tasks(page_size: int = 100, task_ids: list[str] = TASK_IDS, endless: bool = False) -> AsyncMock:
    """A request client that lists project NAMED's tasks with ``task_ids``, ``page_size`` to a page, every page with a
    next key if ``endless``; serves each task by id with no questions; and refuses the rest with a 403."""
    pages = [task_ids[start : start + page_size] for start in range(0, len(task_ids), page_size)]

    async def get(endpoint: str, params=None):
        if endpoint == f"/project/{NAMED}/tasks":
            index = int(params["pagination_key"] or 0)
            page = [_task_record(task_id) for task_id in pages[index % len(pages)]]
            key = str(index + 1) if endless or index + 1 < len(pages) else None
            return Mock(json=Mock(return_value={"agent_tasks": page, "pagination_key": key}))
        task_id = endpoint.removeprefix("/task/").removesuffix("/questions")
        if task_id in task_ids:
            return Mock(json=Mock(return_value=[] if endpoint.endswith("/questions") else _task_record(task_id)))
        raise AristotleAPIError("Forbidden", status_code=403)

    client = AsyncMock()
    client.get = AsyncMock(side_effect=get)
    client.rate_limit_refusals = 0
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    return client


@pytest.mark.parametrize("page_size", [100, 1], ids=["one page", "a page each"])
@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("7e8f9a0b", TASK_IDS[2]),
        ("7E8F9A0B", TASK_IDS[2]),
        ("7e8f9a0b-1c2d", TASK_IDS[2]),
        ("7e8f9a0b1c2d", TASK_IDS[2]),
        ("0a1b2c3d-41", TASK_IDS[0]),
    ],
)
async def test_a_task_id_prefix_finds_the_one_task_of_the_project_it_starts(reference, expected, page_size):
    client = _client_with_tasks(page_size)

    with patched_client(client) as new_client:
        task = await task_from_reference(NAMED, reference)

    assert task.agent_task_id == expected
    new_client.assert_called_once_with()
    keys = [None] if page_size == 100 else [None, "1", "2"]
    assert client.get.await_args_list == [
        call(f"/project/{NAMED}/tasks", params={"pagination_key": key, "limit": 100, "ascending": False})
        for key in keys
    ]


@pytest.mark.parametrize("page_size", [100, 1], ids=["one page", "a page each"])
async def test_a_task_id_prefix_two_tasks_start_is_ambiguous_and_lists_both(page_size):
    with patched_client(_client_with_tasks(page_size)), pytest.raises(AmbiguousTaskError) as raised:
        await task_from_reference(NAMED, "0a1b2c3d")

    first, *listed = str(raised.value).splitlines()
    assert first == "'0a1b2c3d' matches 2 tasks. Give the id of one instead:"
    assert [line.split(" (")[0] for line in listed] == [
        f"  {TASK_IDS[0]}  Here is the final version: Prove it.",
        f"  {TASK_IDS[1]}  Here is the final version: Prove it.",
    ]
    assert all(line.endswith(" ago)") and "(COMPLETE, created " in line for line in listed)


async def test_a_task_id_prefix_under_8_characters_is_not_found_and_sends_nothing():
    client = _client_with_tasks()

    with patched_client(client), pytest.raises(AristotleNotFoundError) as raised:
        await task_from_reference(NAMED, "7e8f9a0")

    assert str(raised.value) == "No task has the id '7e8f9a0'. An id prefix needs at least 8 characters."
    client.get.assert_not_awaited()


async def test_a_task_id_prefix_no_task_of_the_project_starts_is_not_found():
    client = _client_with_tasks()

    with patched_client(client), pytest.raises(AristotleNotFoundError) as raised:
        await task_from_reference(NAMED, "deadbeef")

    assert str(raised.value) == f"No task of project {NAMED} has the id prefix 'deadbeef'."
    assert [c.args[0] for c in client.get.await_args_list] == [f"/project/{NAMED}/tasks"]


async def test_a_task_id_prefix_is_looked_up_among_the_projects_2000_most_recent_tasks():
    client = _client_with_tasks(endless=True)

    with patched_client(client), pytest.raises(AristotleNotFoundError) as raised:
        await task_from_reference(NAMED, "deadbeef")

    assert str(raised.value) == (
        f"No task of project {NAMED} has the id prefix 'deadbeef' among its 2,000 most recent tasks. Use the full id "
        "of an older one."
    )
    assert client.get.await_count == 20


async def test_a_task_search_past_its_first_page_says_what_it_is_doing(caplog):
    caplog.set_level(logging.INFO, logger="aristotle")

    with patched_client(_client_with_tasks(page_size=1)):
        await task_from_reference(NAMED, "7e8f9a0b")

    assert caplog.messages == [
        "Searching the project's 2,000 most recent tasks for '7e8f9a0b'. A full task id needs no search."
    ]


async def test_an_ambiguous_task_id_prefix_lists_10_of_the_tasks_it_matches_and_counts_the_rest():
    alike = [f"0a1b2c3d-{n:04x}-4e2a-8c6b-9d0e1f2a3b4c" for n in range(12)]

    with patched_client(_client_with_tasks(task_ids=alike)), pytest.raises(AmbiguousTaskError) as raised:
        await task_from_reference(NAMED, "0a1b2c3d")

    first, *listed, last = str(raised.value).splitlines()
    assert first == "'0a1b2c3d' matches 12 tasks. Give the id of one instead:"
    assert [line.split()[0] for line in listed] == alike[:10]
    assert last == "  and 2 more"


@pytest.mark.parametrize("reference", [TASK_IDS[1], TASK_IDS[1].replace("-", ""), "task-456"])
async def test_a_full_task_id_or_one_that_is_not_hex_is_fetched_as_given(reference):
    client = _client_with_tasks()

    with patched_client(client), suppress(AristotleNotFoundError):
        await task_from_reference(NAMED, reference)

    assert [c.args[0] for c in client.get.await_args_list] == [f"/task/{reference}"]


@pytest.mark.parametrize("command", ["show", "questions"])
def test_task_refuses_an_ambiguous_id_prefix_with_exit_2_and_lists_the_matches(command, monkeypatch, capsys, caplog):
    assert _main([command, NAMED, "--task", "0a1b2c3d"], _client_with_tasks(), monkeypatch) == 2

    assert capsys.readouterr().out == ""
    [message] = caplog.messages
    assert message.startswith("'0a1b2c3d' matches 2 tasks. Give the id of one instead:\n")
    assert f"\n  {TASK_IDS[1]}  " in message


@pytest.mark.parametrize(
    ("reference", "message"),
    [
        ("7e8f9a0", "No task has the id '7e8f9a0'. An id prefix needs at least 8 characters."),
        ("deadbeef", f"No task of project {NAMED} has the id prefix 'deadbeef'."),
    ],
    ids=["too short", "no match"],
)
@pytest.mark.parametrize("command", ["show", "questions"])
def test_task_exits_4_for_an_id_prefix_that_finds_no_task(command, reference, message, monkeypatch, capsys, caplog):
    assert _main([command, NAMED, "--task", reference], _client_with_tasks(), monkeypatch) == 4

    assert capsys.readouterr().out == ""
    assert caplog.messages == [message]


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (AristotleAPIError("Forbidden", status_code=403), f"Project {UNKNOWN} not found or not accessible."),
        (AristotleAPIError("Gone", status_code=410), f"Project {UNKNOWN} was deleted."),
        (api_request._IntermediaryError("Denied by proxy", status_code=403), "Denied by proxy"),
    ],
    ids=["hidden", "deleted", "a proxy's refusal"],
)
@pytest.mark.parametrize("command", ["show", "questions"])
def test_a_task_id_prefix_of_a_project_the_key_cant_see_says_so_of_the_project(
    command, error, message, monkeypatch, capsys, caplog
):
    client = _client_with_tasks()
    client.get.side_effect = error

    assert _main([command, UNKNOWN, "--task", "7e8f9a0b"], client, monkeypatch) == 4

    assert capsys.readouterr().out == ""
    assert caplog.messages == [message]
    assert [c.args[0] for c in client.get.await_args_list] == [f"/project/{UNKNOWN}/tasks"]


def test_questions_lists_the_questions_of_the_task_an_id_prefix_finds(monkeypatch, caplog):
    client = _client_with_tasks()

    with caplog.at_level(logging.INFO):
        assert _main(["questions", NAMED, "--task", "7e8f9a0b"], client, monkeypatch) == 0

    assert caplog.messages == ["Aristotle has not asked any questions on this task."]
    assert [c.args[0] for c in client.get.await_args_list][-1] == f"/task/{TASK_IDS[2]}/questions"


@pytest.mark.parametrize(
    ("action_cls", "argv", "terminal", "at_terminal"),
    [
        (TasksAction, ["p-1"], True, True),
        (TasksAction, ["p-1"], False, False),
        (TasksAction, ["p-1", "--json"], True, False),
        (ShowAction, ["p-1", "--non-interactive"], True, False),
        (QuestionsAction, ["p-1", "--answer", "q-1=Yes"], True, False),
    ],
    ids=["at a terminal", "off a terminal", "--json", "--non-interactive", "--answer"],
)
def test_lookups_hold_their_note_back_only_for_someone_at_a_terminal(
    action_cls, argv, terminal, at_terminal, monkeypatch
):
    seen = []

    async def run_action(self, args):
        seen.append(lookup_at_terminal.get())

    monkeypatch.setattr("sys.stderr.isatty", lambda: terminal)
    with patch.object(action_cls, "run_action", run_action):
        assert _run(action_cls, argv, _client_answering(200)) == 0

    assert seen == [at_terminal]
    assert not lookup_at_terminal.get()


def test_sigterm_ends_a_command_as_ctrl_c_does_and_is_restored_after():
    seen = []

    async def run_action(self, args):
        seen.append(signal.getsignal(signal.SIGTERM))
        raise KeyboardInterrupt

    before = signal.getsignal(signal.SIGTERM)
    with patch.object(TasksAction, "run_action", run_action):
        code = _run(TasksAction, ["p-1"], _client_answering(200))

    assert code == 130
    assert seen == [signal.default_int_handler]
    assert signal.getsignal(signal.SIGTERM) is before


def test_a_message_after_an_interrupt_ends_the_echoed_line_so_the_command_adds_no_newline(caplog, capsys):
    caplog.set_level(logging.INFO)

    async def run_action(self, args):
        task = asyncio.current_task()
        assert task is not None
        cancel_from_the_loop(task)
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            logging.info("Task t-1 is still running.")
            logging.info("Cancel it with: aristotle cancel p-1")
            raise

    handler = controller._AfterStdoutHandler()
    logging.getLogger().addHandler(handler)
    try:
        with patch.object(TasksAction, "run_action", run_action):
            assert _run(TasksAction, ["p-1"], _client_answering(200)) == 130
    finally:
        logging.getLogger().removeHandler(handler)

    assert capsys.readouterr().err == "\nTask t-1 is still running.\nCancel it with: aristotle cancel p-1\n"


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])
def test_a_message_logged_while_an_interrupt_waits_to_land_starts_below_the_echoed_ctrl_c(
    signum, interrupt_handlers, caplog, capsys
):
    """As the save's note does, when the interrupt comes as the archive is written."""
    caplog.set_level(logging.INFO)

    async def run_action(self, args):
        with interrupts_land_at_waits():
            signal.raise_signal(signum)
            logging.info("Saved the project's files to out.tar.gz")

    handler = controller._AfterStdoutHandler()
    logging.getLogger().addHandler(handler)
    try:
        with patch.object(TasksAction, "run_action", run_action):
            assert _run(TasksAction, ["p-1"], _client_answering(200)) == 130
    finally:
        logging.getLogger().removeHandler(handler)

    assert capsys.readouterr().err == "\nSaved the project's files to out.tar.gz\n"


def test_each_command_ends_the_echoed_line_after_its_own_interrupt(capsys):
    """An earlier command's interrupt message doesn't count for the next."""
    with patch.object(TasksAction, "run_action", side_effect=KeyboardInterrupt):
        for _ in range(2):
            assert _run(TasksAction, ["p-1"], _client_answering(200)) == 130

    assert capsys.readouterr().err == "\n\n"


SIGNALS = pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM], ids=["SIGINT", "SIGTERM"])


@SIGNALS
def test_an_interrupt_where_interrupts_land_at_waits_lands_at_the_next_wait(signum, interrupt_handlers):
    steps = []

    async def save() -> None:
        with interrupts_land_at_waits():
            signal.raise_signal(signum)
            steps.append("noted")
        steps.append("left the block")
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            steps.append("interrupted at the wait")
            raise

    with pytest.raises(KeyboardInterrupt):
        _run_loop(save)

    assert steps == ["noted", "left the block", "interrupted at the wait"]


@SIGNALS
def test_an_interrupt_where_interrupts_land_at_waits_still_ends_a_task_that_never_waits_again(
    signum, interrupt_handlers
):
    steps = []

    async def save() -> None:
        with interrupts_land_at_waits():
            signal.raise_signal(signum)
        steps.append("returned")

    with pytest.raises(KeyboardInterrupt):
        _run_loop(save)

    assert steps == ["returned"]


@pytest.mark.parametrize(
    ("first", "second"),
    [(signal.SIGTERM, signal.SIGTERM), (signal.SIGINT, signal.SIGINT), (signal.SIGINT, signal.SIGTERM)],
    ids=["SIGTERM twice", "SIGINT twice", "SIGINT then SIGTERM"],
)
def test_a_second_interrupt_where_interrupts_land_at_waits_raises_at_once(first, second, interrupt_handlers, recwarn):
    """From Python 3.11, asyncio.run takes Ctrl-C itself; a SIGTERM after it raises all the same."""
    steps = []

    async def save() -> None:
        with interrupts_land_at_waits():
            signal.raise_signal(first)
            steps.append("first held")
            try:
                signal.raise_signal(second)
            except KeyboardInterrupt:
                steps.append("second raised")
                raise

    with pytest.raises(KeyboardInterrupt):
        _run_loop(save)
    gc.collect()

    assert steps == ["first held", "second raised"]
    assert [str(w.message) for w in recwarn if "never awaited" in str(w.message)] == []


def test_where_interrupts_land_at_waits_a_handler_of_the_callers_own_is_left_alone_and_the_rest_restored(
    interrupt_handlers,
):
    def own(signum: int, frame: object) -> None:
        pass

    signal.signal(signal.SIGTERM, own)
    seen = []

    async def save() -> None:
        before = signal.getsignal(signal.SIGINT)
        with interrupts_land_at_waits():
            seen.append(signal.getsignal(signal.SIGTERM))
        seen.append(signal.getsignal(signal.SIGINT) is before)

    _run_loop(save)

    assert seen == [own, True]
    assert signal.getsignal(signal.SIGTERM) is own


def test_where_interrupts_land_at_waits_nothing_changes_outside_the_main_thread(interrupt_handlers):
    failures: list[BaseException] = []

    async def save() -> None:
        with interrupts_land_at_waits():
            await asyncio.sleep(0)

    def run() -> None:
        try:
            _run_loop(save)
        except BaseException as e:
            failures.append(e)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(timeout=30)

    assert failures == []
    assert signal.getsignal(signal.SIGTERM) is signal.default_int_handler


def test_the_loop_runs_a_name_lookup_in_a_daemon_thread_and_returns_what_it_returns_or_raises(monkeypatch):
    threads = []

    def lookup(host, *args, **kwargs):
        threads.append(threading.current_thread())
        if host == "missing.invalid":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    async def resolve():
        loop = asyncio.get_running_loop()
        with pytest.raises(socket.gaierror):
            await asyncio.wait_for(loop.getaddrinfo("missing.invalid", 443), 10)
        return await asyncio.wait_for(loop.getaddrinfo("found.invalid", 443), 10)

    assert _run_loop(resolve) == [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]
    assert [thread.daemon for thread in threads] == [True, True]


@pytest.mark.skipif(os.name == "nt", reason="asyncio's self-pipe on Windows is a TCP connection")
def test_the_loop_takes_a_threads_result_when_the_wake_up_the_thread_sends_is_refused():
    real_send = socket.socket.send

    # As a sandbox that blocks sendto refuses it on asyncio's self-pipe.
    def send(sock, *args):
        if sock.family == socket.AF_UNIX:
            raise PermissionError(errno.EPERM, "Operation not permitted")
        return real_send(sock, *args)

    async def wait_for_a_thread() -> float:
        # Undone before the run ends, whose own wake-up would otherwise be refused too.
        with pytest.MonkeyPatch.context() as refusing:
            refusing.setattr(socket.socket, "send", send)
            started = time.monotonic()
            # The wait's own timeout would wake the loop at 10 s.
            await asyncio.wait_for(asyncio.get_running_loop().run_in_executor(None, time.sleep, 0.2), 10)
            return time.monotonic() - started

    assert _run_loop(wait_for_a_thread) < 5


_STALLED_LOOKUP = """
import socket, threading
from aristotlelib import api_request
socket.getaddrinfo = lambda *args, **kwargs: threading.Event().wait()
api_request.CONNECTION_DEADLINE_SECONDS = 0.2
"""

_REFUSED_WAKE_UP = """
import errno, socket, time
real_send = socket.socket.send
def send(sock, *args):
    if sock.family == socket.AF_UNIX:
        raise PermissionError(errno.EPERM, "Operation not permitted")
    return real_send(sock, *args)
def getaddrinfo(*args, **kwargs):
    time.sleep(0.05)
    raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
socket.socket.send = send
socket.getaddrinfo = getaddrinfo
"""

_RUN_THE_CLI = """
import sys
from aristotlelib import api_request
from aristotlelib.cli.controller import main
api_request.RETRY_ATTEMPTS = 2
api_request.RETRY_BACKOFF_SECONDS = 0
sys.exit(main())
"""


@pytest.mark.parametrize(
    ("sandbox", "error", "detail"),
    [
        pytest.param(_STALLED_LOOKUP, "ConnectTimeout", r"No connection within 0\.2 s", id="stalled"),
        pytest.param(
            _REFUSED_WAKE_UP,
            "ConnectError",
            r"\[Errno -?\d+\] Temporary failure in name resolution",
            id="wake-up refused",
            marks=pytest.mark.skipif(os.name == "nt", reason="asyncio's self-pipe on Windows is a TCP connection"),
        ),
    ],
)
def test_a_command_whose_name_lookups_fail_in_a_sandbox_exits_3_with_the_error(sandbox, error, detail, tmp_path):
    # Out of the tests' network guard: no proxy, the system's included, and a host no resolver finds. No CA bundle
    # either, which is logged.
    unset = set(api_request.CA_BUNDLE_VARIABLES)
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy") and k not in unset}
    scratch = str(tmp_path)
    env.update(NO_PROXY="*", ARISTOTLE_WEB_URL="https://aristotle.invalid", ARISTOTLE_API_KEY="test-key")
    env.update(HOME=scratch, XDG_CONFIG_HOME=scratch, APPDATA=scratch)
    command = [sys.executable, "-c", sandbox + _RUN_THE_CLI, "list", "--limit", "1"]

    run = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)

    assert (run.returncode, run.stdout) == (EXIT_INFRASTRUCTURE_ERROR, "")
    failure = f"{error} on GET /project"
    # Two attempts, each well inside the 10 s connect timeout.
    assert re.fullmatch(
        rf"Retrying in 0\.0 s after {failure}: {detail}\nERROR - {failure} after 2 attempts over [0-5] s: {detail}\n",
        run.stderr,
    ), run.stderr


def test_a_command_run_off_the_main_thread_leaves_sigterm_alone():
    finished = []

    def run() -> None:
        _run(TasksAction, ["p-1"], _client_answering(200))
        finished.append(True)

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(30)

    # signal.signal raises ValueError outside the main thread.
    assert finished == [True]


def _read_prompt(argv: list[str]) -> str:
    parser = argparse.ArgumentParser(prog="aristotle submit")
    add_prompt_arguments(parser, "Instructions to Aristotle")
    return read_prompt(parser, parser.parse_args(argv))


def test_a_prompt_file_is_read_as_utf8_text_without_the_newlines_it_ends_with(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_bytes("\ufeffProve that é holds.\r\n\r\nKeep the lemma names.\r\n\r\n".encode())

    assert _read_prompt(["--prompt-file", str(path)]) == "Prove that é holds.\n\nKeep the lemma names."


def test_a_prompt_file_of_minus_is_refused_at_a_terminal_which_cuts_a_long_line_short(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", Mock(isatty=Mock(return_value=True)))

    with pytest.raises(SystemExit) as exited:
        _read_prompt(["--prompt-file", "-"])

    assert exited.value.code == 2
    assert "--prompt-file -: stdin is a terminal, which cuts a long line short; pipe the prompt in" in (
        capsys.readouterr().err
    )


def test_a_prompt_file_in_utf16_with_a_bom_is_read_as_powershell_writes_it(tmp_path):
    path = tmp_path / "prompt.txt"
    path.write_bytes("Prove that ∀ x ≤ 3 holds.\r\n".encode("utf-16"))

    assert _read_prompt(["--prompt-file", str(path)]) == "Prove that ∀ x ≤ 3 holds."


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        ([], "a prompt is required, as an argument or with --prompt-file"),
        (["Prove it", "--prompt-file", "-"], "give the prompt as an argument or with --prompt-file, not both"),
    ],
    ids=["neither", "both"],
)
def test_the_prompt_comes_from_the_argument_or_the_file_and_not_both(argv, error, capsys):
    with pytest.raises(SystemExit) as exited:
        _read_prompt(argv)

    assert exited.value.code == 2
    assert f"aristotle submit: error: {error}" in capsys.readouterr().err


def test_a_prompt_file_that_cannot_be_read_is_a_usage_error(tmp_path, capsys):
    not_utf8 = tmp_path / "latin1.txt"
    not_utf8.write_bytes("Prouvez que é tient.".encode("latin-1"))
    utf32 = tmp_path / "utf32.txt"
    utf32.write_bytes("Prove it.".encode("utf-32"))

    for path, error in [
        (tmp_path / "missing.txt", "could not be read"),
        (tmp_path, "could not be read"),
        (not_utf8, "is not UTF-8 text"),
        (utf32, "is not UTF-8 text"),
    ]:
        with pytest.raises(SystemExit) as exited:
            _read_prompt(["--prompt-file", str(path)])

        assert exited.value.code == 2
        assert f"error: --prompt-file: {path} {error}" in capsys.readouterr().err


def test_a_prompt_file_of_minus_with_no_stdin_is_a_usage_error(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", None)

    with pytest.raises(SystemExit) as exited:
        _read_prompt(["--prompt-file", "-"])

    assert exited.value.code == 2
    assert "error: --prompt-file -: there is no stdin to read" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("action_cls", "argv"),
    [
        (SubmitAction, [""]),
        (ListAction, ["--limit", "0"]),
        (TasksAction, ["p-1", "--limit", "0"]),
        (ShowAction, ["p-1", "--destination", "out/"]),
        (ContinueAction, ["p-1", "   "]),
        (QuestionsAction, ["p-1", "--answer", "q-1=yes", "--answer", "q-1=no"]),
        (CancelAction, []),
        (ReviewAction, ["--scope", "paths"]),
        (ReviewAction, ["--scope", "all", "--path", "rtl/*.sv"]),
    ],
    ids=["submit", "list", "tasks", "show", "continue", "questions", "cancel", "review paths", "review all"],
)
def test_bad_input_ends_the_command_before_a_key_is_looked_for_or_a_login_offered(action_cls, argv):
    parser = argparse.ArgumentParser()
    action = action_cls(parser.add_subparsers())
    action.add_arguments()

    with patch.object(APIAction, "validate") as validate:
        try:
            code = action.run(action.parser.parse_args(argv, _top_level()))
        except SystemExit as exited:
            code = exited.code

    assert code == 2
    validate.assert_not_called()


@pytest.mark.parametrize(
    "argv",
    [[], ["--scope", "paths", "--path", "rtl/*.sv"], ["--scope", "changed", "--path", "rtl/*.sv"], ["--scope", "all"]],
    ids=["default scope", "paths", "changed narrowed", "all"],
)
def test_review_takes_arguments_its_scope_agrees_with_before_the_key(argv):
    parser = argparse.ArgumentParser()
    action = ReviewAction(parser.add_subparsers())
    action.add_arguments()

    assert action.preflight(action.parser.parse_args(argv, _top_level())) is None


def _proposed(day: int):
    return make_declaration(f"Spec.Day{day}").model_copy(update={"created_at": datetime(2026, 1, day)})


def _created(day: int) -> AgentTask:
    return Mock(spec=AgentTask, status=TaskStatus.COMPLETE, created_at=datetime(2026, 1, day))


async def test_fetch_tasks_lists_nothing_without_properties_or_when_the_latest_task_predates_every_one():
    latest = _created(2)

    with patch.object(Project, "from_id") as from_id:
        assert await fetch_tasks("project-1", [], latest) == [latest]
        assert await fetch_tasks("project-1", [_proposed(2), _proposed(3)], latest) == [latest]
        assert await fetch_tasks("project-1", [], None) == []

    from_id.assert_not_called()


async def test_fetch_tasks_pages_back_to_the_task_running_when_the_oldest_property_was_created():
    pages = {None: ([_created(9), _created(7)], "k1"), "k1": ([_created(5), _created(3)], "k2"), "k2": ([], None)}
    project = Mock(spec=Project, conversation=False)
    project.get_tasks = AsyncMock(side_effect=lambda pagination_key, limit: pages[pagination_key])

    with patch.object(Project, "from_id", AsyncMock(return_value=project)):
        tasks = await fetch_tasks("project-1", [_proposed(8), _proposed(4)], _created(9))

    assert [t.created_at.day for t in tasks] == [9, 7, 5, 3]
    assert [c.kwargs for c in project.get_tasks.await_args_list] == [
        {"pagination_key": None, "limit": 100},
        {"pagination_key": "k1", "limit": 100},
    ]


async def test_fetch_tasks_raises_when_listing_fails_on_any_page():
    project = Mock(spec=Project, conversation=False)
    project.get_tasks = AsyncMock(side_effect=[([_created(9)], "k1"), AristotleAPIError("down", status_code=500)])

    with patch.object(Project, "from_id", AsyncMock(return_value=project)), pytest.raises(AristotleAPIError):
        await fetch_tasks("project-1", [_proposed(4)])
    with (
        patch.object(Project, "from_id", AsyncMock(side_effect=AristotleAPIError("down", status_code=500))),
        pytest.raises(AristotleAPIError),
    ):
        await fetch_tasks("project-1", [_proposed(4)])


WEB_LINK = "Open in Aristotle Web: https://aristotle.harmonic.fun/projects/project-123"
PROPERTIES_HINT = "See each property with:\n  aristotle properties project-123"


def test_at_a_terminal_the_ci_setup_hint_writes_the_current_folders_manifest_from_the_project(checkout, watched):
    assert ci_setup_hint("project-123", Path()) == ci_setup_line("project-123")


def test_the_ci_setup_hint_names_another_folder_as_it_was_given(checkout, watched):
    assert ci_setup_hint("project-123", Path("rtl")) == ci_setup_line("project-123", "rtl")


def test_the_ci_setup_hint_names_no_folder_for_the_current_one_however_it_was_given(checkout, watched):
    assert ci_setup_hint("project-123", checkout) == ci_setup_line("project-123")
    assert ci_setup_hint("project-123", Path("rtl", "..")) == ci_setup_line("project-123")


@pytest.mark.parametrize(
    ("stdout", "stderr"), [(False, True), (True, False), (False, False)], ids=["stdout", "stderr", "both"]
)
def test_piped_output_gets_no_ci_setup_hint_and_looks_for_no_manifest(checkout, watched, stdout, stderr):
    on_stdout, on_stderr = watched
    on_stdout.return_value, on_stderr.return_value = stdout, stderr

    with (
        patch.object(local_file_utils, "enclosing_repository") as enclosing_repository,
        patch.object(scope, "local_root") as local_root,
    ):
        assert ci_setup_hint("project-123", Path()) is None

    enclosing_repository.assert_not_called()
    local_root.assert_not_called()


@pytest.mark.parametrize("held", ["rtl", "."], ids=["in the folder", "above it, in the repository"])
def test_no_ci_setup_hint_once_aristotle_ci_run_from_the_folder_finds_a_manifest(checkout, watched, held):
    (checkout / held / "aristotle.toml").write_text("")

    assert ci_setup_hint("project-123", Path("rtl")) is None


def test_a_link_named_aristotle_toml_is_a_manifest_as_aristotle_ci_finds_one(checkout, watched):
    try:
        (checkout / "aristotle.toml").symlink_to(checkout / "missing.toml")
    except OSError:
        pytest.skip("this platform cannot create symlinks")

    assert ci_setup_hint("project-123", Path()) is None


def test_a_manifest_above_the_repository_leaves_the_ci_setup_hint(tmp_path, monkeypatch, watched):
    (tmp_path / "aristotle.toml").write_text("")
    (tmp_path / "repo").mkdir()
    git(tmp_path / "repo", "init", "-q")
    monkeypatch.chdir(tmp_path / "repo")

    assert ci_setup_hint("project-123", Path()) == ci_setup_line("project-123")


def test_a_folder_in_no_git_repository_gets_no_ci_setup_hint(tmp_path, monkeypatch, watched):
    monkeypatch.chdir(tmp_path)

    assert ci_setup_hint("project-123", Path()) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows can't remove the working directory")
def test_a_working_directory_removed_during_the_run_gets_no_ci_setup_hint(checkout, monkeypatch, watched):
    monkeypatch.chdir(checkout / "rtl")
    (checkout / "rtl").rmdir()

    assert ci_setup_hint("project-123", Path()) is None


@pytest.mark.parametrize(
    ("status", "next_steps"),
    [
        (TaskStatus.COMPLETE, [WEB_LINK, PROPERTIES_HINT, ci_setup_line("project-123")]),
        (TaskStatus.COMPLETE_WITH_ERRORS, [WEB_LINK, PROPERTIES_HINT]),
        (TaskStatus.OUT_OF_BUDGET, [WEB_LINK]),
        (TaskStatus.FAILED, [WEB_LINK]),
        (TaskStatus.CANCELED, [WEB_LINK]),
    ],
    ids=["complete", "review suggested", "out of budget", "failed", "cancelled"],
)
def test_only_a_run_that_completed_in_full_ends_with_the_ci_setup_hint(checkout, watched, caplog, status, next_steps):
    caplog.set_level(logging.INFO)

    log_next_steps(Mock(project_id="project-123", status=status), [make_declaration()], Path())

    assert caplog.messages == next_steps


@pytest.mark.parametrize(
    ("properties", "folder", "next_steps"),
    [
        ([], Path(), [WEB_LINK]),
        (None, Path(), [WEB_LINK]),
        ([make_declaration(status=DeclarationStatus.REMOVED)], Path(), [WEB_LINK, PROPERTIES_HINT]),
        ([make_declaration()], None, [WEB_LINK, PROPERTIES_HINT]),
    ],
    ids=["no properties", "properties unknown", "only withdrawn ones", "no folder"],
)
def test_a_complete_run_without_a_property_to_copy_or_a_folder_gets_no_ci_setup_hint(
    checkout, watched, caplog, properties, folder, next_steps
):
    """`aristotle ci setup --from` copies only the properties Aristotle didn't withdraw, and writes nothing without."""
    caplog.set_level(logging.INFO)

    log_next_steps(Mock(project_id="project-123", status=TaskStatus.COMPLETE), properties, folder)

    assert caplog.messages == next_steps


def test_a_withdrawn_property_beside_one_that_stands_leaves_the_ci_setup_hint(checkout, watched, caplog):
    caplog.set_level(logging.INFO)
    properties = [make_declaration("Spec.Gone", DeclarationStatus.REMOVED), make_declaration("Spec.Holds")]

    log_next_steps(Mock(project_id="project-123", status=TaskStatus.COMPLETE), properties, Path())

    assert caplog.messages == [WEB_LINK, PROPERTIES_HINT, ci_setup_line("project-123")]


TEAMMATES_ID = "9be41d07-6c2a-4f3e-b5d6-1a8c7e9f2b40"


def _teammates(read_only: bool = True, owner_initials: str | None = None, can_archive: bool = False) -> Project:
    """A project of the caller's organization, as a read by its id gives it, someone else's unless not ``read_only``."""
    return Project(
        project_id=TEAMMATES_ID,
        status=ProjectStatus.IDLE,
        created_at=datetime(2026, 12, 1),
        last_updated=datetime(2026, 12, 1),
        description="fifo",
        has_input=True,
        has_files=True,
        read_only=read_only,
        owner_initials=owner_initials,
        can_archive=can_archive,
    )


@pytest.mark.parametrize(
    ("project", "change", "admins", "says"),
    [
        (
            _teammates(owner_initials="AL"),
            "rename it",
            False,
            " (AL's), but only its owner can rename it, with a key from its organization.",
        ),
        (_teammates(), "rename it", False, ", but only its owner can rename it, with a key from its organization."),
        (None, "rename it", False, ", but only its owner can rename it, with a key from its organization."),
        (
            _teammates(owner_initials="AL"),
            "delete it",
            True,
            " (AL's), but only its owner or an admin of its organization can delete it, with a key from its "
            "organization.",
        ),
    ],
    ids=["by initials", "no initials", "no project", "admins too"],
)
def test_a_refused_change_says_whose_project_it_is_and_that_only_its_owner_can_make_it(project, change, admins, says):
    """The wording holds as well for the caller's own project read with a key from another organization."""
    assert not_yours(TEAMMATES_ID, project, change, admins=admins) == f"You can read project {TEAMMATES_ID}{says}"


@pytest.mark.parametrize("can_archive", [False, True], ids=["a member", "an admin"])
async def test_a_refusal_reads_the_project_to_name_its_owners_initials(can_archive):
    """Only the owner can rename a project, whoever may archive it."""
    read = AsyncMock(return_value=_teammates(owner_initials="AL", can_archive=can_archive))

    with patch.object(Project, "from_id", read):
        says = await refused_change(TEAMMATES_ID, "rename")

    assert says == (
        f"You can read project {TEAMMATES_ID} (AL's), but only its owner can rename it, with a key from its "
        "organization."
    )
    read.assert_awaited_once_with(TEAMMATES_ID)


@pytest.mark.parametrize(
    "read",
    [
        AsyncMock(side_effect=AristotleNotFoundError("project", TEAMMATES_ID, 403)),
        AsyncMock(side_effect=AristotleAPIError("API request failed with status 503", 503)),
        AsyncMock(return_value=_teammates(read_only=False)),
        AsyncMock(return_value=_teammates(owner_initials="AL", can_archive=True)),
    ],
    ids=["can't be read", "read failed", "yours", "an admin's"],
)
async def test_a_refusal_of_a_project_the_caller_cant_read_owns_or_administers_says_it_isnt_found_or_isnt_theirs(read):
    with patch.object(Project, "from_id", read):
        says = await refused_change(TEAMMATES_ID, "unarchive", admins=True)

    assert says == f"Project {TEAMMATES_ID} not found, or not yours to unarchive."


async def test_the_read_after_a_refusal_retries_quietly(api_server, caplog):
    caplog.set_level(logging.DEBUG)
    api_server(*[httpx.Response(503, json={"detail": "Service Unavailable"})] * api_request.RETRY_ATTEMPTS)

    says = await refused_change(TEAMMATES_ID, "rename")

    assert says == f"Project {TEAMMATES_ID} not found, or not yours to rename."
    assert [r.message for r in caplog.records if r.levelno >= logging.WARNING] == []
    assert any(r.message.startswith(f"Project {TEAMMATES_ID} couldn't be read: ") for r in caplog.records)
