"""Tests for aristotlelib.cli.update_notice: the line a command ends with when a newer release of the CLI is out."""

import contextlib
import errno
import io
import json
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
import pytest

from aristotlelib import api_request, credentials, shell
from aristotlelib.ci import context
from aristotlelib.cli import update_notice, version
from aristotlelib.cli.ci_setup import SetupAction
from aristotlelib.cli.command.ci import CIAction
from aristotlelib.cli.command.list import ListAction
from aristotlelib.cli.command.review import ReviewAction
from aristotlelib.cli.controller import main

UV_TOOL_NOTICE = "Aristotle CLI 3.8.0 is out (you have 3.7.0). Update with: uv tool upgrade aristotlelib"
NEWER = "999.0.0"
"""A release newer than any this CLI will be, for the CLI run as a process."""


CI_SYSTEMS = ("GITLAB_CI", "BUILDKITE", "CIRCLECI", "TF_BUILD", *context._JENKINS_VARIABLES)
"""The variables that name a CI system but GitHub's, which the autouse not_on_github clears."""


def receipt(requirement: str) -> str:
    """A uv tool's receipt whose one requirement is ``requirement``, an inline table."""
    return f"[tool]\nrequirements = [{requirement}]\n"


@pytest.fixture(autouse=True)
def machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A command of a CLI of version 3.7.0 installed as `uv tool install "aristotlelib>=3"`, outside CI, with the notice
    on, and a config folder of its own that doesn't exist yet, which it returns."""
    tool = tmp_path / "tools" / "aristotlelib"
    tool.mkdir(parents=True)
    (tool / "uv-receipt.toml").write_text(receipt('{ name = "aristotlelib", specifier = ">=3" }'), encoding="utf-8")
    monkeypatch.setattr(update_notice, "sys", SimpleNamespace(prefix=str(tool), executable=sys.executable))
    monkeypatch.setattr(update_notice, "get_version", lambda: "3.7.0")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "config"))
    for name in ("CI", update_notice.SILENCE_VARIABLE, *CI_SYSTEMS):
        monkeypatch.delenv(name, raising=False)
    api_request.set_surface("cli")
    return credentials.config_dir()


@pytest.fixture(autouse=True)
def info_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)


def named(release: str) -> None:
    """Have an answer name ``release`` as the newest release of the CLI."""
    api_request._note_latest_cli_version(httpx.Response(200, headers={api_request.LATEST_CLI_VERSION_HEADER: release}))


def state_file(config: Path) -> Path:
    return config / update_notice.STATE_FILENAME


def record(config: Path, shown_at: object) -> None:
    """Write the state file as if the notice showed at ``shown_at``, a datetime, or with that JSON value."""
    config.mkdir(parents=True, exist_ok=True)
    value = shown_at.isoformat() if isinstance(shown_at, datetime) else shown_at
    state_file(config).write_text(json.dumps({"shown_at": value}), encoding="utf-8")


def test_a_newer_release_shows_the_notice_once_and_records_when(machine, caplog):
    named("3.8.0")
    before = datetime.now(timezone.utc)

    update_notice.show()
    update_notice.show()

    assert caplog.messages == [UV_TOOL_NOTICE]
    shown_at = datetime.fromisoformat(json.loads(state_file(machine).read_text(encoding="utf-8"))["shown_at"])
    assert before <= shown_at <= datetime.now(timezone.utc)


def test_no_release_named_shows_nothing_and_writes_nothing(machine, caplog):
    update_notice.show()

    assert caplog.messages == []
    assert not machine.exists()


@pytest.mark.parametrize(
    ("latest", "own", "newer"),
    [
        ("3.8.0", "3.7.0", True),
        ("3.7.1", "3.7.0", True),
        ("3.10.0", "3.9.0", True),
        ("4", "3.99.99", True),
        ("3.7.0", "3.7.0", False),
        ("3.7", "3.7.0", False),
        ("3.7.0", "3.7", False),
        ("3.6.0", "3.7.0", False),
        ("3.7.0", "3.7.0rc1", True),
        ("3.7.0", "3.7.0a1", True),
        ("3.7.0", "3.7.0b2", True),
        ("3.7.0", "3.7.0.dev0", True),
        ("3.7.0", "3.7.0rc1.dev2", True),
        ("3.8.0", "3.7.0rc1", True),
        ("3.7.0", "3.8.0rc1", False),
        ("3.7.0", "3.7.0.post1", False),
        ("3.7.0", "3.7.0.post1.dev0", False),
        ("3.7.0", "unknown", False),
        ("3.7.0", "3.7.0+local", False),
        ("3.7.0", "", False),
        ("v3.8.0", "3.7.0", False),
        ("3.8.0rc1", "3.7.0", False),
    ],
)
def test_releases_compare_by_their_numbers_and_a_pre_release_comes_before_its_release(latest, own, newer):
    assert update_notice.newer_release(latest, own) is newer


@pytest.mark.parametrize(
    ("latest", "own"),
    [("3.7.0", "3.7.0"), ("3.6.0", "3.7.0"), ("3.7.0", "3.7.0.post1"), ("3.8.0", "unknown")],
    ids=["equal", "older", "post-release", "unknown own version"],
)
def test_a_release_no_newer_than_this_cli_shows_nothing(latest, own, monkeypatch, machine, caplog):
    monkeypatch.setattr(update_notice, "get_version", lambda: own)
    named(latest)

    update_notice.show()

    assert caplog.messages == []
    assert not machine.exists()


UPGRADE = "uv tool upgrade aristotlelib"
INSTALL = 'uv tool install "aristotlelib>=3.8.0"'
LOWER_BOUND = receipt('{ name = "aristotlelib", specifier = ">=3" }')
HARMLESS_OPTIONS = """
[tool.options]
prerelease = "allow"
index-strategy = "unsafe-best-match"
keyring-provider = "subprocess"
link-mode = "copy"
compile-bytecode = true
index = [{ url = "https://mirror.example/simple", explicit = false, default = true, format = "simple", authenticate = "auto" }]
index-url = "https://mirror.example/simple"
find-links = ["https://wheels.example/"]
"""
"""Every option a receipt may hold that can't hold the tool back, as uv writes each."""
EXTRA_INDEX = '{ url = "https://extra.example/simple", explicit = false, default = false, format = "simple", authenticate = "auto" }'
"""An index entry as `uv tool install --index` writes it, which uv reads before the default index."""


@pytest.mark.parametrize(
    ("marker", "content", "own", "command"),
    [
        ("uv-receipt.toml", LOWER_BOUND, "3.7.0", UPGRADE),
        ("uv-receipt.toml", LOWER_BOUND, "3.8.0rc1", INSTALL),
        ("uv-receipt.toml", LOWER_BOUND, "3.7.0.dev0", INSTALL),
        ("uv-receipt.toml", LOWER_BOUND, "3.7.0.post1", UPGRADE),
        ("pipx_metadata.json", "{}", "3.7.0", "pipx upgrade aristotlelib"),
        ("pipx_metadata.json", "{}", "3.8.0rc1", "pipx upgrade aristotlelib"),
        (None, None, "3.7.0", "/srv/venv/bin/python -m pip install --upgrade aristotlelib"),
    ],
    ids=["uv tool", "uv tool, release candidate", "uv tool, development", "uv tool, post", "pipx", "pipx, rc", "pip"],
)
def test_the_command_upgrades_the_cli_as_it_was_installed(marker, content, own, command, monkeypatch, tmp_path, caplog):
    environment = tmp_path / "environment"
    environment.mkdir()
    if marker is not None:
        (environment / marker).write_text(content, encoding="utf-8")
    monkeypatch.setattr(
        update_notice, "sys", SimpleNamespace(prefix=str(environment), executable="/srv/venv/bin/python")
    )
    monkeypatch.setattr(update_notice, "get_version", lambda: own)
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == [f"Aristotle CLI 3.8.0 is out (you have {own}). Update with: {command}"]


@pytest.mark.parametrize(
    ("content", "command"),
    [
        (receipt('{ name = "aristotlelib" }'), UPGRADE),
        (receipt('{ name = "aristotlelib", specifier = ">3.0" }'), UPGRADE),
        (receipt('{ name = "aristotlelib", specifier = ">=3, >3.5" }'), UPGRADE),
        (receipt('{ name = "aristotlelib", specifier = ">=3", index = "https://pypi.example/simple" }'), UPGRADE),
        (receipt('{ name = "aristotlelib", specifier = ">=3" }, { name = "other" }'), UPGRADE),
        (LOWER_BOUND + HARMLESS_OPTIONS, UPGRADE),
        (
            receipt(
                '{ name = "aristotlelib", extras = ["cli"], marker = "python_full_version >= \'3.11\'", specifier = ">=3" }'
            ),
            UPGRADE,
        ),
        (LOWER_BOUND + '\n[tool.options]\nresolution = "highest"\n', UPGRADE),
        (LOWER_BOUND + "constraints = []\n", UPGRADE),
        (LOWER_BOUND + f'\n[tool.options]\nindex-strategy = "unsafe-best-match"\nindex = [{EXTRA_INDEX}]\n', UPGRADE),
        (
            LOWER_BOUND
            + '\n[tool.options]\nindex-strategy = "unsafe-best-match"\nextra-index-url = ["https://extra.example/simple"]\n',
            UPGRADE,
        ),
        (receipt('{ name = "aristotlelib", specifier = "==3.7.0" }'), INSTALL),
        (receipt('{ name = "aristotlelib", specifier = ">=3, <3.8" }'), INSTALL),
        (receipt('{ name = "aristotlelib", specifier = "~=3.7" }'), INSTALL),
        (receipt('{ name = "aristotlelib", directory = "/src/aristotle" }'), INSTALL),
        (receipt('{ name = "aristotlelib", git = "https://github.com/harmonic-ai/aristotle" }'), INSTALL),
        (receipt('{ name = "aristotlelib", url = "https://example.com/aristotlelib.whl" }'), INSTALL),
        (receipt('{ name = "aristotlelib", specifier = 3 }'), INSTALL),
        (receipt('{ name = "other" }'), INSTALL),
        (receipt('{ name = "other" }, { name = "aristotlelib" }'), INSTALL),
        (LOWER_BOUND + '\n[tool.options]\nextra-index-url = ["https://extra.example/simple"]\n', INSTALL),
        (LOWER_BOUND + f"\n[tool.options]\nindex = [{EXTRA_INDEX}]\n", INSTALL),
        (LOWER_BOUND + '\n[tool.options]\nindex = [{ url = "https://extra.example/simple" }]\n', INSTALL),
        (LOWER_BOUND + f'\n[tool.options]\nindex-strategy = "unsafe-first-match"\nindex = [{EXTRA_INDEX}]\n', INSTALL),
        (LOWER_BOUND + "\n[tool.options]\nindex = 3\n", INSTALL),
        (LOWER_BOUND + '\n[tool.options]\nindex = ["https://mirror.example/simple"]\n', INSTALL),
        ("x = 1\n", INSTALL),
        ('tool = "x"\n', INSTALL),
        ('[tool]\nrequirements = ["aristotlelib"]\n', INSTALL),
        (LOWER_BOUND + 'constraints = [{ name = "aristotlelib", specifier = "<3.8" }]\n', INSTALL),
        (LOWER_BOUND + 'overrides = [{ name = "httpx", specifier = "<0.28" }]\n', INSTALL),
        (LOWER_BOUND + '\n[tool.options]\nexclude-newer = "2026-12-01T00:00:00Z"\n', INSTALL),
        (
            LOWER_BOUND + '\n[tool.options]\nexclude-newer-package = { aristotlelib = "2026-12-01T00:00:00Z" }\n',
            INSTALL,
        ),
        (LOWER_BOUND + '\n[tool.options]\nresolution = "lowest"\n', INSTALL),
        (LOWER_BOUND + '\n[tool.options]\nresolution = "lowest-direct"\n', INSTALL),
        (LOWER_BOUND + "\n[tool.options]\nno-index = true\n", INSTALL),
        (LOWER_BOUND + 'options = "allow"\n', INSTALL),
        ("[tool]\n", INSTALL),
        ("[tool]\nrequirements = []\n", INSTALL),
        ('[tool]\nrequirements = { name = "aristotlelib", specifier = ">=3" }\n', INSTALL),
        ("requirements = [", INSTALL),
        ("x = " + "[" * 100_000, INSTALL),
        ("\udcff", INSTALL),
    ],
    ids=[
        "any version",
        "above a version",
        "two lower bounds",
        "another index",
        "with another package",
        "harmless options",
        "extras and a marker",
        "the highest resolution",
        "no constraints",
        "an index before the default, best match",
        "an extra index, best match",
        "pinned",
        "capped below the release",
        "compatible release",
        "a folder",
        "git",
        "a URL",
        "a specifier that isn't text",
        "for another package",
        "another package's tool",
        "an extra index",
        "an index before the default",
        "an index entry without default",
        "an index before the default, first match",
        "an index that isn't a list",
        "an index entry that isn't a table",
        "no tool table",
        "a tool that isn't a table",
        "a requirement that isn't a table",
        "a constraint",
        "an override",
        "a date limit",
        "a date limit for the package",
        "the lowest resolution",
        "the lowest direct resolution",
        "no index",
        "options that aren't a table",
        "no requirements",
        "an empty list of requirements",
        "requirements that aren't a list",
        "not TOML",
        "nested past the parser's limit",
        "not UTF-8",
    ],
)
def test_a_uv_tool_gets_uv_tool_install_wherever_uv_tool_upgrade_would_leave_it(
    content, command, monkeypatch, tmp_path
):
    environment = tmp_path / "environment"
    environment.mkdir()
    (environment / "uv-receipt.toml").write_bytes(content.encode("utf-8", "surrogateescape"))
    monkeypatch.setattr(update_notice, "sys", SimpleNamespace(prefix=str(environment), executable=sys.executable))

    assert update_notice.upgrade_command("3.8.0", "3.7.0") == command


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="Windows and root read a file whatever its mode")
def test_a_uv_tool_whose_receipt_cant_be_opened_gets_uv_tool_install(monkeypatch, tmp_path):
    environment = tmp_path / "environment"
    environment.mkdir()
    receipt_path = environment / "uv-receipt.toml"
    receipt_path.write_text(LOWER_BOUND, encoding="utf-8")
    receipt_path.chmod(0)
    monkeypatch.setattr(update_notice, "sys", SimpleNamespace(prefix=str(environment), executable=sys.executable))

    try:
        assert update_notice.upgrade_command("3.8.0", "3.7.0") == INSTALL
    finally:
        receipt_path.chmod(0o600)


@pytest.mark.parametrize(
    ("os_name", "executable", "shown"),
    [
        ("posix", "/home/a user/.venv/bin/python", "'/home/a user/.venv/bin/python'"),
        ("posix", "/usr/bin/python3", "/usr/bin/python3"),
        ("nt", r"C:\Users\ana\proj\.venv\Scripts\python.exe", r"C:\Users\ana\proj\.venv\Scripts\python.exe"),
        ("nt", r"C:\Program Files\Python312\python.exe", r'"C:\Program Files\Python312\python.exe"'),
        ("nt", "", "python"),
    ],
    ids=["posix, a space", "posix, plain", "windows, plain", "windows, a space", "no executable"],
)
def test_pip_runs_by_this_environments_python_quoted_for_the_shell(os_name, executable, shown, monkeypatch, tmp_path):
    monkeypatch.setattr(update_notice, "sys", SimpleNamespace(prefix=str(tmp_path), executable=executable))
    monkeypatch.setattr("aristotlelib.shell.os.name", os_name)

    assert update_notice.upgrade_command("3.8.0", "3.7.0") == f"{shown} -m pip install --upgrade aristotlelib"


@pytest.mark.parametrize(
    ("variable", "value", "quiet"),
    [
        ("CI", "true", True),
        ("CI", "1", True),
        ("CI", "false", False),
        ("CI", "0", False),
        ("CI", "", False),
        (update_notice.SILENCE_VARIABLE, "1", True),
        (update_notice.SILENCE_VARIABLE, "yes", True),
        (update_notice.SILENCE_VARIABLE, "FALSE", False),
        (update_notice.SILENCE_VARIABLE, "0", False),
    ],
)
def test_ci_and_the_silencing_variable_turn_the_notice_off(variable, value, quiet, monkeypatch, caplog):
    monkeypatch.setenv(variable, value)
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == ([] if quiet else [UV_TOOL_NOTICE])


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GITHUB_ACTIONS", "true"),
        ("GITLAB_CI", "true"),
        ("BUILDKITE", "true"),
        ("CIRCLECI", "true"),
        ("TF_BUILD", "True"),
        ("JENKINS_URL", "https://jenkins.example.com/"),
        ("JENKINS_NODE_COOKIE", "a1b2c3"),
    ],
)
def test_a_ci_system_that_names_itself_turns_the_notice_off_without_ci(variable, value, monkeypatch, caplog):
    monkeypatch.setenv(variable, value)
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == []


@pytest.mark.parametrize("surface", ["library", "ci", "action"])
def test_library_use_aristotle_ci_and_review_show_nothing(surface, machine, caplog):
    api_request.set_surface(surface)
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == []
    assert not machine.exists()


@pytest.mark.parametrize(
    ("shown_at", "shows"),
    [
        (timedelta(hours=-23, minutes=-59), False),
        (timedelta(hours=-24, seconds=-1), True),
        (timedelta(hours=1), True),
    ],
    ids=["within the day", "a day ago", "in the future"],
)
def test_the_notice_shows_once_a_day(shown_at, shows, machine, caplog):
    record(machine, datetime.now(timezone.utc) + shown_at)
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == ([UV_TOOL_NOTICE] if shows else [])
    recorded = datetime.fromisoformat(json.loads(state_file(machine).read_text(encoding="utf-8"))["shown_at"])
    now = datetime.now(timezone.utc)
    assert (now - timedelta(minutes=1) < recorded <= now) is shows


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"shown": "2026-12-09T00:00:00+00:00"}',
        '{"shown_at": 1}',
        '{"shown_at": "yesterday"}',
        "[" * 100_000,
    ],
    ids=["not json", "not an object", "no time", "not text", "not a time", "nested past the parser's limit"],
)
def test_a_state_file_that_cant_be_read_records_no_notice(content, machine, caplog):
    machine.mkdir(parents=True)
    state_file(machine).write_text(content, encoding="utf-8")
    named("3.8.0")

    update_notice.show()
    update_notice.show()

    assert caplog.messages == [UV_TOOL_NOTICE]
    assert "shown_at" in json.loads(state_file(machine).read_text(encoding="utf-8"))


def test_a_time_without_its_offset_records_no_notice(machine, caplog):
    record(machine, datetime.now(timezone.utc).replace(tzinfo=None).isoformat())
    named("3.8.0")

    update_notice.show()

    assert caplog.messages == [UV_TOOL_NOTICE]


def test_where_the_state_file_cant_be_written_the_notice_shows_after_every_command(monkeypatch, tmp_path, caplog):
    # The config folder can't be made where a file stands in for the folder above it.
    blocked = tmp_path / "blocked"
    blocked.write_text("", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(blocked))
    monkeypatch.setenv("APPDATA", str(blocked))
    named("3.8.0")

    update_notice.show()
    update_notice.show()

    assert caplog.messages == [UV_TOOL_NOTICE] * 2


def test_without_a_home_folder_the_notice_shows_after_every_command(monkeypatch, caplog):
    monkeypatch.setattr(credentials, "config_dir", Mock(side_effect=OSError("No home folder")))
    named("3.8.0")

    update_notice.show()
    update_notice.show()

    assert caplog.messages == [UV_TOOL_NOTICE] * 2


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps %APPDATA%'s access list")
def test_the_config_folder_the_state_file_makes_is_private(machine):
    named("3.8.0")

    update_notice.show()

    assert machine.stat().st_mode & 0o777 == 0o700


@pytest.fixture
def command(api_server, monkeypatch) -> Callable[..., int]:
    """Run ``aristotle <argv>``, whose one request gets ``answer``, then ``finish``; return its exit code."""

    def run(argv: list[str], answer: httpx.Response, finish: Callable[[], None] = lambda: None) -> int:
        monkeypatch.setattr("sys.argv", ["aristotle", *argv])
        # Else the first request of the tests says that it goes through the machine's proxy, or trusts its CA bundle.
        for name in (*api_request.PROXY_VARIABLES, *api_request.CA_BUNDLE_VARIABLES):
            monkeypatch.delenv(name, raising=False)
        api_server(answer)

        async def send_a_request(self, args):
            async with api_request.AristotleRequestClient() as client:
                await client.get("/project")
            finish()

        with contextlib.ExitStack() as stack:
            for action in (ListAction, SetupAction, CIAction, ReviewAction):
                stack.enter_context(patch.object(action, "preflight", return_value=None))
                stack.enter_context(patch.object(action, "run_action", send_a_request))
            return main()

    return run


def naming(release: str, status: int = 200) -> httpx.Response:
    """An answer of ``status``, a 404 with Aristotle's detail, whose header names ``release``."""
    body = {"detail": "Not found"} if status == 404 else {}
    return httpx.Response(status, json=body, headers={api_request.LATEST_CLI_VERSION_HEADER: release})


@pytest.mark.parametrize(
    ("argv", "shows"),
    [(["list"], True), (["ci", "setup"], True), (["ci"], False), (["review"], False)],
    ids=["list", "ci setup", "ci", "review"],
)
def test_a_command_ends_with_the_notice_but_ci_and_review(argv, shows, command, caplog):
    assert command(argv, naming("3.8.0")) == 0

    assert caplog.messages == ([UV_TOOL_NOTICE] if shows else [])


def test_a_command_that_fails_still_ends_with_the_notice(command, caplog):
    assert command(["list"], naming("3.8.0", 404)) == 4

    assert caplog.messages == ["API request failed with status 404: Not found", UV_TOOL_NOTICE]


def test_an_unexpected_error_keeps_its_traceback_and_still_ends_with_the_notice(command, capsys, caplog):
    def fail() -> None:
        raise RuntimeError("boom")

    assert command(["list"], naming("3.8.0"), fail) == 3

    assert capsys.readouterr().err.rstrip().endswith("RuntimeError: boom")
    assert caplog.messages == [UV_TOOL_NOTICE]


def test_a_command_ended_by_ctrl_c_still_ends_with_the_notice(command, caplog):
    def interrupt() -> None:
        raise KeyboardInterrupt

    assert command(["list"], naming("3.8.0"), interrupt) == 130

    assert caplog.messages == [UV_TOOL_NOTICE]


def test_a_command_that_ends_its_error_with_system_exit_still_ends_with_the_notice(command, caplog):
    def exit_not_found() -> None:
        raise SystemExit(4)

    with pytest.raises(SystemExit) as exited:
        command(["list"], naming("3.8.0"), exit_not_found)

    assert exited.value.code == 4
    assert caplog.messages == [UV_TOOL_NOTICE]


class _ClosedPipe(io.StringIO):
    """A stdout whose reader has gone: every write and flush fails as a pipe's would."""

    def write(self, text: str) -> int:
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self) -> None:
        raise BrokenPipeError(32, "Broken pipe")


class _ClosingPipe(io.StringIO):
    """A stdout that takes the writes and fails the flush, as a pipe's buffer does once its reader has gone."""

    def flush(self) -> None:
        raise BrokenPipeError(32, "Broken pipe")


class _ClosedStream(io.StringIO):
    """A stderr that has been closed: its flush raises ValueError."""

    def flush(self) -> None:
        raise ValueError("I/O operation on closed file.")


class _FullAfterTheNotice(io.StringIO):
    """A stderr whose flush fails as a full disk's would once ``full`` is set."""

    full = False

    def flush(self) -> None:
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")


@pytest.fixture
def discard_output(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Stand in for pointing output at the null device, which would take pytest's capture with it."""
    discard = Mock()
    monkeypatch.setattr("aristotlelib.cli.controller._discard_output", discard)
    return discard


@pytest.fixture
def full_stderr(monkeypatch: pytest.MonkeyPatch) -> _FullAfterTheNotice:
    """A stderr that takes the command's output and fills up once the notice is shown, for the test to put in place:
    pytest's capture takes stderr back when the test starts."""
    stderr = _FullAfterTheNotice()
    show = update_notice.show

    def show_and_fill() -> None:
        show()
        stderr.full = True

    monkeypatch.setattr(update_notice, "show", show_and_fill)
    return stderr


@pytest.mark.parametrize("stdout", [_ClosedPipe, _ClosingPipe])
def test_a_command_ended_by_a_closed_pipe_ends_quietly(stdout, command, discard_output, monkeypatch, caplog, machine):
    monkeypatch.setattr(sys, "stdout", stdout())

    assert command(["list"], naming("3.8.0"), lambda: print("{}")) == 141

    discard_output.assert_called_once_with()
    assert caplog.messages == []
    assert not machine.exists()


def test_a_notice_stderr_fails_to_take_goes_to_the_null_device_alone(command, discard_output, full_stderr, monkeypatch):
    monkeypatch.setattr(sys, "stderr", full_stderr)

    assert command(["list"], naming("3.8.0")) == 0

    discard_output.assert_called_once_with(full_stderr)


def test_a_stderr_that_failed_before_the_notice_is_left_to_the_exit_flush(
    command, discard_output, full_stderr, monkeypatch
):
    full_stderr.full = True
    monkeypatch.setattr(sys, "stderr", full_stderr)

    assert command(["list"], naming("3.8.0")) == 0

    discard_output.assert_not_called()


@pytest.mark.parametrize("stderr", [None, _ClosedStream()], ids=["no stderr", "closed stderr"])
def test_a_command_without_a_stderr_keeps_its_exit_code(stderr, command, monkeypatch, caplog):
    monkeypatch.setattr(sys, "stderr", stderr)

    assert command(["list"], naming("3.8.0")) == 0

    assert caplog.messages == [UV_TOOL_NOTICE]


PROJECT_ID = "5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e2f"
MISSING_PROJECT = "3f1002f7-0000-4000-8000-000000000000"
ANSWERS = {
    "/api/v3/project": {"projects": [], "pagination_key": None},
    f"/api/v3/project/{PROJECT_ID}": {
        "project_id": PROJECT_ID,
        "created_at": "2026-12-09T20:00:00Z",
        "last_updated": "2026-12-09T21:00:00Z",
        "name": "counter saturation",
        "status": 2,
        "latest_run_status": "COMPLETE",
        "has_input": True,
        "has_files": True,
    },
    f"/api/v3/project/{PROJECT_ID}/declarations": {"declarations": [], "pagination_key": None},
}
"""What the loopback Aristotle answers, by path: no projects listed, and one project, which has no properties."""


@pytest.fixture
def aristotle() -> Iterator[str]:
    """A loopback Aristotle, at the origin it yields, whose every answer names NEWER: ANSWERS, and 404 for anything
    else."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            answer = ANSWERS.get(urlsplit(self.path).path)
            body = json.dumps({"detail": "Not Found"} if answer is None else answer).encode()
            self.send_response(404 if answer is None else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header(api_request.LATEST_CLI_VERSION_HEADER, NEWER)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def run_cli(
    origin: str, config: Path, *argv: str, stdout: int = subprocess.PIPE, stderr: int = subprocess.PIPE
) -> subprocess.CompletedProcess[str]:
    """Run ``aristotle <argv>`` as its own process against ``origin``, with ``config`` as its config folder, and its
    stdout and stderr to ``stdout`` and ``stderr``."""
    unset = {"CI", update_notice.SILENCE_VARIABLE, *CI_SYSTEMS, *api_request.CA_BUNDLE_VARIABLES}
    unset |= {"HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"}
    environment = {name: value for name, value in os.environ.items() if name.upper() not in unset}
    environment.update(
        ARISTOTLE_WEB_URL=origin, ARISTOTLE_API_KEY="test-key", XDG_CONFIG_HOME=str(config), APPDATA=str(config)
    )
    return subprocess.run(
        [sys.executable, "-c", "from aristotlelib.cli.controller import main; raise SystemExit(main())", *argv],
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        text=True,
        timeout=60,
    )


def test_the_cli_prints_the_notice_last_on_stderr_and_keeps_json_on_stdout(aristotle, tmp_path):
    notice = (
        f"Aristotle CLI {NEWER} is out (you have {version.get_version()}). Update with: "
        f"{shell.program_word(sys.executable)} -m pip install --upgrade aristotlelib"
    )

    page = {"projects": [], "pagination_key": None}

    first = run_cli(aristotle, tmp_path, "list", "--json")
    again = run_cli(aristotle, tmp_path, "list", "--json")
    failed = run_cli(aristotle, tmp_path / "elsewhere", "show", MISSING_PROJECT)
    # `property` ends with SystemExit when the project has no property of the name.
    exited = run_cli(aristotle, tmp_path / "third", "property", PROJECT_ID, "Spec.Anything")

    assert (first.returncode, json.loads(first.stdout), first.stderr) == (0, page, f"{notice}\n")
    assert (again.returncode, json.loads(again.stdout), again.stderr) == (0, page, "")
    assert (failed.returncode, failed.stdout) == (4, "")
    assert failed.stderr.endswith(f"not found or not accessible.\n{notice}\n")
    assert (exited.returncode, exited.stdout) == (4, "")
    assert exited.stderr.endswith(f"  aristotle properties {PROJECT_ID}\n{notice}\n")


@pytest.mark.skipif(sys.platform == "win32", reason="SIGPIPE and EPIPE are POSIX")
def test_output_to_a_pipe_nothing_reads_ends_the_cli_with_141_and_no_notice(aristotle, tmp_path):
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        run = run_cli(aristotle, tmp_path, "list", "--json", stdout=write_end)
    finally:
        os.close(write_end)

    assert (run.returncode, run.stderr) == (141, "")
    assert not (tmp_path / "aristotle" / update_notice.STATE_FILENAME).exists()


def test_a_notice_that_cant_reach_stderr_leaves_the_exit_code_as_it_was(aristotle, tmp_path):
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        run = run_cli(aristotle, tmp_path, "list", "--json", stderr=write_end)
    finally:
        os.close(write_end)

    assert (run.returncode, json.loads(run.stdout)) == (0, {"projects": [], "pagination_key": None})
    assert (tmp_path / "aristotle" / update_notice.STATE_FILENAME).exists()


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="/dev/full is Linux's")
def test_a_notice_stderr_fails_to_take_leaves_the_exit_code_to_the_commands_own_output(aristotle, tmp_path):
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        with open("/dev/full", "w") as full:
            notice_lost = run_cli(aristotle, tmp_path / "notice", "list", "--json", stderr=full.fileno())
            error_lost = run_cli(aristotle, tmp_path / "error", "show", MISSING_PROJECT, stderr=full.fileno())
            output_lost = run_cli(
                aristotle, tmp_path / "output", "list", "--json", stdout=full.fileno(), stderr=write_end
            )
    finally:
        os.close(write_end)

    assert (notice_lost.returncode, json.loads(notice_lost.stdout)) == (0, {"projects": [], "pagination_key": None})
    # What the command itself couldn't write fails Python's flush at exit, which exits 120, notice or not.
    assert (error_lost.returncode, output_lost.returncode) == (120, 120)
