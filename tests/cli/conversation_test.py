"""Tests for the CLI's commands on a conversation, a project that has no tasks, against a mock server."""

import asyncio
import base64
import errno
import io
import json
import logging
import os
import tarfile
import tempfile
import uuid
import warnings
from pathlib import Path
from typing import Annotated, NoReturn
from unittest.mock import patch

import httpx
import pytest
from pydantic import Field

from aristotlelib import api_request, local_file_utils, progress_utils
from aristotlelib.agent_task import TERMINAL_STATUSES, TaskStatus
from aristotlelib.ci import manifest
from aristotlelib.cli.controller import main
from aristotlelib.conversation import Conversation, as_project
from aristotlelib.conversation_models import ProjectDatedProperty, ProjectFileLineRange
from aristotlelib.declaration import DeclarationEvidence, DeclarationStatus
from aristotlelib.project import AgentQuestionsSetting, Project, ProjectStatus
from tests.cli.conftest import ctrl_c_before_answering
from tests.conftest import BUY_CREDITS, MEMBER_BUDGET, OUT_OF_CREDITS, RAISE_BUDGET, SIGNUP_GRANT_PENDING, Terminal

PROJECT_ID = "3f1002f7-0b6c-4c1e-9d8e-2a4b5c6d7e8f"
QUESTION_ID = "8a1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
TASK_ID = "5d4c3b2a-1f0e-4d9c-8b7a-6f5e4d3c2b1a"
UPLOAD_ID = "0d9c8b7a-6f5e-4d3c-8b2a-1f0e9d8c7b6a"
UPLOAD_URL = "https://storage.example/upload?session=abc"
# As the server sends a project's times: in UTC, without a zone. An event's time ends in Z.
CREATED_AT = "2026-11-01T12:00:00.123456"
# The field the server marks a conversation with.
MARK = Project.model_fields["conversation"].validation_alias.choices[0]

ENABLED = httpx.Response(422, json={"detail": [{"loc": ["body", "prompt"], "msg": "Field required"}]})
NOT_ENABLED = httpx.Response(403, json={"detail": "Projects are not enabled for this organization"})
NOT_OFFERED = httpx.Response(404, json={"detail": "Not Found"})
FAILED_REFRESH = [httpx.Response(503)] * api_request.RETRY_ATTEMPTS
UPLOAD = httpx.Response(201, json={"upload_id": UPLOAD_ID, "upload_url": UPLOAD_URL})
SENT = httpx.Response(200, json={"index": 4})
CHECK_IN = {"credits_used": 1200, "credits_per_check_in": 1000}


@pytest.fixture(autouse=True)
def projects_with_tasks():
    """These tests serve the requests the other tests leave out."""


@pytest.fixture(autouse=True)
def info_logs(caplog):
    caplog.set_level(logging.INFO)


real_status_read = Project._with_run


@pytest.fixture(autouse=True)
def recorded_status():
    """Leave each conversation's status as the project's own record has it, so a test that serves a command's requests
    in order needn't serve the read of the conversation that Project makes for it."""
    with patch.object(Project, "_with_run", autospec=True, side_effect=lambda read: read) as status_read:
        yield status_read


@pytest.fixture
def status_read(recorded_status):
    """Let Project read a conversation's status for real, through the mocked request client."""
    recorded_status.side_effect = real_status_read


def run(*argv: str) -> int | str | None:
    with patch("sys.argv", ["aristotle", *argv]):
        try:
            return main()
        except SystemExit as exited:
            return exited.code


def listed(project_id: str = PROJECT_ID, created_at: str = CREATED_AT, **fields) -> dict:
    """A project as the routes of projects with tasks give it, a conversation unless ``fields`` say otherwise."""
    return {
        "project_id": project_id,
        "created_at": created_at,
        "last_updated": created_at,
        "description": "Prove the queue is FIFO",
        "status": 2,
        "latest_run_status": None,
        "has_input": False,
        "has_files": False,
        "archived_at": None,
        MARK: True,
        **fields,
    }


def project(**fields) -> httpx.Response:
    return httpx.Response(200, json=listed(**fields))


def snapshot(status: str = "running", *, index: int = 3, **fields) -> httpx.Response:
    """A conversation as its own routes give it, without its properties, which the route of its properties gives."""
    body = {
        "project_id": PROJECT_ID,
        "title": "Prove the queue is FIFO",
        "created_at": CREATED_AT,
        "archived_at": None,
        "status": status,
        "pause_reason": None,
        "credit_check_in": None,
        "has_files": False,
        "visibility": "private",
        "questions": [],
        "index": index,
        "owner_name": None,
        "restoring_files": False,
        **fields,
    }
    return httpx.Response(200, json=body)


def event(index: int, kind: str, **fields) -> dict:
    return {"index": index, "created_at": f"{CREATED_AT}Z", "kind": kind, **fields}


def message(index: int, role: str, text: str) -> dict:
    return event(index, "message", role=role, text=text, files=[], file_count=0, total_size=0)


def status_event(index: int, status: str, detail: str | None = None) -> dict:
    return event(index, "status", status=status, detail=detail)


def question(response: str | None = None) -> dict:
    return {"question_id": QUESTION_ID, "content": "Bounded queue?", "suggestions": ["Yes", "No"], "response": response}


def stated(status: str, unresolved_reason: str | None = None, name: str | None = None) -> dict:
    return {
        "property_id": f"p-{status}",
        # As the server sends it: the label it was stated under, where it has one, and never a Lean name.
        "name": name,
        "lean_declaration_fully_qualified_name": None,
        "description": f"The queue is {status}",
        "status": status,
        "unresolved_reason": unresolved_reason,
        "files": [
            {
                "kind": "spec",
                "file": {"path": "Spec/Queue.lean"},
                "anchor": None,
                "line_range": {"start_line": 3, "end_line": 9},
            },
            {"kind": "source", "file": {"path": "queue.c"}, "anchor": "int push(int value);", "line_range": None},
            {"kind": "artifact", "file": {"path": f"reports/{status}.txt"}, "anchor": None, "line_range": None},
        ],
        "refutation": {"evidence": ["counterexample"], "message": "push(1) on a full queue"}
        if status == "refuted"
        else None,
    }


def events(*page: dict, next_after: int | None = None, next_before: int | None = None) -> httpx.Response:
    last = page[-1]["index"] if page else 0
    body = {"events": list(page), "next_after": last if next_after is None else next_after, "next_before": next_before}
    return httpx.Response(200, json=body)


def property_page(*properties: dict, next_page_token: str | None = None, total: int | None = None) -> httpx.Response:
    """A page of a conversation's properties, as the route of its properties gives it: each with the fields the route
    sends that stated() leaves out, where it doesn't give them, and ``total`` the count over every page, this page's
    unless given. The SDK reads neither the total nor the counts."""
    sent = {"source": None, "created_at": CREATED_AT, "updated_at": CREATED_AT, "finalized": False}
    body = {
        "properties": [sent | listed for listed in properties],
        "total": len(properties) if total is None else total,
        "counts": dict.fromkeys(("in_progress", "proved", "refuted", "unresolved", "definition"), 0),
        "sort": "created",
        "next_page_token": next_page_token,
        "groups": [],
    }
    return httpx.Response(200, json=body)


PROMPTED = events(message(1, "user", "Prove it"), status_event(2, "running"))
DONE = events(
    message(1, "user", "Prove it"),
    status_event(2, "running"),
    message(3, "agent", "FIFO holds."),
    status_event(4, "idle"),
)


def paths(requests: list[httpx.Request]) -> list[str]:
    return [f"{request.method} {request.url.path.removeprefix('/api/v3')}" for request in requests]


def test_submit_starts_a_conversation_where_the_account_s_new_projects_are_conversations(api_server, capsys, caplog):
    requests = api_server(ENABLED, snapshot(), snapshot(), PROMPTED, property_page())

    assert run("submit", "Prove it", "--json") == 0

    assert paths(requests) == [
        "POST /projects",
        "POST /projects",
        f"GET /projects/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/events",
        f"GET /projects/{PROJECT_ID}/properties",
    ]
    assert json.loads(requests[0].content) == {}
    created = json.loads(requests[1].content)
    assert (created["prompt"], created["upload_id"]) == ("Prove it", None)
    # Only what the command sets: the server's defaults stand for the rest, also once a default changes.
    assert sorted(created) == ["enable_user_questions", "operation_id", "prompt", "upload_id"]
    out = capsys.readouterr().out
    result = json.loads(out)
    assert sorted(result) == [
        "project",
        "properties",
        "property_counts",
        "requested_counts",
        "result_path",
        "task",
        "web_url",
    ]
    # Its work reads as one task, under the project's id.
    assert (result["task"]["agent_task_id"], result["task"]["status"]) == (PROJECT_ID, "IN_PROGRESS")
    assert (result["project"]["status_name"], result["project"]["latest_run_status"]) == ("RUNNING", "IN_PROGRESS")
    assert result["web_url"] == f"https://aristotle.harmonic.fun/projects/{PROJECT_ID}"
    assert f"Project created: {PROJECT_ID}" in caplog.messages
    assert "conversation" not in out + "".join(caplog.messages)


async def test_the_library_creates_and_follows_a_conversation_where_the_account_s_new_projects_are_conversations(
    api_server,
):
    # As the README's example does: create, wait for the project's one task, read the results, then ask again.
    idle = snapshot("idle", index=4)
    requests = api_server(
        ENABLED,
        snapshot(),
        snapshot(),
        PROMPTED,
        # A tool call's event, which the wait has no use for: it reads on, and doesn't read the project again.
        events(event(4, "tool_call", name="exec")),
        events(message(5, "agent", "FIFO holds."), status_event(6, "idle")),
        idle,
        DONE,
        DONE,
        idle,
        DONE,
        property_page(stated("proved")),
        SENT,
        snapshot(index=5),
        events(message(5, "user", "Now prove it is bounded"), status_event(6, "running")),
        events(message(3, "agent", "FIFO holds."), message(5, "user", "Now prove it is bounded"), next_before=3),
    )

    project = await Project.create("Prove it", agent_questions_setting=AgentQuestionsSetting.DISABLED)
    [task], _ = await project.get_tasks(limit=1)
    assert (task.agent_task_id, task.status) == (PROJECT_ID, TaskStatus.IN_PROGRESS)
    assert await task.wait_for_completion(interactive=False) == []
    assert (task.status, task.output_summary) == (TaskStatus.COMPLETE, "FIFO holds.")
    assert [stated.status for stated in await project.get_declarations()] == [DeclarationStatus.PROVED]
    again = await project.ask("Now prove it is bounded")

    assert (again.status, again.description) == (TaskStatus.IN_PROGRESS, "Now prove it is bounded")
    created = json.loads(requests[1].content)
    assert (created["prompt"], created["enable_user_questions"]) == ("Prove it", False)
    assert [dict(request.url.params) for request in requests[4:6]] == [
        {"after": "3", "limit": "200", "wait": "25"},
        {"after": "4", "limit": "200", "wait": "25"},
    ]
    assert paths(requests)[12] == f"POST /projects/{PROJECT_ID}/messages"
    # The task's events are the project's, newest first unless asked otherwise.
    latest, older = await again.get_events(limit=2)
    assert ([shown.content for shown in latest], older) == (["Now prove it is bounded", "FIFO holds."], "3")


async def test_a_conversation_says_whose_credits_ran_out_where_the_server_says(api_server):
    paused = snapshot("paused", index=5, pause_reason="out_of_credits", out_of_credits_scope="member")
    # An older server's event says nothing of whose credits ran out.
    api_server(paused, events(event(4, "out_of_credits"), event(5, "out_of_credits", scope="member")))

    conversation = await Conversation.from_id(PROJECT_ID)
    page = await conversation.get_events()

    assert conversation.out_of_credits_scope == "member"
    assert [ran_out.scope for ran_out in page.events] == [None, "member"]


async def test_the_task_the_sdk_gives_for_a_conversation_says_whose_credits_ran_out(api_server):
    paused = snapshot("paused", index=4, pause_reason="out_of_credits", out_of_credits_scope="member")
    api_server(project(), paused, PROMPTED)

    listed = await Project.from_id(PROJECT_ID)
    [task], _ = await listed.get_tasks(limit=1)

    assert (task.status, task.out_of_credits_scope) == (TaskStatus.PAUSED, "member")


@pytest.mark.parametrize("refusal", [NOT_OFFERED, NOT_ENABLED], ids=["production", "flag off"])
def test_submit_starts_a_project_with_tasks_where_the_account_has_no_conversations(api_server, refusal):
    # The create's answer isn't served: the request after the question is what tells the two kinds apart.
    requests = api_server(refusal, httpx.Response(402, json={"detail": "No credits"}))

    assert run("submit", "Prove it") == 6

    assert paths(requests) == ["POST /projects", "POST /project"]


def test_submit_that_cannot_ask_whether_the_account_has_conversations_creates_nothing(api_server, caplog, capsys):
    requests = api_server(*[httpx.Response(503, text="Unavailable")] * 5)

    assert run("submit", "Prove it", "--json") == 3

    assert set(paths(requests)) == {"POST /projects"}
    assert all(json.loads(request.content) == {} for request in requests)
    # As when the create itself gets no answer.
    assert caplog.messages[-1].endswith("No project was created, so it is safe to submit it again.")
    assert json.loads(capsys.readouterr().out)["outcome"] == "not_processed"


def test_submit_says_what_is_wrong_with_the_folder_before_it_asks_the_server_anything(
    api_server, tmp_path: Path, monkeypatch, caplog
):
    # Asked first, the question whether the project is a conversation fails a command that is offline as an error of
    # the network, where the folder is what is wrong.
    monkeypatch.setattr(local_file_utils, "MAX_FILE_SIZE_BYTES", 1024)
    (tmp_path / "trace.vcd").write_bytes(os.urandom(4096))
    requests = api_server()

    assert run("submit", "Prove it", "--project-dir", str(tmp_path)) == 2

    assert requests == []
    assert caplog.messages[-1].startswith("The upload is 0.0 MB compressed, over the 0 MB limit.")


def test_submit_uploads_the_folder_then_attaches_it(api_server, tmp_path: Path, capsys):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / ".env").write_text("SECRET=1\n")
    requests = api_server(ENABLED, UPLOAD, httpx.Response(200), snapshot(), snapshot(), PROMPTED, property_page())

    assert run("submit", "Prove it", "--project-dir", str(tmp_path), "--json") == 0

    upload, put, create = requests[1:4]
    archive = put.content
    assert json.loads(upload.content) == {"size": len(archive)}
    assert str(put.url) == UPLOAD_URL
    # The storage URL takes no key.
    assert "X-API-Key" not in put.headers
    assert put.headers["Content-Range"] == f"bytes 0-{len(archive) - 1}/{len(archive)}"
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert [Path(name).name for name in tar.getnames()] == ["queue.c"]
    assert json.loads(create.content)["upload_id"] == UPLOAD_ID


def test_an_upload_resumes_after_a_failed_put(api_server, tmp_path: Path):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n" * 50)
    requests = api_server(
        ENABLED,
        UPLOAD,
        httpx.Response(503),
        httpx.Response(308, headers={"Range": "bytes=0-9"}),
        httpx.Response(200),
        snapshot(),
        snapshot(),
        PROMPTED,
    )

    assert run("submit", "Prove it", "--project-dir", str(tmp_path)) == 0

    first, query, rest = requests[2:5]
    total = len(first.content)
    assert query.headers["Content-Range"] == f"bytes */{total}"
    assert rest.headers["Content-Range"] == f"bytes 10-{total - 1}/{total}"
    assert rest.headers["Content-Length"] == str(total - 10)
    assert rest.content == first.content[10:]


def test_an_upload_goes_up_in_pieces_not_in_one_write(api_server, tmp_path: Path, monkeypatch):
    # Random bytes, which the archive can't make smaller.
    (tmp_path / "table.bin").write_bytes(os.urandom(512 * 1024))
    requests = api_server(ENABLED, UPLOAD, httpx.Response(200), snapshot(), snapshot(), PROMPTED)
    serve = httpx.MockTransport.handle_async_request

    async def noting_pieces(transport: httpx.MockTransport, request: httpx.Request) -> httpx.Response:
        # MockTransport reads a body whole, so the sizes of its pieces are noted first.
        pieces = [piece async for piece in request.stream]
        request.extensions["pieces"] = [len(piece) for piece in pieces]
        request.stream = httpx.ByteStream(b"".join(pieces))
        return await serve(transport, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", noting_pieces)

    assert run("submit", "Prove it", "--project-dir", str(tmp_path)) == 0

    put = requests[2]
    # Each write has the write timeout to itself, and a slow connection can't send a whole archive within one.
    assert max(put.extensions["pieces"]) <= 64 * 1024
    assert sum(put.extensions["pieces"]) == int(put.headers["Content-Length"]) > 512 * 1024


def test_an_upload_the_storage_refuses_creates_nothing_and_keeps_its_url_out_of_the_error(api_server, tmp_path, caplog):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    requests = api_server(ENABLED, UPLOAD, httpx.Response(403))

    assert run("submit", "Prove it", "--project-dir", str(tmp_path)) == 3

    assert caplog.messages[-1] == "The files couldn't be uploaded (status 403). Try again."
    assert "storage.example" not in caplog.text
    assert len(requests) == 3


@pytest.mark.parametrize("command", [["submit"], ["continue", PROJECT_ID]], ids=["submit", "continue"])
def test_a_prompt_that_the_server_refuses_says_what_the_server_says(api_server, caplog, command):
    too_long = {"loc": ["body", "prompt"], "msg": "String should have at most 100000 characters"}
    refused = httpx.Response(422, json={"detail": [too_long]})
    requests = api_server(*([ENABLED] if command == ["submit"] else [project()]), refused)

    assert run(*command, "x" * 100_001) == 2

    assert len(requests) == 2
    assert "String should have at most 100000 characters" in caplog.messages[-1]


def test_submit_names_the_project_once_it_is_created(api_server, caplog):
    requests = api_server(ENABLED, snapshot(), project(description="fifo"), snapshot(), PROMPTED)

    assert run("submit", "Prove it", "--name", "fifo") == 0

    assert paths(requests)[2] == f"POST /project/{PROJECT_ID}/rename"
    assert json.loads(requests[2].content) == {"name": "fifo"}
    assert "Project name: fifo" in caplog.messages


@pytest.mark.parametrize(
    ("status", "last", "fields", "code", "said"),
    [
        ("idle", status_event(5, "idle"), {}, 0, "Task complete!"),
        ("idle", status_event(5, "idle", "The project reached its usage limit."), {}, 1, "Task ran out of budget."),
        (
            "failed",
            status_event(5, "failed", "An internal part failed."),
            {},
            3,
            "Task failed due to an internal error.",
        ),
        (
            "paused",
            event(5, "credit_check_in", **CHECK_IN),
            {"pause_reason": "credit_check_in", "credit_check_in": CHECK_IN},
            10,
            "Aristotle paused at a credit check-in after using 1,200 credits.",
        ),
        (
            "paused",
            event(5, "out_of_credits"),
            {"pause_reason": "out_of_credits"},
            10,
            "Aristotle paused because your organization ran out of credits.",
        ),
        (
            "paused",
            event(5, "out_of_credits", scope="organization"),
            {"pause_reason": "out_of_credits", "out_of_credits_scope": "organization"},
            10,
            "Aristotle paused because your organization ran out of credits.",
        ),
        (
            "paused",
            event(5, "out_of_credits", scope="member"),
            {"pause_reason": "out_of_credits", "out_of_credits_scope": "member"},
            10,
            "Aristotle paused because you reached your monthly credit budget. It keeps what it did. Nothing runs until "
            "an organization admin raises that budget or the month ends in UTC, and you resume the project, or you "
            "cancel it.",
        ),
        (
            # It finished with work it couldn't finish on its own, as a task that Aristotle stopped for the user.
            "idle",
            status_event(5, "idle"),
            {"unresolved_reason": "incomplete", "blocked": True},
            1,
            "FIFO holds.\n\n## Aristotle stopped before finishing\n\nIt needs decisions only you can make",
        ),
        # A status that a newer server added: the wait ends, and doesn't say the work is done.
        ("resting", status_event(5, "resting"), {}, 3, "doesn't know the project's status"),
        # Where the server says how the prompt ended, that stands, whatever its last status event says.
        ("idle", status_event(5, "idle", "Stopped."), {"unresolved_reason": "canceled"}, 3, "Task was canceled."),
        ("idle", status_event(5, "idle"), {"unresolved_reason": "system_error"}, 3, "Task failed due to an internal"),
    ],
    ids=[
        "complete",
        "out of budget",
        "failed",
        "check-in",
        "out of credits",
        "out of credits, the organization's",
        "a member's monthly budget",
        "blocked",
        "a status of a newer server",
        "a stop the server names",
        "an error the server names",
    ],
)
def test_submit_wait_exits_by_how_the_project_stopped(api_server, capsys, caplog, status, last, fields, code, said):
    history = [message(1, "user", "Prove it"), status_event(2, "running"), message(4, "agent", "FIFO holds."), last]
    api_server(
        ENABLED,
        snapshot(),
        snapshot(),
        PROMPTED,
        events(*history[2:]),
        snapshot(status, index=5, **fields),
        events(*history),
        # The wait's own read of the project, its properties, and the read that finds no files to save.
        project(),
        property_page(),
        project(),
    )

    assert run("submit", "Prove it", "--wait") == code

    assert any(said in logged for logged in caplog.messages)
    shown = capsys.readouterr().out
    # The reply shows as it arrives, under the status the wait began at.
    assert shown.startswith("IN_PROGRESS (started ")
    assert "AGENT_FOLLOW_UP: FIFO holds." in shown
    if status == "paused":
        assert f"aristotle continue {PROJECT_ID} Continue --wait" in caplog.text
        assert f"Cancel it with: aristotle cancel {PROJECT_ID}" in caplog.text


def test_submit_wait_saves_the_files_the_project_published(api_server, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    headers = {"content-type": "application/octet-stream", "content-disposition": 'attachment; filename="fifo.tar.gz"'}
    archive = httpx.Response(200, content=b"files", headers=headers)
    published = project(has_files=True)
    api_server(
        ENABLED,
        snapshot(),
        snapshot(),
        PROMPTED,
        events(status_event(4, "idle")),
        snapshot("idle", index=4, has_files=True),
        DONE,
        published,
        published,
        published,
        archive,
        property_page(stated("proved")),
    )

    assert run("submit", "Prove it", "--wait", "--json") == 0

    result = json.loads(capsys.readouterr().out)
    assert [listed["declaration_id"] for listed in result["properties"]] == ["p-proved"]
    assert (tmp_path / "fifo.tar.gz").read_bytes() == b"files"
    assert result["result_path"] == "fifo.tar.gz"
    assert result["task"]["status"] == "COMPLETE"
    assert result["task"]["output_summary"] == "FIFO holds."


def test_a_non_interactive_wait_stops_at_a_question(api_server, capsys, caplog):
    asked = event(4, "question", question=question())
    requests = api_server(
        project(),
        snapshot(),
        PROMPTED,
        events(asked),
        snapshot(index=4, questions=[question()]),
        events(message(1, "user", "Prove it"), asked),
    )

    assert run("show", PROJECT_ID, "--non-interactive") == 10

    pending = json.loads(capsys.readouterr().out)
    assert pending["project_id"] == PROJECT_ID
    assert [(asked["question_id"], asked["state"]) for asked in pending["questions"]] == [(QUESTION_ID, "PENDING")]
    # The commands it names take the project's id as its task's.
    assert f"aristotle questions {PROJECT_ID} --task {PROJECT_ID} --answer <question-id>=<answer>" in caplog.text
    assert f"aristotle show {PROJECT_ID} --task {PROJECT_ID} --non-interactive" in caplog.text
    assert len(requests) == 6


@pytest.mark.parametrize(
    ("flags", "printed"),
    [(["--non-interactive"], ["project_id", "questions", "task"]), (["--wait", "--json"], None), (["--wait"], None)],
    ids=["non-interactive", "wait json", "wait"],
)
def test_a_wait_ends_with_10_once_aristotle_stopped_to_wait_for_an_answer(api_server, capsys, caplog, flags, printed):
    # It asked before it replied.
    history = events(message(1, "user", "Prove it"), event(3, "question", question=question()), status_event(5, "idle"))
    # As the server gives a prompt that stopped to wait for an answer: it has not ended, so nothing says how it did.
    waiting = snapshot("idle", index=5, questions=[question()], unresolved_reason=None, blocked=False)
    requests = api_server(project(), waiting, history, property_page())

    assert run("show", PROJECT_ID, *flags) == 10

    out = capsys.readouterr().out
    if "--wait" in flags:
        assert f"Aristotle is waiting for answers. Answer with:\n  aristotle questions {PROJECT_ID}" in caplog.messages
        assert "Task complete!" not in caplog.messages
    if "--json" in flags:
        result = json.loads(out)
        # Its properties stand only once it ends, and it goes on when the answer comes.
        assert (result["task"]["status"], result["property_counts"]) == ("COMPLETE", None)
        assert result["result_path"] is None
    if printed is not None:
        assert sorted(json.loads(out)) == printed
    # Nothing is followed: it doesn't run. Only a wait shows what it states.
    assert paths(requests)[3:] == ([] if printed else [f"GET /projects/{PROJECT_ID}/properties"])


def test_an_answer_reaches_a_conversation_that_stopped_to_wait_for_it(api_server, caplog):
    asked = event(3, "question", question=question())
    history = events(message(1, "user", "Prove it"), asked, message(4, "agent", "Tell me."), status_event(5, "idle"))
    requests = api_server(project(), snapshot("idle", index=5, questions=[question()]), history, SENT)

    assert run("questions", PROJECT_ID, "--answer", f"{QUESTION_ID}=Yes") == 0

    assert paths(requests)[3] == f"POST /projects/{PROJECT_ID}/questions/{QUESTION_ID}/answer"
    assert caplog.messages == [f"Answered question {QUESTION_ID}: Yes"]


def test_a_question_left_from_an_earlier_prompt_holds_up_nothing(api_server, capsys, caplog):
    asked = event(2, "question", question=question())
    history = events(
        message(1, "user", "Prove it"),
        asked,
        message(3, "user", "Never mind, prove it bounded"),
        message(4, "agent", "It is bounded."),
        status_event(5, "idle"),
    )
    api_server(project(), snapshot("idle", index=5, questions=[question()]), history, property_page())

    assert run("show", PROJECT_ID, "--wait", "--json") == 0

    assert json.loads(capsys.readouterr().out)["task"]["output_summary"] == "It is bounded."
    assert not any("waiting for answers" in logged for logged in caplog.messages)


@pytest.mark.parametrize(("flags", "asks"), [([], True), (["--no-questions"], False)], ids=["default", "no questions"])
def test_submit_tells_the_server_whether_aristotle_may_ask(api_server, caplog, flags, asks):
    requests = api_server(ENABLED, snapshot(), snapshot(), PROMPTED)

    assert run("submit", "Prove it", *flags) == 0

    assert json.loads(requests[1].content)["enable_user_questions"] is asks
    assert (f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}" in caplog.messages) is asks
    assert "--no-questions" not in "".join(caplog.messages)


def test_a_wait_that_began_after_the_reply_still_prints_it(api_server, caplog):
    replied = events(message(1, "user", "Prove it"), status_event(2, "running"), message(3, "agent", "FIFO holds."))
    api_server(
        project(),
        snapshot(index=3),
        replied,
        events(status_event(4, "idle")),
        snapshot("idle", index=4),
        DONE,
        project(),
        property_page(),
    )

    assert run("show", PROJECT_ID, "--wait") == 0

    # The display shows only what comes while it waits.
    assert caplog.messages[:2] == ["FIFO holds.", "Task complete!"]


def test_a_wait_goes_on_while_a_subagent_works_after_the_main_agent_stopped(api_server, capsys):
    subagent = "5b6c7d8e-9f01-4a2b-8c3d-4e5f6a7b8c9d"
    requests = api_server(
        project(),
        snapshot(),
        PROMPTED,
        # The main agent stops, and the project still runs.
        events(status_event(3, "idle")),
        snapshot(index=3),
        PROMPTED,
        events(event(4, "subagent", subagent_id=subagent, status="idle")),
        snapshot("idle", index=4),
        DONE,
        project(),
        property_page(),
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"
    assert [requests[index].url.params["after"] for index in (3, 6)] == ["3", "3"]


def test_a_wait_reads_the_project_again_when_no_event_comes(api_server, capsys):
    api_server(
        project(),
        snapshot(),
        PROMPTED,
        events(next_after=3),
        snapshot("idle", index=4),
        DONE,
        project(),
        property_page(),
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"


def test_a_wait_reads_on_past_the_events_it_has_no_use_for(api_server, capsys):
    # Most of what comes while Aristotle works is a tool call's. Reading the project again for each takes two more
    # requests, one of them for its latest 500 events.
    tool_calls = events(event(4, "tool_call", name="exec"), event(5, "tool_result", call_id="call-1"))
    stopped = [events(status_event(6, "idle")), snapshot("idle", index=6), DONE]
    requests = api_server(project(), snapshot(), PROMPTED, tool_calls, *stopped, project(), property_page())

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"
    assert paths(requests)[3:6] == [f"GET /projects/{PROJECT_ID}/events"] * 2 + [f"GET /projects/{PROJECT_ID}"]
    assert [request.url.params["after"] for request in requests[3:5]] == ["3", "5"]


def test_an_interrupted_wait_says_how_to_follow_the_project_and_still_prints_it(api_server, capsys, caplog):
    api_server(project(), snapshot(), PROMPTED, ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--wait", "--json") == 130

    assert f"Task {PROJECT_ID} is still running.\nFollow it with: aristotle show {PROJECT_ID}" in caplog.text
    result = json.loads(capsys.readouterr().out)
    assert (result["task"]["status"], result["properties"]) == ("IN_PROGRESS", None)


def test_an_interrupt_while_the_properties_are_read_still_prints_the_result(api_server, capsys):
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4), DONE, project()]
    api_server(project(), snapshot(), PROMPTED, *stopped, ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 130

    result = json.loads(capsys.readouterr().out)
    assert (result["task"]["status"], result["properties"], result["property_counts"]) == ("COMPLETE", None, None)


@pytest.mark.parametrize("flags", [["--wait"], [], ["--limit", "1"]], ids=["wait", "no-wait", "no-wait-in-the-events"])
def test_an_interrupt_while_show_reads_an_ended_run_prints_the_result_only_for_a_wait(api_server, capsys, flags):
    # Cut short at the read of its properties, or with --limit at the read of its events.
    api_server(project(), snapshot("idle", index=4), DONE, ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--json", *flags) == 130

    # As for a task: only a wait cut short prints the result it has.
    out = capsys.readouterr().out
    if "--wait" in flags:
        assert (json.loads(out)["task"]["status"], json.loads(out)["properties"]) == ("COMPLETE", None)
    else:
        assert out == ""


@pytest.mark.parametrize("has_files", [True, False], ids=["files", "no-files"])
def test_an_interrupt_while_the_properties_are_read_says_the_files_were_not_saved(
    api_server, tmp_path, monkeypatch, caplog, has_files
):
    monkeypatch.chdir(tmp_path)
    published = project(has_files=has_files)
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4, has_files=has_files), DONE, published]
    api_server(ENABLED, snapshot(), snapshot(), PROMPTED, *stopped, ctrl_c_before_answering)

    assert run("submit", "Prove it", "--wait") == 130

    assert not list(tmp_path.iterdir())
    hinted = any(f"aristotle download {PROJECT_ID}" in logged for logged in caplog.messages)
    assert hinted == has_files
    if has_files:
        assert caplog.messages[-1].startswith("The project's files were not saved, since the command was interrupted.")


@pytest.mark.parametrize("flags", [["--json"], []], ids=["json", "text"])
@pytest.mark.parametrize("cut", ["refresh", "save"])
def test_an_interrupt_after_a_wait_says_the_files_were_not_saved_and_json_still_prints_the_result(
    api_server, tmp_path, monkeypatch, capsys, caplog, flags, cut
):
    monkeypatch.chdir(tmp_path)
    published = project(has_files=True)
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4, has_files=True), DONE]
    # The refresh after the follow, or the save after it: text reads the properties for its counts before the save.
    answers = (
        [ctrl_c_before_answering]
        if cut == "refresh"
        else [published, *([] if flags else [property_page()]), published, published, ctrl_c_before_answering]
    )
    api_server(ENABLED, snapshot(), snapshot(), PROMPTED, *stopped, *answers)

    assert run("submit", "Prove it", "--wait", *flags) == 130

    assert not list(tmp_path.iterdir())
    assert caplog.messages[-1].startswith("The project's files were not saved, since the command was interrupted.")
    assert f"aristotle download {PROJECT_ID}" in caplog.messages[-1]
    if flags:
        result = json.loads(capsys.readouterr().out)
        assert (result["task"]["status"], result["properties"], result["result_path"]) == ("COMPLETE", None, None)


@pytest.mark.parametrize(
    "flags,cut",
    [([], "properties"), (["--json"], "save"), ([], "save")],
    ids=["properties-text", "save-json", "save-text"],
)
def test_an_interrupt_after_a_failed_refresh_still_says_the_files_were_not_saved(
    api_server, tmp_path, monkeypatch, capsys, caplog, flags, cut
):
    monkeypatch.chdir(tmp_path)
    published = project(has_files=True)
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4, has_files=True), DONE]
    # The project keeps the create's answer, with no files; text reads the properties for its counts before the save.
    answers = [] if cut == "properties" else [*([] if flags else [property_page()]), published, published]
    api_server(ENABLED, snapshot(), snapshot(), PROMPTED, *stopped, *FAILED_REFRESH, *answers, ctrl_c_before_answering)

    assert run("submit", "Prove it", "--wait", *flags) == 130

    assert not list(tmp_path.iterdir())
    assert caplog.messages[-1].startswith("The project's files were not saved, since the command was interrupted.")
    assert f"aristotle download {PROJECT_ID}" in caplog.messages[-1]
    if flags:
        result = json.loads(capsys.readouterr().out)
        assert (result["task"]["status"], result["properties"], result["result_path"]) == ("COMPLETE", None, None)


def test_an_interrupt_while_the_project_is_refreshed_names_no_download_for_a_run_that_published_no_files(
    api_server, tmp_path, monkeypatch, capsys, caplog
):
    monkeypatch.chdir(tmp_path)
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4), DONE]
    api_server(ENABLED, snapshot(), snapshot(), PROMPTED, *stopped, ctrl_c_before_answering)

    assert run("submit", "Prove it", "--wait", "--json") == 130

    assert not any("aristotle download" in logged for logged in caplog.messages)
    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"


@pytest.mark.parametrize(
    "flags,refreshed",
    [(["--json"], True), (["--json"], False), ([], True)],
    ids=["json", "json-failed-refresh", "text"],
)
def test_an_interrupt_while_show_reads_the_events_says_the_files_were_not_saved(
    api_server, tmp_path, capsys, caplog, flags, refreshed
):
    published = project(has_files=True)
    ended = snapshot("idle", index=4, has_files=True)
    # --json follows the run to its end, then refreshes the project; text shows it once it has ended.
    refresh = [published] if refreshed else FAILED_REFRESH
    followed = [project(), snapshot(), PROMPTED, events(status_event(4, "idle")), ended, DONE, *refresh]
    api_server(*(followed if flags else [published, ended, DONE]), ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--wait", "--limit", "1", "--destination", str(tmp_path), *flags) == 130

    assert not list(tmp_path.iterdir())
    assert caplog.messages[-1].startswith("The project's files were not saved, since the command was interrupted.")
    if flags:
        result = json.loads(capsys.readouterr().out)
        assert (result["task"]["status"], result["events"], result["result_path"]) == ("COMPLETE", [], None)


def test_an_interrupt_while_show_reads_the_events_names_the_download_without_a_destination(api_server, capsys, caplog):
    ended = snapshot("idle", index=4, has_files=True)
    followed = [project(), snapshot(), PROMPTED, events(status_event(4, "idle")), ended, DONE, project(has_files=True)]
    api_server(*followed, ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--wait", "--limit", "1", "--json") == 130

    assert caplog.messages[-1] == f"Get the project's files with:\n  aristotle download {PROJECT_ID}"
    assert json.loads(capsys.readouterr().out)["events"] == []


def test_show_prints_a_conversation_as_a_task(api_server, caplog):
    properties = [stated("proved", name="Queue.fifo"), stated("unresolved", "out_of_budget"), stated("definition")]
    api_server(project(), snapshot("idle", index=4), DONE, property_page(*properties))

    assert run("show", PROJECT_ID) == 0

    status, name, task, shown, reply = caplog.messages[0].split("\n") + [caplog.messages[1]]
    assert status.startswith("COMPLETE (started ")
    assert (name, task, shown) == ("Prove the queue is FIFO", f"Task: {PROJECT_ID}", f"Project: {PROJECT_ID}")
    assert reply == "FIFO holds."
    # Its definitions aren't counted.
    assert caplog.messages[2:] == ["Properties: 1 proved · 0 refuted · 0 in progress · 1 unresolved"]


def test_show_json_gives_the_properties_as_a_task_s_result_does(api_server, capsys):
    properties = [stated("proved"), stated("refuted"), stated("in_progress"), stated("unresolved", "canceled")]
    api_server(project(has_files=True), snapshot("idle", index=4), DONE, property_page(*properties))

    assert run("show", PROJECT_ID, "--json") == 0

    out = capsys.readouterr().out
    result = json.loads(out)
    assert result["property_counts"] == {"proved": 1, "refuted": 1, "in_progress": 1, "unresolved": 1}
    assert result["requested_counts"] == result["property_counts"]
    assert [(listed["declaration_id"], listed["outcome"]) for listed in result["properties"]] == [
        ("p-proved", "proved"),
        ("p-refuted", "refuted"),
        ("p-in_progress", "in_progress"),
        ("p-unresolved", "unresolved"),
    ]
    assert result["properties"][3]["failure_reason_name"] == "CANCELED"
    # The files that support a result, as `download --artifact` takes them, without the source it is about or the
    # specification that states it.
    assert result["properties"][1]["artifact_paths"] == ["reports/refuted.txt"]
    refutation = (result["properties"][1]["evidence"], result["properties"][1]["evidence_message"])
    assert refutation == (DeclarationEvidence.COUNTEREXAMPLE, "push(1) on a full queue")
    assert (result["project"]["status_name"], result["project"]["latest_run_status"]) == ("IDLE", "COMPLETE")
    assert result["events"] == []
    assert "conversation" not in out


OUT_OF_CREDITS_PAUSE = (
    "Aristotle paused because your organization ran out of credits. It keeps what it did. Nothing runs until the "
    "organization has credits and you resume the project, or you cancel it."
)


@pytest.mark.parametrize(
    ("fields", "scope", "said"),
    [
        (
            {"pause_reason": "out_of_credits", "out_of_credits_scope": "member"},
            "member",
            "Aristotle paused because you reached your monthly credit budget. It keeps what it did. Nothing runs until "
            "an organization admin raises that budget or the month ends in UTC, and you resume the project, or you "
            "cancel it.",
        ),
        (
            {"pause_reason": "out_of_credits", "out_of_credits_scope": "organization"},
            "organization",
            OUT_OF_CREDITS_PAUSE,
        ),
        ({"pause_reason": "out_of_credits"}, None, OUT_OF_CREDITS_PAUSE),
        ({"pause_reason": "out_of_credits", "out_of_credits_scope": "team"}, "team", OUT_OF_CREDITS_PAUSE),
        (
            {"pause_reason": "credit_check_in", "credit_check_in": CHECK_IN, "out_of_credits_scope": None},
            None,
            "Aristotle paused at a credit check-in after using 1,200 credits. Nothing runs until you resume the project "
            "or cancel it.",
        ),
    ],
    ids=[
        "a member's monthly budget",
        "the organization's credits",
        "an older server",
        "a scope this version doesn't know",
        "a check-in",
    ],
)
def test_show_json_says_whose_credits_ran_out_where_a_conversation_paused_for_them(
    api_server, capsys, caplog, fields, scope, said
):
    api_server(project(), snapshot("paused", index=4, **fields), PROMPTED, property_page())

    assert run("show", PROJECT_ID, "--json") == 0

    task = json.loads(capsys.readouterr().out)["task"]
    assert (task["status"], task["out_of_credits_scope"], task["output_summary"]) == ("PAUSED", scope, said)
    assert caplog.messages[-1] == (
        f"Resume it on the same project with:\n  aristotle continue {PROJECT_ID} Continue --wait --json\n"
        f"Cancel it with: aristotle cancel {PROJECT_ID}"
    )
    assert "buy credits" not in caplog.text


def test_a_wait_that_a_members_monthly_budget_pauses_says_so_and_whose_credits_ran_out(api_server, capsys, caplog):
    paused = snapshot("paused", index=4, pause_reason="out_of_credits", out_of_credits_scope="member")
    api_server(
        project(),
        snapshot(),
        PROMPTED,
        events(event(4, "out_of_credits", scope="member")),
        paused,
        PROMPTED,
        project(),
        property_page(),
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 10

    task = json.loads(capsys.readouterr().out)["task"]
    assert (task["status"], task["out_of_credits_scope"]) == ("PAUSED", "member")
    assert task["output_summary"].startswith("Aristotle paused because you reached your monthly credit budget.")
    assert f"Cancel it with: aristotle cancel {PROJECT_ID}" in caplog.text


@pytest.mark.parametrize(
    ("command", "served"),
    [(["submit", "Prove it"], [ENABLED]), (["continue", PROJECT_ID, "Go on"], [project()])],
    ids=["submit", "continue"],
)
def test_a_prompt_refused_at_a_members_monthly_budget_says_an_admin_can_raise_it(api_server, caplog, command, served):
    requests = api_server(*served, httpx.Response(402, json={"detail": MEMBER_BUDGET}))

    assert run(*command) == 6

    assert caplog.messages[-1] == f"{MEMBER_BUDGET['message']} {RAISE_BUDGET}"
    assert "buy credits" not in caplog.text
    assert len(requests) == 2


def test_show_counts_no_properties_while_aristotle_works(api_server, capsys):
    api_server(project(), snapshot(), PROMPTED, property_page(stated("in_progress")))

    assert run("show", PROJECT_ID, "--json", "--limit", "0") == 0

    result = json.loads(capsys.readouterr().out)
    assert (result["property_counts"], len(result["properties"])) == (None, 1)


@pytest.mark.parametrize("flags", [["--json"], []], ids=["json", "text"])
def test_a_wait_saves_the_files_and_ends_as_the_run_did_where_the_properties_cannot_be_read(
    api_server, tmp_path, monkeypatch, capsys, caplog, flags
):
    monkeypatch.chdir(tmp_path)
    headers = {"content-type": "application/octet-stream", "content-disposition": 'attachment; filename="fifo.tar.gz"'}
    published = project(has_files=True)
    saved = [published, published, httpx.Response(200, content=b"files", headers=headers)]
    unread = [httpx.Response(500, json={"detail": "Internal Server Error"})] * api_request.RETRY_ATTEMPTS
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4, has_files=True), DONE, published]
    # Text reads them for its counts, before the save, and --json for its result, after it.
    api_server(
        ENABLED, snapshot(), snapshot(), PROMPTED, *stopped, *([*saved, *unread] if flags else [*unread, *saved])
    )

    assert run("submit", "Prove it", "--wait", *flags) == 0

    assert (tmp_path / "fifo.tar.gz").read_bytes() == b"files"
    if flags:
        result = json.loads(capsys.readouterr().out)
        # As for a project with tasks whose properties can't be read.
        assert (result["properties"], result["property_counts"], result["requested_counts"]) == (None, None, None)
        assert (result["task"]["status"], result["result_path"]) == ("COMPLETE", "fifo.tar.gz")
    else:
        assert "Task complete!" in caplog.messages
        assert not any(logged.startswith("Properties:") for logged in caplog.messages)


PAUSED = snapshot("paused", index=4, pause_reason="credit_check_in", credit_check_in=CHECK_IN)


@pytest.mark.parametrize(
    ("flags", "served", "code"),
    [
        ([], [snapshot(), PROMPTED, PROMPTED], 0),
        ([], [PAUSED, PROMPTED], 0),
        (
            ["--wait"],
            [snapshot(), PROMPTED, events(event(4, "credit_check_in", **CHECK_IN)), PAUSED, PROMPTED, project()],
            10,
        ),
    ],
    ids=["while Aristotle works", "paused", "a wait that ends paused"],
)
def test_show_reads_no_properties_of_a_conversation_where_its_text_shows_none(api_server, caplog, flags, served, code):
    requests = api_server(project(), *served)

    # Off a terminal, where show doesn't follow it without a wait.
    with patch.object(progress_utils, "stdout_is_terminal", return_value=False):
        assert run("show", PROJECT_ID, *flags) == code

    # Its text counts them only once the run ends.
    assert not any(path.endswith("/properties") for path in paths(requests))
    assert len(requests) == 1 + len(served)


def test_a_wait_reads_a_conversation_s_properties_once_aristotle_stops(api_server, capsys):
    requests = api_server(
        project(),
        snapshot(),
        PROMPTED,
        events(status_event(4, "idle")),
        snapshot("idle", index=4),
        DONE,
        project(),
        property_page(stated("proved"), next_page_token="after-proved"),
        property_page(stated("refuted")),
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    result = json.loads(capsys.readouterr().out)
    assert [listed["declaration_id"] for listed in result["properties"]] == ["p-proved", "p-refuted"]
    # Not at each read of the project while it was followed.
    assert [path.endswith("/properties") for path in paths(requests)] == [False] * 7 + [True] * 2


def test_show_pages_through_the_events(api_server, capsys, caplog):
    page = events(message(28, "user", "Prove it"), message(29, "agent", "FIFO holds."), next_before=28)
    requests = api_server(project(), snapshot("idle", index=30), DONE, page, property_page())

    assert run("show", PROJECT_ID, "--limit", "2", "--pagination-key", "30") == 0

    assert dict(requests[3].url.params) == {"before": "30", "limit": "500", "wait": "0"}
    assert caplog.messages[2:] == [
        "MESSAGE: Prove it",
        "AGENT_FOLLOW_UP: FIFO holds.",
        "Pagination key for next page: 28",
    ]


def test_show_reads_earlier_events_until_it_has_as_many_as_asked_for(api_server, caplog):
    # The server counts every event toward a page, and most are of kinds a task shows nothing for, such as a tool call's.
    latest = events(
        event(7, "tool_call", tool_call_id="c-2", activity="Ran a command"),
        event(8, "tool_result", tool_call_id="c-2"),
        message(9, "agent", "FIFO holds."),
        next_before=7,
    )
    earlier = events(
        message(1, "user", "Prove it"),
        message(2, "agent", "On it."),
        message(3, "user", "And that it is bounded"),
        event(4, "tool_call", tool_call_id="c-1", activity="Ran a command"),
    )
    requests = api_server(project(), snapshot("idle", index=9), DONE, latest, earlier, property_page())

    assert run("show", PROJECT_ID, "--limit", "2") == 0

    assert requests[4].url.params["before"] == "7"
    assert caplog.messages[2:] == [
        "MESSAGE: And that it is bounded",
        "AGENT_FOLLOW_UP: FIFO holds.",
        # The events before the older of the two.
        "Pagination key for next page: 3",
    ]


def test_show_refuses_a_pagination_key_that_is_not_one_of_its_own(api_server, capsys):
    api_server(project(), snapshot("idle", index=30), DONE)

    assert run("show", PROJECT_ID, "--limit", "2", "--pagination-key", "2026-11-01T12:00:00") == 2

    assert "--pagination-key was rejected; pass the key the previous page printed." in capsys.readouterr().err


def test_show_takes_the_project_s_id_as_its_task_s(api_server, capsys):
    requests = api_server(project(), snapshot("idle", index=4), DONE, property_page())

    assert run("show", PROJECT_ID, "--task", PROJECT_ID.upper(), "--json") == 0

    assert json.loads(capsys.readouterr().out)["task"]["agent_task_id"] == PROJECT_ID
    assert paths(requests)[0] == f"GET /project/{PROJECT_ID}"


@pytest.mark.parametrize("command", ["show", "properties"])
def test_a_conversation_that_the_server_cannot_read_is_not_found(api_server, caplog, command):
    # Its record still marks it a conversation, as once the account's conversations are turned off.
    api_server(project(), NOT_OFFERED)

    assert run(command, PROJECT_ID) == 4

    assert caplog.messages == [f"Project {PROJECT_ID} not found or not accessible."]


def test_show_says_a_newer_version_may_be_needed_for_a_conversation_it_cannot_read(api_server, caplog, monkeypatch):
    monkeypatch.setattr(api_request, "getproxies", dict)
    # Without a field this version reads.
    body = {name: value for name, value in json.loads(snapshot().content).items() if name != "title"}
    api_server(project(), *(lambda request: httpx.Response(200, json=body) for _ in range(api_request.RETRY_ATTEMPTS)))

    assert run("show", PROJECT_ID) == 3

    assert caplog.messages[-1].endswith(
        "was 200 OK with JSON this version of aristotlelib can't read (title: Field required): a proxy may have "
        "answered instead, or a newer aristotlelib may be needed."
    )


def test_show_reads_the_answer_of_an_older_server_without_the_fields_that_may_be_null(api_server, caplog):
    # A server that predates such a field leaves it out, where a newer one sends null. This one predates the route of
    # a project's properties too, and sends them with the project.
    proved = {name: value for name, value in stated("proved").items() if name not in ("name", "unresolved_reason")}
    proved["files"] = [{"kind": "source", "file": {"path": "queue.c"}}]
    body = json.loads(snapshot("idle", index=4, properties=[proved]).content)
    del body["pause_reason"], body["credit_check_in"], body["archived_at"]
    history = events(
        message(1, "user", "Prove it"),
        event(2, "property", property_id="p-proved", property=proved),
        message(3, "agent", "FIFO holds."),
        event(4, "status", status="idle"),
    )
    api_server(project(), httpx.Response(200, json=body), history, history, NOT_OFFERED)

    assert run("show", PROJECT_ID, "--limit", "4") == 0

    assert caplog.messages[2:] == [
        "MESSAGE: Prove it",
        "PROPERTY_MODIFIED: The queue is proved: proved",
        "AGENT_FOLLOW_UP: FIFO holds.",
        "Finished",
        "Properties: 1 proved · 0 refuted · 0 in progress",
    ]


def test_show_reads_an_answer_with_values_of_a_newer_server_and_without_fields_it_never_reads(api_server, caplog):
    # The API adds values and fields, and an older server sends fewer fields than the API's document names.
    proof = {"kind": "proof", "file": {"path": "proofs/fifo.txt", "size": 9}, "anchor": None, "line_range": None}
    properties = [stated("proved") | {"files": [proof], "of_a_newer_server": 1}, stated("assumed")]
    body = json.loads(snapshot("idle", index=4, of_a_newer_server=[1]).content)
    del body["visibility"], body["owner_name"], body["restoring_files"]
    api_server(project(), httpx.Response(200, json=body), DONE, property_page(*properties))

    assert run("show", PROJECT_ID) == 0

    assert caplog.messages[0].startswith("COMPLETE (started ")
    # A status this version doesn't know counts as in progress.
    assert caplog.messages[2:] == ["Properties: 1 proved · 0 refuted · 1 in progress"]


async def test_a_property_says_whether_it_is_finalized_and_where_its_specification_is_where_the_server_says(api_server):
    spec = {"kind": "spec", "file": {"path": "Spec/Queue.lean"}, "anchor": None}
    sent = stated("proved") | {"finalized": True, "files": [spec | {"line_range": {"start_line": 3, "end_line": 9}}]}
    # A server that predates the fields leaves them out, though finalized is never null. It predates the route of a
    # project's properties too, and sends them with the project.
    unsent = {
        name: value for name, value in stated("proved").items() if name != "lean_declaration_fully_qualified_name"
    }
    api_server(snapshot("idle", index=4, properties=[sent, unsent | {"files": [spec]}]), NOT_OFFERED)

    read = await (await Conversation.from_id(PROJECT_ID)).get_properties()

    assert [(listed.finalized, listed.files[0].line_range) for listed in read] == [
        (True, ProjectFileLineRange(start_line=3, end_line=9)),
        (None, None),
    ]


def test_show_reads_past_the_events_it_has_no_use_for(api_server, caplog):
    # Every project's events hold kinds this version leaves out, such as a tool call's, and a newer server adds more.
    page = events(
        message(1, "user", "Prove it"),
        event(2, "tool_call", tool_call_id="c-1", activity="Ran a command"),
        event(3, "of_a_newer_server", anything=[1]),
        message(4, "agent", "FIFO holds."),
        # In a role that a newer server added: not Aristotle's reply, and no new prompt.
        message(5, "reviewer", "Checked."),
        status_event(6, "idle"),
    )
    api_server(project(), snapshot("idle", index=6), page, page, property_page())

    assert run("show", PROJECT_ID, "--limit", "10") == 0

    assert caplog.messages[0].startswith("COMPLETE (started ")
    assert caplog.messages[1] == "FIFO holds."
    assert caplog.messages[2:] == ["MESSAGE: Prove it", "AGENT_FOLLOW_UP: FIFO holds.", "Finished"]


def test_a_conversation_stopped_before_its_reply_reads_as_canceled(api_server, caplog):
    stopped = events(message(1, "user", "Prove it"), status_event(2, "running"), status_event(3, "idle"))
    api_server(project(), snapshot("idle", index=3), stopped, property_page(stated("proved")))

    assert run("show", PROJECT_ID, "--wait") == 3

    assert caplog.messages[0].startswith("CANCELED (started ")
    # What it proved before the cancel stands.
    assert "Properties: 1 proved · 0 refuted · 0 in progress" in caplog.messages
    assert any(
        logged.startswith("Task was canceled. Resume it on the same project with:") for logged in caplog.messages
    )


def test_a_conversation_idle_before_its_reply_is_not_canceled_where_the_server_says_its_prompt_has_not_ended(
    api_server, caplog
):
    # A null from the server, where one that predates the field leaves it out: the prompt may wait to go on.
    idle = events(message(1, "user", "Prove it"), status_event(2, "running"), status_event(3, "idle"))
    api_server(project(), snapshot("idle", index=3, unresolved_reason=None), idle, property_page())

    assert run("show", PROJECT_ID, "--wait") == 0

    assert caplog.messages[0].startswith("COMPLETE (started ")


@pytest.mark.parametrize(
    ("questions", "code", "status"),
    [([], 3, "CANCELED"), ([question()], 10, "COMPLETE")],
    ids=["a cancel", "a wait for an answer"],
)
def test_a_wait_tells_a_cancel_from_a_wait_for_an_answer_where_the_server_does_not_say_how_the_prompt_ended(
    api_server, capsys, questions, code, status
):
    last = [*(event(3, "question", question=asked) for asked in questions), status_event(4, "idle")]
    # Neither read of the project says how the prompt ended: the one the wait begins with, nor the one after it stops.
    api_server(
        project(),
        snapshot(),
        PROMPTED,
        events(*last),
        snapshot("idle", index=4, questions=questions),
        events(message(1, "user", "Prove it"), status_event(2, "running"), *last),
        project(),
        property_page(),
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == code

    assert json.loads(capsys.readouterr().out)["task"]["status"] == status


def lookup(name: str, id_prefix: str | None = None) -> httpx.Response:
    """The list of projects with tasks, from a server that filters it, where ``name`` names none."""
    return httpx.Response(200, json={"projects": [], "pagination_key": None, "name": name, "id_prefix": id_prefix})


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize(
    ("reference", "id_prefix"), [("fifo", None), (PROJECT_ID[:8], PROJECT_ID[:8])], ids=["name", "id prefix"]
)
def test_a_name_or_an_id_prefix_finds_a_conversation(api_server, capsys, reference, id_prefix):
    conversations = [summary(OLD, "2026-11-01T00:00:00"), summary(PROJECT_ID, CREATED_AT) | {"title": "fifo"}]
    requests = api_server(
        lookup(reference, id_prefix),
        httpx.Response(200, json={"projects": conversations, "next_page_token": None}),
        project(),
        snapshot("idle", index=4),
        DONE,
        property_page(),
    )

    assert run("show", reference, "--json") == 0

    assert json.loads(capsys.readouterr().out)["project_id"] == PROJECT_ID
    assert paths(requests)[:3] == ["GET /project", "GET /projects", f"GET /project/{PROJECT_ID}"]
    assert dict(requests[1].url.params) == {"limit": "100", "archived": "false"}


@pytest.mark.usefixtures("project_lookup")
def test_a_name_that_nothing_has_is_looked_for_in_both_lists(api_server, caplog):
    requests = api_server(lookup("fifo"), NOT_OFFERED, lookup("fifo"), NOT_OFFERED)

    assert run("show", "fifo") == 4

    assert caplog.messages == ["No project is named 'fifo'."]
    # A server with no conversations answers each of the two lists once: for unarchived projects, then archived ones.
    assert paths(requests) == ["GET /project", "GET /projects", "GET /project", "GET /projects"]


def named(*with_tasks: dict) -> httpx.Response:
    """The list of projects with tasks, from a server that filters it by the name fifo, which ``with_tasks`` have in
    some case."""
    return httpx.Response(200, json={"projects": list(with_tasks), "pagination_key": None, "name": "fifo"})


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize(
    "command", [["show", "fifo"], ["delete", "fifo", "--yes"]], ids=["a command that reads", "one that deletes"]
)
def test_a_name_that_a_project_with_tasks_and_a_conversation_share_names_both(api_server, caplog, command):
    with_tasks = listed(OLD, "2026-11-01T00:00:00", description="fifo", **{MARK: False})
    conversations = [summary(PROJECT_ID, CREATED_AT) | {"title": "fifo"}]
    requests = api_server(
        named(with_tasks), httpx.Response(200, json={"projects": conversations, "next_page_token": None})
    )

    # A message makes a project with tasks a conversation, so projects with one name end up on both lists. A lookup
    # that stops at the project with tasks reads or deletes it, where the conversation may be the one meant.
    assert run(*command) == 2

    said = caplog.messages[0].splitlines()
    assert said[0] == "'fifo' matches 2 projects. Give the id of one instead:"
    assert [line.split()[0] for line in said[1:]] == [PROJECT_ID, OLD]
    assert paths(requests) == ["GET /project", "GET /projects"]


@pytest.mark.usefixtures("project_lookup")
def test_the_start_of_the_id_of_a_project_with_tasks_takes_no_read_of_the_conversations(api_server):
    # Their list is slow, and an id that starts as the reference does is no conversation's.
    found = {"projects": [listed(OLD, **{MARK: False})], "pagination_key": None, "name": OLD[:8], "id_prefix": OLD[:8]}
    requests = api_server(httpx.Response(200, json=found), httpx.Response(200, json={"agent_tasks": []}))

    assert run("tasks", OLD[:8], "--json") == 0

    assert paths(requests) == ["GET /project", f"GET /project/{OLD}/tasks"]


@pytest.mark.usefixtures("project_lookup")
def test_a_conversation_s_exact_name_wins_over_a_project_with_tasks_named_in_another_case(api_server):
    with_tasks = listed(OLD, "2026-11-01T00:00:00", description="FIFO", **{MARK: False})
    conversations = [summary(PROJECT_ID, CREATED_AT) | {"title": "fifo"}]
    requests = api_server(
        named(with_tasks),
        httpx.Response(200, json={"projects": conversations, "next_page_token": None}),
        project(),
        snapshot("idle", index=4),
        DONE,
        property_page(),
    )

    assert run("show", "fifo", "--json") == 0

    # A lookup that stops at the project with tasks reads that project.
    assert paths(requests)[:3] == ["GET /project", "GET /projects", f"GET /project/{PROJECT_ID}"]


@pytest.mark.usefixtures("project_lookup")
@pytest.mark.parametrize("filtered", [True, False], ids=["every project with tasks", "2,000 of them"])
def test_a_name_not_found_says_how_many_conversations_the_lookup_read(api_server, caplog, filtered):
    # The conversations' list goes on past the 5 pages a lookup reads, which is the fewer projects of the two lists.
    more = httpx.Response(200, json={"projects": [summary(OLD, "2026-11-01T00:00:00")], "next_page_token": "more"})
    none_archived = httpx.Response(200, json={"projects": [], "next_page_token": None})
    # A server that takes no name filter, whose list of projects with tasks goes on past the 20 pages a lookup reads.
    unfiltered = {"projects": [listed(OLD, description="queue", **{MARK: False})], "pagination_key": "more"}
    with_tasks = [lookup("fifo")] if filtered else [httpx.Response(200, json=unfiltered)] * 20
    api_server(*with_tasks, *[more] * 5, lookup("fifo"), none_archived)

    assert run("show", "fifo") == 4

    assert caplog.messages[-1] == (
        "No project is named 'fifo' among your 500 most recent projects. Use the full id of an older one."
    )


@pytest.mark.usefixtures("project_lookup")
def test_a_name_finds_once_a_project_that_both_lists_hold(api_server):
    # As a project with tasks that a message made a conversation, should a server list it among both kinds.
    conversations = [summary(PROJECT_ID, CREATED_AT) | {"title": "fifo"}]
    requests = api_server(
        named(listed(description="fifo")),
        httpx.Response(200, json={"projects": conversations, "next_page_token": None}),
        project(),
        snapshot("idle", index=4),
        DONE,
        property_page(),
    )

    assert run("show", "fifo", "--json") == 0

    assert paths(requests)[:3] == ["GET /project", "GET /projects", f"GET /project/{PROJECT_ID}"]


NO_DECLARATIONS = httpx.Response(200, json={"declarations": [], "pagination_key": None})


def test_properties_lists_what_a_conversation_states(api_server, capsys):
    proved = stated("proved", name="Queue.fifo")
    history = events(
        message(1, "user", "Prove it"),
        event(2, "property", property_id="p-proved", property=proved, change="added", previous=None),
        event(3, "property", property_id="p-proved", property=proved, change="revised", previous=proved)
        | {"created_at": "2026-11-01T12:30:00Z"},
        message(4, "agent", "FIFO holds."),
        status_event(5, "idle"),
    )
    properties = [proved, stated("refuted"), stated("unresolved", "out_of_budget"), stated("definition")]
    requests = api_server(project(), snapshot("idle", index=5), history, property_page(*properties))

    assert run("properties", PROJECT_ID, "--json", "--sort", "name") == 0

    listed_properties = json.loads(capsys.readouterr().out)["declarations"]
    assert [
        (declared["name"], declared["status_name"], declared["failure_reason_name"]) for declared in listed_properties
    ] == [
        ("Queue.fifo", "PROVED", None),
        ("The queue is refuted", "REFUTED", None),
        ("The queue is unresolved", "FAILED", "OUT_OF_BUDGET"),
    ]
    fifo = listed_properties[0]
    assert (fifo["declaration_id"], fifo["source_file"], fifo["artifact_paths"]) == (
        "p-proved",
        "queue.c",
        ["reports/proved.txt"],
    )
    # When its events say it was first and last stated.
    assert (fifo["created_at"], fifo["last_updated"]) == (
        "2026-11-01T12:00:00.123456+00:00",
        "2026-11-01T12:30:00+00:00",
    )
    # Nothing asks for the declarations of the tasks it had before a message made it a conversation: it keeps those,
    # and they hid what it states now.
    assert paths(requests) == [
        f"GET /project/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/events",
        f"GET /projects/{PROJECT_ID}/properties",
    ]


def test_properties_says_who_stated_each_of_a_conversation_s_properties(api_server, capsys):
    properties = [
        stated("proved", name="Asked") | {"source": "user"},
        stated("refuted", name="Proposed") | {"source": "agent"},
        stated("unresolved", name="Unsaid"),
        stated("unresolved", name="Unrecorded") | {"source": None},
        # A value this version doesn't know, as the field's description says more can come.
        stated("unresolved", name="Unknown") | {"source": "reviewer"},
    ]
    api_server(project(), snapshot("idle", index=4), DONE, property_page(*properties))

    assert run("properties", PROJECT_ID, "--json", "--status", "ALL", "--sort", "name") == 0

    listed_properties = json.loads(capsys.readouterr().out)["declarations"]
    assert [(declared["name"], declared["source_name"]) for declared in listed_properties] == [
        ("Asked", "USER"),
        ("Proposed", "AGENT"),
        ("Unknown", "UNKNOWN"),
        ("Unrecorded", "UNKNOWN"),
        ("Unsaid", "UNKNOWN"),
    ]


def test_show_counts_the_ones_you_asked_for_apart_from_those_aristotle_proposed(api_server, capsys, caplog):
    # One with no recorded source still counts as asked for.
    properties = [
        stated("proved") | {"source": "user"},
        stated("refuted") | {"source": "agent"},
        stated("unresolved", "canceled"),
    ]
    served = (project(), snapshot("idle", index=4), DONE, property_page(*properties))
    api_server(*served, *served)

    assert run("show", PROJECT_ID, "--json") == 0
    assert run("show", PROJECT_ID) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["property_counts"] == {"proved": 1, "refuted": 1, "in_progress": 0, "unresolved": 1}
    assert result["requested_counts"] == {"proved": 1, "refuted": 0, "in_progress": 0, "unresolved": 1}
    assert caplog.messages[-2:] == [
        "Properties: 1 proved · 1 refuted · 0 in progress · 1 unresolved",
        "You asked for 2: 1 proved · 0 refuted · 0 in progress · 1 unresolved",
    ]


REASON = "A lost item corrupts every message after it."


def rated(status: str, name: str, priority: str | None, unresolved_reason: str | None = None) -> dict:
    """A property stated under ``name``, with the ``priority`` Aristotle rated, if any, as the server sends it to a
    viewer the web app shows priority to."""
    reason = None if priority is None else REASON
    return stated(status, unresolved_reason, name) | {
        "property_id": f"p-{name}",
        "priority": priority,
        "priority_reason": reason,
    }


RATED = [
    rated("proved", "Pushes.low", "low"),
    rated("in_progress", "Pops.high", "high"),
    rated("proved", "Unrated", None),
    rated("refuted", "Wraps.high", "high"),
    rated("unresolved", "Grows.medium", "medium", "out_of_budget"),
]


def test_properties_lists_a_conversation_s_properties_by_priority_where_aristotle_rated_them(api_server, capsys):
    served = (project(), snapshot("idle", index=4), DONE, property_page(*RATED))
    api_server(*served, *served, *served)

    assert run("properties", PROJECT_ID, "--json") == 0
    listed = json.loads(capsys.readouterr().out)["declarations"]
    # High first, the refuted before the in progress, then medium, low and the unrated.
    assert [(declared["name"], declared["priority"], declared["priority_reason"]) for declared in listed] == [
        ("Wraps.high", "high", REASON),
        ("Pops.high", "high", REASON),
        ("Grows.medium", "medium", REASON),
        ("Pushes.low", "low", REASON),
        ("Unrated", None, None),
    ]

    assert run("properties", PROJECT_ID) == 0
    header, _, *rows = capsys.readouterr().out.splitlines()
    assert header.split()[:3] == ["NAME", "PRIORITY", "STATUS"]
    assert [row.split()[:2] for row in rows] == [
        ["Wraps.high", "High"],
        ["Pops.high", "High"],
        ["Grows.medium", "Medium"],
        ["Pushes.low", "Low"],
        ["Unrated", "-"],
    ]

    assert run("properties", PROJECT_ID, "--json", "--sort", "name") == 0
    listed = json.loads(capsys.readouterr().out)["declarations"]
    assert [declared["name"] for declared in listed] == [
        "Grows.medium",
        "Pops.high",
        "Pushes.low",
        "Unrated",
        "Wraps.high",
    ]


def test_properties_lists_a_conversation_without_priorities_as_before(api_server, capsys):
    unrated = [rated("proved", "Pushes", None), rated("refuted", "Wraps", None)]
    served = (project(), snapshot("idle", index=4), DONE, property_page(*unrated))
    api_server(*served, *served)

    assert run("properties", PROJECT_ID) == 0
    header = capsys.readouterr().out.splitlines()[0]
    assert "PRIORITY" not in header.split()

    # --sort priority still takes it: the refuted first, as no property has a priority.
    assert run("properties", PROJECT_ID, "--json", "--sort", "priority") == 0
    listed = json.loads(capsys.readouterr().out)["declarations"]
    assert [(declared["name"], declared["priority"]) for declared in listed] == [("Wraps", None), ("Pushes", None)]


def test_property_shows_the_priority_aristotle_rated_and_why(api_server, capsys):
    # Each property cites lines of its public specification, which `property` downloads for its statement.
    served = (project(), snapshot("idle", index=4), DONE, property_page(*RATED), spec_file(CITED_SPEC))
    api_server(*served, *served)

    assert run("property", PROJECT_ID, "Wraps.high") == 0
    record = capsys.readouterr().out.splitlines()
    at = record.index("Priority:")
    assert record[at + 1] == f"  High. {REASON}"

    assert run("property", PROJECT_ID, "Unrated") == 0
    assert "Priority:" not in capsys.readouterr().out.splitlines()


def test_properties_keeps_the_priority_order_and_column_when_the_filters_leave_only_unrated_rows(api_server, capsys):
    # Listed newest first, Pops would come before Pushes: every property here was stated at the project's start.
    properties = [
        rated("refuted", "Wraps.high", "high"),
        rated("in_progress", "Pops", None),
        rated("proved", "Pushes", None),
    ]
    served = (project(), snapshot("idle", index=4), DONE, property_page(*properties))
    api_server(*served, *served)
    narrowed = ("--status", "PROVED", "--status", "IN_PROGRESS")

    assert run("properties", PROJECT_ID, *narrowed) == 0
    header, _, *rows = capsys.readouterr().out.splitlines()
    # The project has a rated property, so the order is by priority and the column says so.
    assert header.split()[:3] == ["NAME", "PRIORITY", "STATUS"]
    assert [row.split()[:2] for row in rows] == [["Pushes", "-"], ["Pops", "-"]]

    assert run("properties", PROJECT_ID, *narrowed, "--json") == 0
    listed = json.loads(capsys.readouterr().out)["declarations"]
    assert [(declared["name"], declared["priority"]) for declared in listed] == [("Pushes", None), ("Pops", None)]


def test_properties_lists_a_priority_this_version_doesnt_know_after_low_and_before_the_unrated(api_server, capsys):
    properties = [
        rated("proved", "Unrated", None),
        # By name alone, it would list after Unrated.
        rated("proved", "Wraps.critical", "critical"),
        rated("proved", "Pushes.low", "low"),
    ]
    served = (project(), snapshot("idle", index=4), DONE, property_page(*properties))
    api_server(*served)

    assert run("properties", PROJECT_ID) == 0
    _, _, *rows = capsys.readouterr().out.splitlines()
    assert [row.split()[:2] for row in rows] == [
        ["Pushes.low", "Low"],
        ["Wraps.critical", "critical"],
        ["Unrated", "-"],
    ]


def test_a_definition_has_no_priority_whatever_the_server_sends(api_server, capsys):
    definition = stated("definition") | {"priority": "high", "priority_reason": REASON}
    served = (project(), snapshot("idle", index=4), DONE, property_page(stated("proved"), definition))
    api_server(*served, *served)

    assert run("properties", PROJECT_ID, "--kind", "definition", "--json") == 0
    [listed] = json.loads(capsys.readouterr().out)["declarations"]
    assert (listed["priority"], listed["priority_reason"]) == (None, None)

    assert run("properties", PROJECT_ID, "--kind", "definition") == 0
    assert "PRIORITY" not in capsys.readouterr().out.splitlines()[0].split()


def test_property_shows_a_priority_without_a_reason_as_its_level_alone(api_server, capsys):
    unexplained = rated("refuted", "Wraps.high", "high") | {"priority_reason": None}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(unexplained), spec_file(CITED_SPEC))

    assert run("property", PROJECT_ID, "Wraps.high") == 0
    record = capsys.readouterr().out.splitlines()
    assert record[record.index("Priority:") + 1] == "  High."


def test_properties_lists_a_conversation_s_definitions(api_server, capsys):
    properties = [stated("proved"), stated("definition")]
    api_server(project(), snapshot("idle", index=4), DONE, property_page(*properties))

    assert run("properties", PROJECT_ID, "--kind", "definition", "--json") == 0

    (definition,) = json.loads(capsys.readouterr().out)["declarations"]
    assert (definition["name"], definition["declaration_type_name"]) == ("The queue is definition", "DEFINITION")


def test_properties_of_a_project_with_tasks_asks_nothing_of_a_conversation(api_server, caplog):
    requests = api_server(project(**{MARK: False}), NO_DECLARATIONS)

    assert run("properties", PROJECT_ID) == 0

    assert caplog.messages == ["No properties found."]
    assert len(requests) == 2


SPEC = "module\n\n/-- The queue keeps its order. -/\npublic def fifo : Prop :=\n  KeepsOrder\n"

CITED_SPEC = (
    "module\n"
    "\n"
    "/-- The queue keeps its order, and never loses or makes up an item. -/\n"
    "public def fifo : Prop :=\n"
    "  KeepsOrder ∧\n"
    "  NeverLoses ∧\n"
    "  NeverMakesUp ∧\n"
    "  Bounded ∧\n"
    "  Live\n"
    "\n"
    "public def lossless : Prop :=\n"
    "  NeverLoses\n"
)
"""A public specification whose lines 3 to 9, those stated() cites, are the whole declaration of fifo."""


def spec_file(text: str = SPEC) -> httpx.Response:
    return httpx.Response(200, content=text.encode(), headers={"content-type": "application/octet-stream"})


def test_property_shows_one_a_conversation_states(api_server, capsys, caplog):
    lines = {"start_line": 3, "end_line": 5}
    spec = {"kind": "spec", "file": {"path": "Spec/Queue.lean"}, "anchor": None, "line_range": lines}
    proved = stated("proved", name="Queue.fifo")
    properties = [proved | {"files": [spec, *proved["files"][1:]]}, stated("refuted")]
    requests = api_server(project(), snapshot("idle", index=4), DONE, property_page(*properties), spec_file())

    assert run("property", PROJECT_ID, "fifo") == 0

    record = capsys.readouterr().out.splitlines()
    assert record[0] == "Queue.fifo"
    # The line that the property points at comes with the property's file, and its public specification is a file of
    # a kind of its own, which states it at its lines.
    for line in (
        "Status:        PROVED",
        "Source:        queue.c",
        "Anchor:        int push(int value);",
        "Generated:     Spec/Queue.lean",
        "Artifacts:     reports/proved.txt",
    ):
        assert line in record
    statement = record.index("Lean statement:")
    assert record[statement + 1 : statement + 4] == [
        "/-- The queue keeps its order. -/",
        "public def fifo : Prop :=",
        "  KeepsOrder",
    ]
    assert requests[-1].url.params["file_path"] == "Spec/Queue.lean"
    assert f"aristotle download {PROJECT_ID} --artifact reports/proved.txt" in caplog.text
    assert "WARNING" not in caplog.text


def test_property_json_gives_a_conversation_s_property_with_its_statement(api_server, capsys):
    api_server(project(), snapshot("idle", index=4), DONE, property_page(stated("proved")), spec_file(CITED_SPEC))

    assert run("property", PROJECT_ID, "p-proved", "--json") == 0

    record = json.loads(capsys.readouterr().out)
    assert (record["filename"], record["artifact_paths"]) == ("Spec/Queue.lean", ["reports/proved.txt"])
    assert record["lean_code"] == "\n".join(CITED_SPEC.split("\n")[2:9])


RUNNING_SHOWN = (
    "WARNING: Aristotle is still working, so the Lean statement is lines 3 to 9 of Spec/Queue.lean as last published, "
    "which can lag the property and may not hold its statement yet."
)


@pytest.mark.parametrize(
    ("conversation", "served", "shown", "warning"),
    [
        ("running", spec_file(CITED_SPEC), CITED_SPEC.split("\n")[2], RUNNING_SHOWN),
        # A version of the file whose lines 3 to 9 run across two declarations.
        (
            "running",
            spec_file(SPEC * 2),
            "-",
            "WARNING: Aristotle is still working, and Spec/Queue.lean as last published has no whole declaration at "
            "lines 3 to 9 yet, so no Lean statement shows: the file can lag the property.",
        ),
        # A property listed before the project published its file: the API lists only those it did, so it takes a race.
        (
            "running",
            NOT_OFFERED,
            "-",
            "WARNING: Aristotle is still working, and the download found no Spec/Queue.lean, so no Lean "
            "statement shows.",
        ),
        # A run paused at a credit check-in hasn't ended either, though nothing works on it.
        (
            "paused",
            spec_file(CITED_SPEC),
            CITED_SPEC.split("\n")[2],
            "WARNING: Aristotle's run is paused, so the Lean statement is lines 3 to 9 of Spec/Queue.lean as last "
            "published, which can lag the property and may not hold its statement yet.",
        ),
        (
            "paused",
            spec_file(SPEC * 2),
            "-",
            "WARNING: Aristotle's run is paused, and Spec/Queue.lean as last published has no whole declaration at "
            "lines 3 to 9 yet, so no Lean statement shows: the file can lag the property.",
        ),
        (
            "paused",
            NOT_OFFERED,
            "-",
            "WARNING: Aristotle's run is paused, and the download found no Spec/Queue.lean, so no Lean "
            "statement shows.",
        ),
    ],
    ids=[
        "running_shown",
        "running_not_shown",
        "running_unpublished",
        "paused_shown",
        "paused_not_shown",
        "paused_unpublished",
    ],
)
def test_property_says_a_conversation_s_statement_can_lag_until_its_run_ends(
    api_server, capsys, caplog, conversation, served, shown, warning
):
    # The project's own record says IDLE, with no run, as a conversation's always does: how its run stands comes from
    # the conversation that its properties are read from.
    api_server(project(), snapshot(conversation, index=4), DONE, property_page(stated("proved")), served)

    assert run("property", PROJECT_ID, "p-proved") == 0

    record = capsys.readouterr().out.splitlines()
    assert record[record.index("Lean statement:") + 1] == shown
    assert [message for message in caplog.messages if message.startswith("WARNING")] == [warning]


def test_property_does_not_warn_when_the_record_says_running_but_the_conversation_is_idle(api_server, capsys, caplog):
    # A full id reads the project before the run ends, and its properties after: the conversation they're read from,
    # idle, says how the run stands, not the record.
    api_server(
        project(status=1), snapshot("idle", index=4), DONE, property_page(stated("proved")), spec_file(CITED_SPEC)
    )

    assert run("property", PROJECT_ID, "p-proved") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[lines.index("Lean statement:") + 1] == CITED_SPEC.split("\n")[2]
    assert not [message for message in caplog.messages if message.startswith("WARNING")]


@pytest.mark.usefixtures("project_lookup", "status_read")
@pytest.mark.parametrize(
    ("conversation", "warning"),
    [
        ("running", RUNNING_SHOWN),
        ("paused", RUNNING_SHOWN.replace("Aristotle is still working", "Aristotle's run is paused")),
    ],
    ids=["running", "paused"],
)
def test_property_says_a_conversation_s_statement_can_lag_where_the_start_of_its_id_finds_its_listed_record(
    api_server, caplog, conversation, warning
):
    # A message makes a project with tasks a conversation, which a server can list among them, its record saying IDLE
    # with no run. Found there by the start of its id, the project is that record, as nothing reads its run.
    found = {"projects": [listed()], "pagination_key": None, "name": PROJECT_ID[:8], "id_prefix": PROJECT_ID[:8]}
    requests = api_server(
        httpx.Response(200, json=found),
        snapshot(conversation, index=4),
        DONE,
        property_page(stated("proved")),
        spec_file(CITED_SPEC),
    )

    assert run("property", PROJECT_ID[:8], "p-proved") == 0

    assert [message for message in caplog.messages if message.startswith("WARNING")] == [warning]
    assert paths(requests)[:2] == ["GET /project", f"GET /projects/{PROJECT_ID}"]


NOT_ONE_DECLARATION = (
    "WARNING: Lines {} to {} of Spec/Queue.lean aren't one whole declaration whose text the file holds only once, as "
    "`aristotle ci setup` checks a statement, so no Lean statement shows."
)


@pytest.mark.parametrize(
    ("text", "lines", "warning"),
    [
        ((SPEC * 2), (3, 9), NOT_ONE_DECLARATION.format(3, 9)),
        (SPEC, (5, 5), NOT_ONE_DECLARATION.format(5, 5)),
        (SPEC, (3, 4), NOT_ONE_DECLARATION.format(3, 4)),
        # The whole declaration of fifo, whose text the file holds twice.
        ((SPEC * 2), (3, 5), NOT_ONE_DECLARATION.format(3, 5)),
        # A version of the file shorter than the lines the property cites.
        (SPEC, (3, 9), "WARNING: Spec/Queue.lean has no lines 3 to 9, so no Lean statement shows."),
    ],
    ids=["across_two_declarations", "inside_a_declaration", "part_of_a_declaration", "held_twice", "too_short"],
)
def test_property_says_why_it_shows_no_statement_where_a_conversation_s_lines_are_not_one_whole_declaration(
    api_server, capsys, caplog, text, lines, warning
):
    # As a published file that lags the property can hold other text at its lines.
    proved = stated("proved")
    spec = proved["files"][0] | {"line_range": {"start_line": lines[0], "end_line": lines[1]}}
    proved = proved | {"files": [spec, *proved["files"][1:]]}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(proved), spec_file(text))

    assert run("property", PROJECT_ID, "p-proved", "--json") == 0

    assert json.loads(capsys.readouterr().out)["lean_code"] is None
    assert [message for message in caplog.messages if message.startswith("WARNING")] == [warning]


@pytest.mark.parametrize(
    ("kinds", "shown"),
    [
        (["counterexample"], "COUNTEREXAMPLE"),
        (["negation_proved"], "NEGATION_PROVED"),
        (["counterexample", "negation_proved"], "BOTH"),
        # A kind of a newer server, alone or beside those this version knows, and as many kinds as it sends.
        (["simulation"], "UNKNOWN"),
        (["counterexample", "simulation"], "COUNTEREXAMPLE"),
        (["counterexample", "negation_proved", "simulation"], "BOTH"),
        ([], "UNKNOWN"),
    ],
)
def test_property_says_how_a_conversation_s_property_was_refuted(api_server, capsys, kinds, shown):
    refuted = stated("refuted") | {"refutation": {"evidence": kinds, "message": "push(1) on a full queue"}}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(refuted), spec_file(CITED_SPEC))

    assert run("property", PROJECT_ID, "p-refuted") == 0

    record = capsys.readouterr().out.splitlines()
    assert f"Evidence:      {shown}" in record
    assert record[record.index("Refutation evidence:") + 1] == "  push(1) on a full queue"


def test_property_shows_no_evidence_of_a_refutation_a_server_does_not_explain(api_server, capsys):
    refuted = stated("refuted") | {"files": [], "refutation": None}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(refuted))

    assert run("property", PROJECT_ID, "p-refuted") == 0

    record = capsys.readouterr().out.splitlines()
    assert "Evidence:      UNKNOWN" in record
    assert "Refutation evidence:" not in record


DISPROOF_AND_REPRODUCER = [
    {"kind": "disproof", "file": {"path": "Proofs/Disproof.lean"}, "anchor": None, "line_range": None},
    {"kind": "artifact", "file": {"path": "repro.rs"}, "anchor": None, "line_range": None},
    {"kind": "artifact", "file": {"path": "repro.log"}, "anchor": None, "line_range": None},
]


def test_property_names_no_generated_file_for_a_conversation_s_property_without_a_specification(
    api_server, capsys, caplog
):
    refuted = stated("refuted") | {"files": DISPROOF_AND_REPRODUCER}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(refuted))

    assert run("property", PROJECT_ID, "p-refuted") == 0

    record = capsys.readouterr().out.splitlines()
    # The proof of its negation shows apart from its artifacts, under the web app's label.
    for line in (
        "Generated:     -",
        "Proof of negation: Proofs/Disproof.lean",
        "Artifacts:     repro.rs",
        "               repro.log",
    ):
        assert line in record
    assert record[record.index("Lean statement:") + 1] == "-"
    download = (
        f"aristotle download {PROJECT_ID} --artifact Proofs/Disproof.lean --artifact repro.rs --artifact repro.log"
    )
    assert download in caplog.text


def test_properties_json_gives_a_conversation_s_proof_of_negation_apart_from_its_artifacts(api_server, capsys):
    refuted = stated("refuted") | {"files": DISPROOF_AND_REPRODUCER}
    api_server(project(), snapshot("idle", index=4), DONE, property_page(refuted, stated("proved")))

    assert run("properties", PROJECT_ID, "--json", "--sort", "name") == 0

    listed = json.loads(capsys.readouterr().out)["declarations"]
    assert [(declared["disproof_paths"], declared["artifact_paths"]) for declared in listed] == [
        ([], ["reports/proved.txt"]),
        (["Proofs/Disproof.lean"], ["repro.rs", "repro.log"]),
    ]


@pytest.mark.parametrize(
    ("served", "warned"),
    [
        (httpx.Response(404, json={"detail": "Not Found"}), None),
        # As long as the lines it cites.
        (
            httpx.Response(200, content=b"\xff\n" * 9, headers={"content-type": "application/octet-stream"}),
            "the file isn't UTF-8 text.",
        ),
        (httpx.ConnectError("refused"), ""),
        # A proxy's or a gateway's 404 as an HTML page, where Aristotle's is JSON.
        (httpx.Response(404, html="<html><title>404 Not Found</title></html>"), "Error: request "),
    ],
    ids=["unpublished", "not_utf8", "unreachable", "a_proxys_html_404"],
)
def test_property_shows_a_conversation_s_property_without_a_statement_it_cannot_read(
    api_server, capsys, caplog, served, warned
):
    retries = [served] * api_request.RETRY_ATTEMPTS if isinstance(served, Exception) else [served]
    requests = api_server(project(), snapshot("idle", index=4), DONE, property_page(stated("proved")), *retries)

    assert run("property", PROJECT_ID, "p-proved") == 0

    assert requests[-1].url.params["file_path"] == "Spec/Queue.lean"
    record = capsys.readouterr().out.splitlines()
    assert "Generated:     Spec/Queue.lean" in record
    assert record[record.index("Lean statement:") + 1] == "-"
    # Where the file can't be read, nobody takes it that the property has no statement.
    warnings = [message for message in caplog.messages if message.startswith("WARNING")]
    if warned is None:
        assert warnings == []
    else:
        [warning] = warnings
        assert warning.startswith(f"WARNING: The statement in Spec/Queue.lean couldn't be read: {warned}")


def test_property_shows_a_dash_for_each_file_a_conversation_s_property_lacks(api_server, capsys):
    api_server(project(), snapshot("idle", index=4), DONE, property_page(stated("in_progress") | {"files": []}))

    assert run("property", PROJECT_ID, "p-in_progress") == 0

    record = capsys.readouterr().out.splitlines()
    for line in ("Source:        -", "Generated:     -", "Artifacts:     -"):
        assert line in record


def test_properties_reads_each_page_of_a_conversation_s_properties(api_server, capsys):
    requests = api_server(
        project(),
        snapshot("idle", index=4),
        DONE,
        property_page(stated("proved"), stated("refuted"), next_page_token="after-refuted"),
        property_page(stated("unresolved", "out_of_budget")),
    )

    assert run("properties", PROJECT_ID, "--json") == 0

    listed_properties = json.loads(capsys.readouterr().out)["declarations"]
    assert sorted(declared["declaration_id"] for declared in listed_properties) == [
        "p-proved",
        "p-refuted",
        "p-unresolved",
    ]
    assert paths(requests)[3:] == [f"GET /projects/{PROJECT_ID}/properties"] * 2
    # By creation time, which does not change, so a property that changes during the read keeps its place.
    assert [dict(request.url.params) for request in requests[3:]] == [
        {"sort": "created", "limit": "100"},
        {"sort": "created", "limit": "100", "page_token": "after-refuted"},
    ]


def test_each_read_of_a_conversation_asks_the_server_to_leave_out_its_properties(api_server):
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4), DONE]
    requests = api_server(project(), snapshot(), PROMPTED, *stopped, project(), property_page(stated("proved")))

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    # The read at the start, and the refresh when the run stops.
    reads = [request for request in requests if paths([request]) == [f"GET /projects/{PROJECT_ID}"]]
    assert [dict(request.url.params) for request in reads] == [{"properties": "false"}] * 2


@pytest.mark.parametrize("flags", [["--json"], []], ids=["json", "text"])
def test_show_lists_a_conversation_s_properties_where_the_project_answer_has_none(api_server, capsys, caplog, flags):
    # As a server that knows the parameter answers: an empty list, with the properties on their route.
    properties = [stated("proved"), stated("refuted")]
    api_server(project(), snapshot("idle", index=4, properties=[]), DONE, property_page(*properties))

    assert run("show", PROJECT_ID, *flags) == 0

    if flags:
        result = json.loads(capsys.readouterr().out)
        assert [listed["declaration_id"] for listed in result["properties"]] == ["p-proved", "p-refuted"]
        assert result["property_counts"] == {"proved": 1, "refuted": 1, "in_progress": 0, "unresolved": 0}
    else:
        assert caplog.messages[-1] == "Properties: 1 proved · 1 refuted · 0 in progress"


@pytest.mark.parametrize("properties", [[stated("proved"), stated("refuted")], []], ids=["some", "none"])
def test_properties_lists_those_the_project_holds_from_a_server_without_their_route(api_server, capsys, properties):
    # As an older server, such as a private deployment may run: it sends a project's properties with the project.
    requests = api_server(project(), snapshot("idle", index=4, properties=properties), DONE, NOT_OFFERED)

    assert run("properties", PROJECT_ID, "--json") == 0

    listed_properties = json.loads(capsys.readouterr().out)["declarations"]
    assert sorted(declared["declaration_id"] for declared in listed_properties) == [
        listed["property_id"] for listed in properties
    ]
    assert len(requests) == 4
    # It sends them though the read asked it to leave them out.
    assert dict(requests[1].url.params) == {"properties": "false"}


@pytest.mark.parametrize(
    "served",
    [
        # A server that sends no properties with a project has their route, so its 404 is about the project.
        [snapshot("idle", index=4), DONE, NOT_OFFERED],
        # One that answered the first page has the route too, whatever the project holds.
        [
            snapshot("idle", index=4, properties=[stated("proved")]),
            DONE,
            property_page(stated("refuted"), next_page_token="after-refuted"),
            NOT_OFFERED,
        ],
    ],
    ids=["a project without its properties", "a later page"],
)
def test_a_conversation_whose_properties_the_server_cannot_find_is_not_found(api_server, caplog, served):
    api_server(project(), *served)

    assert run("properties", PROJECT_ID) == 4

    assert caplog.messages == [f"Project {PROJECT_ID} not found or not accessible."]


def test_properties_take_none_from_the_project_where_a_404_on_their_route_is_not_the_server_s(
    api_server, capsys, caplog
):
    # A 404 without the server's JSON, as a proxy answers, says nothing of whether the server has the route.
    proxied = httpx.Response(404, text="<html>Not Found</html>", headers={"content-type": "text/html"})
    api_server(project(), snapshot("idle", index=4, properties=[stated("proved")]), DONE, proxied)

    assert run("properties", PROJECT_ID, "--json") == 4

    assert capsys.readouterr().out == ""
    assert caplog.messages[-1].startswith("Error: request refused (404 Not Found)")


class DeprecatedProperties(Conversation):
    """A conversation as the models read it once they are generated from an API document that marks a project's
    properties deprecated."""

    properties: Annotated[list[ProjectDatedProperty] | None, Field(deprecated=True)] = None


@pytest.mark.parametrize(
    "route", [property_page(stated("proved")), NOT_OFFERED], ids=["paged", "a server without the route"]
)
def test_the_sdk_reads_no_deprecated_attribute_of_a_conversation_s_properties(api_server, route):
    sent = snapshot("idle", index=4, properties=[stated("proved")])
    api_server(sent, sent, route)

    async def read() -> tuple[DeprecatedProperties, list[ProjectDatedProperty]]:
        conversation = await DeprecatedProperties.from_id(PROJECT_ID)
        await conversation.refresh()
        return conversation, await conversation.get_properties()

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        conversation, properties = asyncio.run(read())

    assert [listed.property_id for listed in properties] == ["p-proved"]
    # A caller that reads the field itself is still told.
    with pytest.deprecated_call():
        assert conversation.properties is not None


def test_ci_setup_from_a_conversation_writes_a_lean_property_for_the_lines_of_its_public_specification(
    api_server, tmp_path: Path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    statements = {
        "Spec/Property.lean": "module\n\npublic import Spec.Setup\n\n/-- The queue keeps its order. -/\n"
        "@[expose] public def fifo_order : Prop :=\n  KeepsOrder\n",
        "Spec/Setup.lean": "module\n\n@[expose] public def KeepsOrder : Prop := True\n",
    }
    # A whole theorem at the same lines as the statement's.
    disproof = (
        "module\n\nimport Spec.Property\n\n/-- It can reorder. -/\ntheorem reorders : ¬ KeepsOrder := by\n  sorry\n"
    )
    published = statements | {"Proofs/Disproof.lean": disproof}
    spec = {"kind": "spec", "file": {"path": "Spec/Property.lean"}, "anchor": None}
    lines = {"line_range": {"start_line": 5, "end_line": 7}}
    first = {"kind": "disproof", "file": {"path": "Proofs/Disproof.lean"}, "anchor": None} | lines
    properties = [
        stated("proved", name="queue.fifo") | {"files": [spec | lines]},
        # The lines are its specification's, not those of a file of another kind listed before it, even with lines.
        stated("refuted") | {"files": [first, spec | lines]},
        # From a server that doesn't say which lines state it, it stays in plain language.
        stated("unresolved") | {"files": [spec]},
    ]

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/file/download"):
            if (text := published.get(request.url.params["file_path"])) is None:
                return httpx.Response(404, json={"detail": "Not Found"})
            return httpx.Response(200, content=text.encode(), headers={"content-type": "application/octet-stream"})
        if request.url.path.endswith(f"/project/{PROJECT_ID}"):
            return project(has_files=True)
        if request.url.path.endswith("/events"):
            return DONE
        if request.url.path.endswith("/properties"):
            return property_page(*properties)
        return snapshot("idle", index=4, has_files=True)

    requests = api_server(*[serve] * 20)

    assert run("ci", "setup", "--from", PROJECT_ID) == 0

    written = manifest.load(tmp_path / "aristotle.toml").properties
    assert [(p.id, p.kind, p.statement, p.file) for p in written] == [
        # Under its label, where it has one.
        ("queue_fifo", manifest.Kind.LEAN, "fifo_order", "Spec/Property.lean"),
        ("p-refuted", manifest.Kind.NATURAL_LANGUAGE, "The queue is refuted", None),
        ("p-unresolved", manifest.Kind.NATURAL_LANGUAGE, "The queue is unresolved", None),
    ]
    downloads = [request.url.params["file_path"] for request in requests if request.url.path.endswith("/download")]
    assert downloads == ["Spec/Property.lean", "Spec/Setup.lean"]
    for path, text in statements.items():
        assert (tmp_path / path).read_text(encoding="utf-8") == text
    assert not (tmp_path / "Proofs").exists()


def test_continue_sends_the_prompt_as_a_message(api_server, caplog):
    requests = api_server(project(), SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Now prove it is bounded") == 0

    assert paths(requests)[1] == f"POST /projects/{PROJECT_ID}/messages"
    sent = json.loads(requests[1].content)
    assert (sent["text"], sent["upload_id"]) == ("Now prove it is bounded", None)
    assert requests[1].extensions["timeout"]["read"] == api_request.DEFAULT_TIMEOUT_SECONDS
    assert caplog.messages == [
        f"Prompt submitted to project {PROJECT_ID}, task {PROJECT_ID}",
        f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}",
    ]


def test_continue_names_the_download_of_files_a_run_published_after_a_failed_refresh(api_server, caplog):
    stopped = [events(status_event(5, "idle")), snapshot("idle", index=5, has_files=True), DONE]
    api_server(project(), SENT, snapshot(index=4), PROMPTED, *stopped, *FAILED_REFRESH, property_page())

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--wait") == 0

    assert f"Get the project's files with:\n  aristotle download {PROJECT_ID}" in caplog.messages


@pytest.mark.parametrize("cut", ["refresh", "properties"])
@pytest.mark.parametrize("has_files", [True, False], ids=["files", "no-files"])
def test_an_interrupt_after_continue_waits_still_names_any_download(api_server, caplog, has_files, cut):
    stopped = [events(status_event(5, "idle")), snapshot("idle", index=5, has_files=has_files), DONE]
    # Cut short in the refresh of the project, or in the read of the properties for the counts after it.
    refreshed = [] if cut == "refresh" else [project(has_files=has_files)]
    api_server(project(), SENT, snapshot(index=4), PROMPTED, *stopped, *refreshed, ctrl_c_before_answering)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--wait") == 130

    hint = f"Get the project's files with:\n  aristotle download {PROJECT_ID}"
    assert (caplog.messages[-1] == hint) is has_files
    assert (hint in caplog.messages) is has_files


def test_continue_says_that_a_conversation_keeps_the_questions_setting_it_was_created_with(api_server, caplog):
    api_server(project(), SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--no-questions") == 0

    assert caplog.messages == [
        "WARNING: --no-questions applies only when a project is created, as in `aristotle submit --no-questions`; "
        f"project {PROJECT_ID} keeps the setting it was created with.",
        f"Prompt submitted to project {PROJECT_ID}, task {PROJECT_ID}",
        f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}",
    ]


@pytest.mark.usefixtures("status_read")
@pytest.mark.parametrize("flags", [["--files", "queue.c"], ["--send-folder"]], ids=["files", "folder"])
def test_continue_sends_files_with_the_message(api_server, tmp_path, monkeypatch, flags):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "notes.txt").write_text("notes\n")
    # Aristotle works on it, and a conversation takes files then too, where a project with tasks refuses them.
    requests = api_server(project(), snapshot(), UPLOAD, httpx.Response(200), SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), *flags) == 0

    put, sent = requests[3:5]
    with tarfile.open(fileobj=io.BytesIO(put.content)) as tar:
        names = sorted(Path(name).name for name in tar.getnames())
        assert (
            tar.extractfile(next(member for member in tar if member.name.endswith("queue.c"))).read().startswith(b"int")
        )
    assert names == (["queue.c"] if "--files" in flags else ["notes.txt", "queue.c"])
    assert json.loads(sent.content)["upload_id"] == UPLOAD_ID


def with_tasks(**fields) -> httpx.Response:
    """An idle project with tasks whose latest task completed, as the account's projects were before its new ones were
    conversations."""
    return project(**{MARK: False, "latest_run_status": "COMPLETE", **fields})


def task(status: str) -> httpx.Response:
    """The task a prompt to a project with tasks starts or steers."""
    body = {
        "project_id": PROJECT_ID,
        "agent_task_id": TASK_ID,
        "status": status,
        "created_at": CREATED_AT,
        "last_updated_at": CREATED_AT,
        "file_name": None,
        "description": "Now prove it is bounded",
        "output_summary": None,
    }
    return httpx.Response(200, json=body)


MOVES = (
    f"This prompt makes project {PROJECT_ID} a conversation project for good, as a follow-up in the web app does. "
    "Aristotle copies its files first, which can take minutes for a large project. From then on, the CLI shows its "
    "work as one task, whose id is the project's: `aristotle tasks` no longer lists the earlier ones, which the web app "
    f"still shows, and `aristotle show {PROJECT_ID} --task <task-id>` still shows one."
)


@pytest.mark.parametrize("latest", [None, *sorted(status.value for status in TERMINAL_STATUSES)])
def test_continue_makes_an_idle_project_with_tasks_a_conversation_where_the_account_s_new_projects_are(
    latest, api_server, capsys, caplog
):
    # As a follow-up in the web app does, once each task has ended: the message moves the project, which reads as a
    # conversation from then on.
    requests = api_server(
        with_tasks(latest_run_status=latest), ENABLED, SENT, snapshot(index=4), PROMPTED, project(), property_page()
    )

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 0

    assert paths(requests) == [
        f"GET /project/{PROJECT_ID}",
        "POST /projects",
        f"POST /projects/{PROJECT_ID}/messages",
        f"GET /projects/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/events",
        # Its record again, for the result: read before the prompt, it no longer stands.
        f"GET /project/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/properties",
    ]
    sent = json.loads(requests[2].content)
    assert (sent["text"], sent["upload_id"]) == ("Now prove it is bounded", None)
    # Aristotle answers once it has copied the project's files, which a retry would copy again.
    assert requests[2].extensions["timeout"]["read"] == api_request.UPLOAD_READ_TIMEOUT_MAX_SECONDS
    result = json.loads(capsys.readouterr().out)
    assert (result["task"]["agent_task_id"], result["task"]["status"]) == (PROJECT_ID, "IN_PROGRESS")
    assert caplog.messages == [
        MOVES,
        f"Prompt submitted to project {PROJECT_ID}, task {PROJECT_ID}",
        f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}",
    ]


def test_continue_wait_follows_the_project_it_made_a_conversation_until_aristotle_stops(api_server, capsys):
    history = [
        message(1, "user", "Now prove it is bounded"),
        status_event(2, "running"),
        message(4, "agent", "The queue is bounded."),
        status_event(5, "idle"),
    ]
    requests = api_server(
        with_tasks(),
        ENABLED,
        SENT,
        snapshot(index=3),
        events(*history[:2]),
        events(*history[2:]),
        snapshot("idle", index=5),
        events(*history),
        # The project read again once the wait ends, a conversation now.
        project(),
        property_page(stated("proved")),
    )

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--wait", "--json") == 0

    assert paths(requests)[5] == f"GET /projects/{PROJECT_ID}/events"
    assert requests[5].url.params["after"] == "3"
    result = json.loads(capsys.readouterr().out)
    assert (result["task"]["agent_task_id"], result["task"]["status"]) == (PROJECT_ID, "COMPLETE")
    assert result["task"]["output_summary"] == "The queue is bounded."
    assert result["property_counts"]["proved"] == 1
    assert len(requests) == 10


@pytest.mark.parametrize("flags", [["--files", "queue.c"], ["--send-folder"]], ids=["files", "folder"])
def test_continue_sends_files_with_the_message_that_makes_a_project_with_tasks_a_conversation(
    api_server, tmp_path, monkeypatch, flags
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "notes.txt").write_text("notes\n")
    requests = api_server(with_tasks(), ENABLED, UPLOAD, httpx.Response(200), SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), *flags) == 0

    put, sent = requests[3:5]
    with tarfile.open(fileobj=io.BytesIO(put.content)) as tar:
        names = sorted(Path(name).name for name in tar.getnames())
    assert names == (["queue.c"] if "--files" in flags else ["notes.txt", "queue.c"])
    assert paths([sent]) == [f"POST /projects/{PROJECT_ID}/messages"]
    assert json.loads(sent.content)["upload_id"] == UPLOAD_ID


@pytest.mark.parametrize("refusal", [NOT_OFFERED, NOT_ENABLED], ids=["not offered", "not enabled"])
def test_continue_starts_a_task_on_a_project_with_tasks_where_the_account_has_no_conversations(api_server, refusal):
    requests = api_server(with_tasks(), refusal, task("QUEUED"))

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--no-questions") == 0

    assert paths(requests) == [f"GET /project/{PROJECT_ID}", "POST /projects", f"POST /project/{PROJECT_ID}/ask"]
    assert b'name="agent_questions_setting"\r\n\r\n1' in requests[2].content


def test_continue_starts_a_task_on_an_idle_project_whose_latest_task_has_not_ended(api_server):
    # As in the web app, which moves a project only once each of its tasks has ended, here one whose upload never did.
    requests = api_server(with_tasks(latest_run_status="NOT_STARTED"), task("QUEUED"))

    assert run("continue", PROJECT_ID, "Now prove it is bounded") == 0

    assert paths(requests) == [f"GET /project/{PROJECT_ID}", f"POST /project/{PROJECT_ID}/ask"]


def test_continue_steers_the_running_task_of_a_project_with_tasks_without_asking_about_conversations(
    api_server, caplog
):
    # As in the web app, where a message to a running run steers it, and one after it finishes moves the project.
    requests = api_server(with_tasks(status=1), task("IN_PROGRESS"), httpx.Response(200, json=[]))

    assert run("continue", PROJECT_ID, "Now prove it is bounded") == 0

    assert paths(requests) == [
        f"GET /project/{PROJECT_ID}",
        f"POST /project/{PROJECT_ID}/ask",
        f"GET /task/{TASK_ID}/questions",
    ]
    assert MOVES not in caplog.messages


def test_no_questions_does_not_carry_over_to_the_conversation_a_prompt_makes_of_a_project_with_tasks(
    api_server, caplog
):
    requests = api_server(with_tasks(), ENABLED, SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--no-questions") == 0

    # A message has no questions setting: the conversation lets Aristotle ask, as one created without --no-questions.
    assert sorted(json.loads(requests[2].content)) == ["operation_id", "text", "upload_id"]
    assert caplog.messages[:2] == [
        f"WARNING: --no-questions doesn't carry over to the conversation project this prompt makes of project "
        f"{PROJECT_ID}: Aristotle can ask in it.",
        MOVES,
    ]
    assert f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}" in caplog.messages


DISK = (
    "12,345 of the project's files and folders need 9.6 GiB of disk space, more than the 8.0 GiB that their sandbox "
    "can hold."
)
"""The detail of Aristotle's 413 for a project with tasks whose files a conversation's sandbox can't hold."""
RUNNING = "Wait for the project's run to finish, or stop it, then send the message again."
"""The detail of Aristotle's 409 for a project with tasks that runs a task by the time a message would move it."""
TOO_LONG = [{"loc": ["body", "text"], "msg": "String should have at most 100000 characters"}]
"""The detail of Aristotle's 422 for a message it can't take."""
CHECK = (
    f"Check `aristotle tasks {PROJECT_ID}`, which lists the prompt once Aristotle has taken it. Until then, whether "
    "it lists only the earlier tasks, as while Aristotle copies the files, or says the project isn't found, as while "
    "Aristotle moves the project and records the prompt, the prompt may still go in, and sending it again could send "
    "it twice: if it still doesn't show after a few minutes, look at the project in the web app."
)
"""How a move whose answer never came says to tell whether it took the prompt."""


@pytest.mark.parametrize(
    ("status", "detail", "reason", "code"),
    [
        (402, OUT_OF_CREDITS, f"{OUT_OF_CREDITS['message']} {BUY_CREDITS}", 6),
        (402, MEMBER_BUDGET, f"{MEMBER_BUDGET['message']} {RAISE_BUDGET}", 6),
        (409, SIGNUP_GRANT_PENDING, SIGNUP_GRANT_PENDING["message"], 3),
        (413, DISK, f"API request failed with status 413: {DISK}", 3),
        (409, RUNNING, f"API request failed with status 409: {RUNNING}", 3),
        # A reason that doesn't end a sentence gets the stop.
        (422, TOO_LONG, f"API request failed with status 422: {TOO_LONG}.", 2),
        # Someone else's project, where its read didn't say so, refused as the route of projects with tasks refuses it.
        (
            404,
            "Project not found",
            "Error: this account can't send this project a prompt (404)\n\nHint: check its id. Only the project's owner "
            "can send it a prompt, with a key from the project's organization.",
            4,
        ),
    ],
    ids=[
        "out of credits",
        "a member's monthly budget",
        "still setting up",
        "too large for the sandbox",
        "a task started since",
        "invalid",
        "not owned",
    ],
)
@pytest.mark.parametrize("flags", [["--json"], []], ids=["--json", "text"])
def test_a_project_with_tasks_the_server_refuses_to_make_a_conversation_gets_no_prompt(
    status, detail, reason, code, flags, api_server, caplog, capsys
):
    requests = api_server(with_tasks(), ENABLED, httpx.Response(status, json={"detail": detail}))

    assert run("continue", PROJECT_ID, "Now prove it is bounded", *flags) == code

    assert len(requests) == 3
    # Some of these no retry gets past, so nothing says to send it again.
    error = f"{reason} The prompt was not sent."
    assert caplog.messages == [MOVES, error]
    out = capsys.readouterr().out
    assert (json.loads(out) if flags else out) == ({"outcome": "not_processed", "error": error} if flags else "")


@pytest.mark.parametrize("flags", [[], ["--no-questions"]], ids=["plain", "--no-questions"])
def test_someone_else_s_project_with_tasks_is_refused_before_continue_asks_whether_it_would_move(
    flags, api_server, caplog, capsys
):
    requests = api_server(with_tasks(read_only=True, owner_initials="AL"), ENABLED)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json", *flags) == 4

    # Nothing is sent, not even the question whether the account's new projects are conversations, and nothing is said
    # of a move.
    assert paths(requests) == [f"GET /project/{PROJECT_ID}"]
    assert caplog.messages[-1] == (
        f"You can read project {PROJECT_ID} (AL's), but only its owner can send it a prompt, with a key from its "
        "organization."
    )
    assert not any("conversation" in message for message in caplog.messages)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("flags", [["--files", "trace.vcd"], ["--send-folder"]], ids=["files", "folder"])
def test_files_over_the_upload_limit_stop_a_prompt_that_would_make_a_project_with_tasks_a_conversation(
    api_server, tmp_path, monkeypatch, caplog, flags
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(local_file_utils, "MAX_FILE_SIZE_BYTES", 1024)
    (tmp_path / "trace.vcd").write_bytes(os.urandom(4096))
    requests = api_server(with_tasks(), ENABLED)

    assert run("continue", PROJECT_ID, "Use the trace", "--project-dir", str(tmp_path), *flags) == 2

    assert paths(requests) == [f"GET /project/{PROJECT_ID}", "POST /projects"]
    # After the notice of a move that didn't happen.
    assert caplog.messages[-2] == MOVES
    assert caplog.messages[-1].startswith("The upload is 0.0 MB compressed, over the 0 MB limit.")
    assert caplog.messages[-1].endswith(" The prompt was not sent.")


@pytest.mark.parametrize(
    ("lost", "error"),
    [
        (httpx.Response(502, text="Bad Gateway"), "API request failed with status 502: Bad Gateway."),
        (httpx.ReadTimeout("timed out"), "ReadTimeout on POST /projects/{project}/messages: timed out."),
    ],
    ids=["server error", "timeout"],
)
@pytest.mark.parametrize("flags", [["--json"], []], ids=["--json", "text"])
def test_a_move_whose_reply_is_lost_is_not_sent_again_and_exits_7(lost, error, flags, api_server, caplog, capsys):
    # Sent again while Aristotle still copies the project's files, it would copy them again, and lose the move to the
    # first copy with a refusal, which reads as if the prompt was not sent.
    requests = api_server(with_tasks(), ENABLED, lost)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", *flags) == 7

    assert paths(requests).count(f"POST /projects/{PROJECT_ID}/messages") == 1
    said = caplog.messages[-1]
    assert error.format(project=PROJECT_ID) in said
    assert said.endswith(
        "Aristotle may have acted on it, so it was not sent again. If it did, the prompt was sent, and the project "
        f"becomes a conversation project once Aristotle has copied its files. {CHECK}"
    )
    out = capsys.readouterr().out
    assert (json.loads(out) if flags else out) == ({"outcome": "unknown", "error": said} if flags else "")


@pytest.mark.parametrize(
    "failures",
    [[httpx.Response(503, text="Unavailable")] * api_request.RETRY_ATTEMPTS, [UPLOAD, httpx.Response(403)]],
    ids=["upload refused", "storage refused"],
)
@pytest.mark.parametrize("flags", [["--json"], []], ids=["--json", "text"])
def test_files_that_cannot_go_up_leave_a_move_unsent(
    failures, flags, api_server, tmp_path, monkeypatch, caplog, capsys
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    requests = api_server(with_tasks(), ENABLED, *failures)

    assert run("continue", PROJECT_ID, "Use these", "--files", "queue.c", *flags) == 3

    assert f"POST /projects/{PROJECT_ID}/messages" not in paths(requests)
    said = caplog.messages[-1]
    assert said.endswith(" The prompt was not sent.")
    out = capsys.readouterr().out
    assert (json.loads(out) if flags else out) == ({"outcome": "not_processed", "error": said} if flags else "")


def test_a_local_error_after_the_notice_of_a_move_says_on_its_line_that_the_prompt_was_not_sent(
    api_server, tmp_path, caplog
):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "lake-manifest.json").write_text(json.dumps({"packages": [{"type": "path", "name": "mylib"}]}))
    requests = api_server(with_tasks(), ENABLED)

    assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 2

    assert len(requests) == 2
    assert caplog.messages[-2:] == [
        MOVES,
        "Aristotle does not support projects with local dependencies. This project contains the local package mylib. "
        "The prompt was not sent.",
    ]


@pytest.mark.parametrize(
    "packages",
    [[{"type": "path", "name": "mylib"}, None], [None, {"type": "path", "name": "mylib"}]],
    ids=["before an entry of another kind", "after one"],
)
def test_a_local_package_beside_a_manifest_entry_of_another_kind_stops_the_move(packages, api_server, tmp_path, caplog):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    (tmp_path / "lake-manifest.json").write_text(json.dumps({"packages": packages}))
    requests = api_server(with_tasks(), ENABLED)

    assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 2

    # No message goes, and the entry of another kind doesn't pass for a manifest that can't be read.
    assert len(requests) == 2
    assert caplog.messages[-2:] == [
        MOVES,
        "Aristotle does not support projects with local dependencies. This project contains the local package mylib. "
        "The prompt was not sent.",
    ]
    assert not any(message.startswith("Failed to read lake-manifest.json") for message in caplog.messages)


def test_an_interrupt_during_the_move_says_how_to_check_whether_the_prompt_went_in(api_server, caplog):
    # The copy goes on without the CLI, and may take the prompt.
    requests = api_server(with_tasks(), ENABLED, ctrl_c_before_answering)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 130

    assert paths(requests)[-1] == f"POST /projects/{PROJECT_ID}/messages"
    assert caplog.messages[-1] == (
        "Interrupted during the move: if the prompt went out, Aristotle may still take it, and make project "
        f"{PROJECT_ID} a conversation project once it has copied its files. {CHECK}"
    )


def test_an_interrupt_before_the_moving_message_goes_says_the_prompt_was_not_sent(api_server, tmp_path, caplog):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    requests = api_server(with_tasks(), ENABLED, ctrl_c_before_answering)

    assert (
        run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--files", str(tmp_path / "queue.c"))
        == 130
    )

    assert paths(requests) == [f"GET /project/{PROJECT_ID}", "POST /projects", "POST /uploads"]
    assert caplog.messages[-1] == f"Interrupted before the prompt was sent: project {PROJECT_ID} is as it was."


@pytest.mark.parametrize(
    ("refused", "said", "code"),
    [
        (httpx.Response(402, json={"detail": OUT_OF_CREDITS}), f"{OUT_OF_CREDITS['message']} {BUY_CREDITS}", 6),
        (
            httpx.Response(404, json={"detail": "Project not found"}),
            f"Project {PROJECT_ID} not found or not accessible.",
            4,
        ),
    ],
    ids=["out of credits", "not owned"],
)
def test_a_refused_message_to_a_conversation_project_reads_as_it_did(refused, said, code, api_server, caplog, capsys):
    # Only a move of a project with tasks says that the prompt was not sent.
    api_server(project(), refused)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == code

    assert caplog.messages == [said]
    assert capsys.readouterr().out == ""


def test_an_interrupt_during_a_conversation_project_s_message_says_nothing_of_a_move(api_server, caplog):
    requests = api_server(project(), ctrl_c_before_answering)

    assert run("continue", PROJECT_ID, "Now prove it is bounded") == 130

    assert paths(requests)[-1] == f"POST /projects/{PROJECT_ID}/messages"
    assert caplog.messages == []


def test_a_folder_file_that_cant_be_read_stops_a_move_and_says_the_prompt_was_not_sent(api_server, tmp_path, caplog):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    gone = FileNotFoundError(2, "No such file or directory", str(tmp_path / "queue.c"))
    requests = api_server(with_tasks(), ENABLED)

    with patch("aristotlelib.project._build_archive", side_effect=gone):
        assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 3

    assert len(requests) == 2
    assert caplog.messages[-2:] == [
        MOVES,
        f"Could not archive {tmp_path / 'queue.c'}: No such file or directory. Try again. The prompt was not sent.",
    ]


@pytest.mark.parametrize(
    ("read", "asked", "note"),
    [(with_tasks, [ENABLED], " The prompt was not sent."), (project, [], "")],
    ids=["move", "conversation"],
)
def test_a_folder_file_that_changes_while_it_is_archived_keeps_its_advice(
    read, asked, note, api_server, tmp_path, caplog
):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    changed = local_file_utils.FileChangedError.at(tmp_path / "queue.c")
    requests = api_server(read(), *asked)

    with patch("aristotlelib.project._build_archive", side_effect=changed):
        assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 3

    assert len(requests) == 1 + len(asked)
    # build_archive's own words, which aren't worded again.
    assert caplog.messages[-1] == (
        f"Could not archive {tmp_path / 'queue.c'}: it changed while it was being uploaded. Try again.{note}"
    )


@pytest.mark.parametrize(
    ("read", "asked", "note"),
    [(with_tasks, [ENABLED], " The prompt was not sent."), (project, [], "")],
    ids=["move", "conversation"],
)
def test_a_folder_s_archive_that_cannot_be_written_is_named_as_the_upload(
    read, asked, note, api_server, tmp_path, caplog
):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    requests = api_server(read(), *asked)

    # The archive is the CLI's own: build_archive's error names it, and the CLI names the upload instead.
    with patch("aristotlelib.project._build_archive", side_effect=lambda folder, archive, *args: full_disk(archive)):
        assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 3

    assert len(requests) == 1 + len(asked)
    assert caplog.messages[-1] == f"Could not archive the upload: No space left on device.{note}"


def full_disk(path: object, *args: object, **kwargs: object) -> NoReturn:
    """Raise a full disk's error on ``path``, which it names as the system does."""
    raise OSError(errno.ENOSPC, "No space left on device", str(path))


@pytest.mark.parametrize(
    ("owner", "step", "effect", "shown"),
    [
        (
            tempfile,
            "TemporaryDirectory",
            OSError(errno.ENOSPC, "No space left on device", "/tmp/tmpk3j2"),
            "the upload",
        ),
        (tarfile, "open", full_disk, "the upload"),
        (local_file_utils, "_file_member", full_disk, "queue.c"),
        (Path, "read_bytes", full_disk, "the upload"),
    ],
    ids=["folder made", "archive written", "file archived", "archive read"],
)
@pytest.mark.parametrize(
    ("read", "asked", "note"),
    [(with_tasks, [ENABLED], " The prompt was not sent."), (project, [], "")],
    ids=["move", "conversation"],
)
def test_files_that_cannot_be_archived_stop_the_prompt_with_an_error(
    owner, step, effect, shown, read, asked, note, api_server, tmp_path, monkeypatch, caplog
):
    # Each step before the upload: the temporary folder, the archive written in it with the user's file, and the
    # archive read to go up. The folder and the archive are the CLI's own, so the error names the upload instead.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    requests = api_server(read(), *asked)

    with patch.object(owner, step, side_effect=effect, autospec=owner is Path):
        assert run("continue", PROJECT_ID, "Use these", "--files", "queue.c") == 3

    assert len(requests) == 1 + len(asked)
    assert caplog.messages[-1] == f"Could not archive {shown}: No space left on device.{note}"
    assert (MOVES in caplog.messages) == (read is with_tasks)


@pytest.mark.parametrize(("read", "asked"), [(with_tasks, [ENABLED]), (project, [])], ids=["move", "conversation"])
def test_a_prompt_without_files_makes_no_temporary_folder(read, asked, api_server):
    api_server(read(), *asked, SENT, snapshot(index=4), PROMPTED)

    with patch.object(tempfile, "TemporaryDirectory", side_effect=AssertionError("a temporary folder")):
        assert run("continue", PROJECT_ID, "Now prove it is bounded") == 0


@pytest.mark.parametrize(
    ("read", "asked", "note"),
    [(with_tasks, [ENABLED], " The prompt was not sent."), (project, [], "")],
    ids=["move", "conversation"],
)
def test_a_folder_continue_cannot_read_stops_the_prompt_with_an_error(read, asked, note, api_server, tmp_path, caplog):
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")
    unreadable = local_file_utils.LeanProjectError(f"{tmp_path} can't be read.")
    requests = api_server(read(), *asked)

    with patch("aristotlelib.cli.command.continue_.check_readable", side_effect=unreadable):
        assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 2

    assert len(requests) == 1 + len(asked)
    assert caplog.messages[-1] == f"{tmp_path} can't be read.{note}"


@pytest.mark.parametrize(
    ("read", "asked", "note"),
    [(with_tasks, [ENABLED], " The prompt was not sent."), (project, [], "")],
    ids=["move", "conversation"],
)
def test_a_file_gone_once_continue_has_checked_it_stops_the_prompt_with_an_error(
    read, asked, note, api_server, tmp_path, monkeypatch, caplog
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "queue.c").write_text("int main(void) { return 0; }\n")

    def removed(request: httpx.Request) -> httpx.Response:
        # Gone while the project is read, after the checks of the arguments.
        (tmp_path / "queue.c").unlink()
        return read()

    requests = api_server(removed, *asked)

    assert run("continue", PROJECT_ID, "Use these", "--files", "queue.c") == 3

    assert len(requests) == 1 + len(asked)
    # The system's own words for a missing file, which Windows words its own way.
    with pytest.raises(FileNotFoundError) as gone:
        os.path.getsize("queue.c")
    # Before any notice of a move, under the name it was given; a move says so of its prompt all the same.
    assert caplog.messages[-1] == f"Could not archive queue.c: {gone.value.strerror}. Try again.{note}"
    assert MOVES not in caplog.messages


@pytest.mark.parametrize(
    "record", [project(), httpx.Response(404, json={"detail": "Project not found"})], ids=["read again", "unreadable"]
)
@pytest.mark.parametrize(("read", "asked"), [(with_tasks, [ENABLED]), (project, [])], ids=["moved", "conversation"])
def test_continue_json_shows_the_project_as_the_prompt_left_it_out_of_the_archive(
    read, asked, record, api_server, capsys
):
    # Aristotle brings an archived project back before it answers the prompt. A record that can't be read again leaves
    # the conversation's read, also made after the prompt.
    api_server(read(archived_at=CREATED_AT), *asked, SENT, snapshot(index=4), PROMPTED, record, property_page())

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 0

    assert json.loads(capsys.readouterr().out)["project"]["archived_at"] is None


def test_continue_json_shows_the_project_as_its_record_stands_after_the_prompt(api_server, capsys):
    requests = api_server(
        project(), SENT, snapshot(index=4), PROMPTED, project(description="Prove it is bounded"), property_page()
    )

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 0

    assert paths(requests)[-2:] == [f"GET /project/{PROJECT_ID}", f"GET /projects/{PROJECT_ID}/properties"]
    shown = json.loads(capsys.readouterr().out)["project"]
    assert shown["name"] == "Prove it is bounded"
    # Its work as the conversation says, which its own record doesn't.
    assert shown["latest_run_status"] == "IN_PROGRESS"


def test_continue_json_reads_the_record_again_without_the_conversation(api_server, status_read):
    # The conversation's own read, just made, says how its work stands; Project.refresh() would read it once more.
    requests = api_server(project(), snapshot(index=3), SENT, snapshot(index=4), PROMPTED, project(), property_page())

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 0

    assert paths(requests) == [
        f"GET /project/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}",
        f"POST /projects/{PROJECT_ID}/messages",
        f"GET /projects/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/events",
        f"GET /project/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/properties",
    ]


def test_an_interrupt_while_continue_json_reads_the_record_again_names_no_files(api_server, caplog, capsys):
    # Without a wait, as for a task: no result, and no download, though the work has ended with files.
    requests = api_server(project(), SENT, snapshot("idle", index=4, has_files=True), DONE, ctrl_c_before_answering)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 130

    assert paths(requests)[-1] == f"GET /project/{PROJECT_ID}"
    assert not any("aristotle download" in said for said in caplog.messages)
    assert capsys.readouterr().out == ""


def test_a_wait_whose_record_cant_be_read_after_it_keeps_the_conversation_s_latest_read(api_server, capsys):
    # Archived during the wait, as the conversation's read then says: the first read, made before, doesn't.
    history = [
        message(1, "user", "Now prove it is bounded"),
        status_event(2, "running"),
        message(4, "agent", "The queue is bounded."),
        status_event(5, "idle"),
    ]
    api_server(
        project(),
        SENT,
        snapshot(index=3),
        events(*history[:2]),
        events(*history[2:]),
        snapshot("idle", index=5, archived_at=CREATED_AT),
        events(*history),
        httpx.Response(404, json={"detail": "Project not found"}),
        property_page(),
    )

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--wait", "--json") == 0

    shown = json.loads(capsys.readouterr().out)["project"]
    assert shown["archived_at"] is not None
    assert shown["latest_run_status"] == "COMPLETE"


def test_a_move_whose_lake_manifest_holds_no_list_of_packages_goes_on_with_a_warning(api_server, tmp_path, caplog):
    # As for one that can't be read, after the notice of the move.
    (tmp_path / "Main.lean").write_text("theorem t : True := trivial\n")
    (tmp_path / "lake-manifest.json").write_text("[]")
    requests = api_server(with_tasks(), ENABLED, UPLOAD, httpx.Response(200), SENT, snapshot(index=4), PROMPTED)

    assert run("continue", PROJECT_ID, "Use these", "--project-dir", str(tmp_path), "--send-folder") == 0

    assert paths(requests)[4] == f"POST /projects/{PROJECT_ID}/messages"
    assert "Failed to read lake-manifest.json: it holds no list of packages." in caplog.messages
    assert caplog.messages.index(MOVES) < caplog.messages.index(
        "Failed to read lake-manifest.json: it holds no list of packages."
    )


def test_continue_wait_json_shows_the_project_as_its_record_last_read_has_it(api_server, capsys):
    # Archived from the web app while the wait went on: the record, read once the wait ends, says so, where the
    # conversation's last read, made before, doesn't.
    history = [
        message(1, "user", "Now prove it is bounded"),
        status_event(2, "running"),
        message(4, "agent", "The queue is bounded."),
        status_event(5, "idle"),
    ]
    api_server(
        project(),
        SENT,
        snapshot(index=3),
        events(*history[:2]),
        events(*history[2:]),
        snapshot("idle", index=5),
        events(*history),
        project(archived_at=CREATED_AT),
        property_page(),
    )

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--wait", "--json") == 0

    shown = json.loads(capsys.readouterr().out)["project"]
    assert shown["archived_at"] is not None
    assert shown["latest_run_status"] == "COMPLETE"


def test_a_continue_that_cannot_ask_whether_the_account_has_conversations_sends_nothing(api_server, caplog, capsys):
    requests = api_server(with_tasks(), *[httpx.Response(503, text="Unavailable")] * api_request.RETRY_ATTEMPTS)

    assert run("continue", PROJECT_ID, "Now prove it is bounded", "--json") == 3

    assert paths(requests) == [f"GET /project/{PROJECT_ID}"] + ["POST /projects"] * api_request.RETRY_ATTEMPTS
    assert caplog.messages[-1].endswith("The prompt was not sent, so it is safe to send it again.")
    assert json.loads(capsys.readouterr().out)["outcome"] == "not_processed"


def test_questions_answers_through_the_project(api_server, caplog, capsys):
    asked = [question()]
    requests = api_server(project(), snapshot(questions=asked), PROMPTED, SENT)

    assert run("questions", PROJECT_ID, "--answer", f"{QUESTION_ID}=Yes", "--json") == 0

    assert paths(requests)[3] == f"POST /projects/{PROJECT_ID}/questions/{QUESTION_ID}/answer"
    body = json.loads(requests[3].content)
    # The same answer again is the same operation, so a retry gives no second answer.
    assert body == {"operation_id": str(uuid.uuid5(uuid.UUID(QUESTION_ID), "Yes")), "answer": "Yes"}
    assert f"Answered question {QUESTION_ID}: Yes" in caplog.messages
    answered = json.loads(capsys.readouterr().out)["questions"]
    assert [(answer["response"], answer["state"]) for answer in answered] == [("Yes", "ANSWERED")]


def test_an_answer_refused_at_a_members_monthly_budget_says_an_admin_can_raise_it(api_server, caplog):
    refused = httpx.Response(402, json={"detail": MEMBER_BUDGET})
    api_server(project(), snapshot(questions=[question()]), PROMPTED, refused)

    assert run("questions", PROJECT_ID, "--answer", f"{QUESTION_ID}=Yes") == 6

    assert caplog.messages[-1] == (
        f"Question {QUESTION_ID} could not be answered: {MEMBER_BUDGET['message']} {RAISE_BUDGET}"
    )


def test_questions_lists_when_each_was_asked_and_answered(api_server, capsys):
    history = events(
        message(1, "user", "Prove it"),
        event(2, "question", question=question()),
        event(3, "question", question=question("Yes")) | {"created_at": "2026-11-01T12:05:00Z"},
    )
    api_server(project(), snapshot(questions=[question("Yes")]), history)

    assert run("questions", PROJECT_ID, "--json") == 0

    (listed_question,) = json.loads(capsys.readouterr().out)["questions"]
    assert listed_question["created_at"] == "2026-11-01T12:00:00.123456+00:00"
    assert listed_question["answered_at"] == "2026-11-01T12:05:00+00:00"
    assert listed_question["state"] == "ANSWERED"


@pytest.mark.parametrize(
    "history",
    [DONE, events(message(1, "user", "Prove it"), status_event(2, "running"), status_event(3, "idle"))],
    ids=["finished", "cancelled"],
)
def test_an_answer_goes_to_a_conversation_that_stopped_as_in_the_web_app(api_server, caplog, history):
    # Its question is from no prompt Aristotle still works on, and the answer makes it go on with that prompt.
    requests = api_server(project(), snapshot("idle", index=4, questions=[question()]), history, SENT)

    assert run("questions", PROJECT_ID, "--answer", f"{QUESTION_ID}=Yes") == 0

    assert paths(requests)[3] == f"POST /projects/{PROJECT_ID}/questions/{QUESTION_ID}/answer"
    assert caplog.messages == [f"Answered question {QUESTION_ID}: Yes"]


def test_questions_lists_an_open_question_of_a_stopped_conversation_as_pending(api_server, capsys, caplog):
    api_server(project(), snapshot("idle", index=4, questions=[question()]), DONE)

    assert run("questions", PROJECT_ID) == 0

    assert capsys.readouterr().out.splitlines()[2].split()[0] == "PENDING"
    assert caplog.messages[0].startswith(
        f"1 question pending. Answer at a terminal with: aristotle questions {PROJECT_ID}"
    )


def test_an_answer_the_server_refuses_for_another_is_closed(api_server, caplog):
    conflict = httpx.Response(409, json={"detail": "The question has another answer"})
    api_server(project(), snapshot(questions=[question()]), PROMPTED, conflict)

    assert run("questions", PROJECT_ID, "--answer", f"{QUESTION_ID}=No") == 4

    assert caplog.messages == [f"Question {QUESTION_ID}: This question is already closed"]


def test_cancel_stops_aristotle_s_work(api_server, caplog, capsys):
    stopped = [events(status_event(4, "idle")), snapshot("idle", index=4)]
    requests = api_server(
        project(), snapshot(), PROMPTED, SENT, events(message(4, "agent", "Stopping.")), snapshot(), *stopped
    )

    assert run("cancel", PROJECT_ID, "--json") == 0

    assert paths(requests)[3] == f"POST /projects/{PROJECT_ID}/interrupt"
    # It waits for Aristotle to stop, which a delete right after needs.
    assert [request.url.params["after"] for request in requests[4::2]] == ["3", "4"]
    assert len(requests) == 8
    assert caplog.messages == [f"Task on project {PROJECT_ID} canceled."]
    assert json.loads(capsys.readouterr().out)["status"] == "CANCELED"


def test_a_cancel_of_a_conversation_paused_out_of_credits_leaves_no_scope_on_the_cancelled_task(api_server, capsys):
    paused = snapshot("paused", index=4, pause_reason="out_of_credits", out_of_credits_scope="member")
    stopped = [events(status_event(5, "idle")), snapshot("idle", index=5, unresolved_reason="canceled")]
    api_server(project(), paused, PROMPTED, SENT, *stopped)

    assert run("cancel", PROJECT_ID, "--json") == 0

    cancelled = json.loads(capsys.readouterr().out)
    assert (cancelled["status"], cancelled["out_of_credits_scope"]) == ("CANCELED", None)


def test_cancel_of_a_cancelled_conversation_sends_nothing(api_server, caplog):
    stopped = events(message(1, "user", "Prove it"), status_event(2, "running"), status_event(3, "idle"))
    requests = api_server(project(), snapshot("idle", index=3), stopped)

    assert run("cancel", PROJECT_ID) == 0

    assert caplog.messages == [f"Task on project {PROJECT_ID} canceled."]
    assert len(requests) == 3


def test_cancel_asks_the_server_to_stop_a_conversation_in_a_status_of_a_newer_server(api_server, caplog):
    # It may still be at work, which only the server knows.
    requests = api_server(project(), snapshot("resting"), PROMPTED, SENT)

    assert run("cancel", PROJECT_ID) == 0

    assert paths(requests)[3] == f"POST /projects/{PROJECT_ID}/interrupt"
    assert caplog.messages == [f"Task on project {PROJECT_ID} canceled."]


def test_cancel_refuses_a_project_that_stopped(api_server, caplog):
    requests = api_server(project(), snapshot("idle", index=4), DONE)

    assert run("cancel", PROJECT_ID) == 4

    assert caplog.messages == [f"Task {PROJECT_ID} has already finished (COMPLETE), so it can't be cancelled."]
    assert len(requests) == 3


@pytest.mark.usefixtures("status_read")
async def test_a_conversation_reads_as_its_work_stands_where_its_own_record_says_idle(api_server):
    requests = api_server(project(), snapshot(), project(), snapshot("idle", index=4, unresolved_reason="canceled"))

    read = await Project.from_id(PROJECT_ID)

    assert (read.status, read.latest_run_status) == (ProjectStatus.RUNNING, TaskStatus.IN_PROGRESS)

    await read.refresh()

    assert (read.status, read.latest_run_status) == (ProjectStatus.IDLE, TaskStatus.CANCELED)
    assert paths(requests) == [f"GET /project/{PROJECT_ID}", f"GET /projects/{PROJECT_ID}"] * 2


@pytest.mark.usefixtures("status_read")
def test_rename_prints_a_running_conversation_as_running(api_server, capsys):
    api_server(project(description="fifo"), snapshot())

    assert run("rename", PROJECT_ID, "fifo", "--json") == 0

    renamed = json.loads(capsys.readouterr().out)
    assert (renamed["status_name"], renamed["latest_run_status"]) == ("RUNNING", "IN_PROGRESS")


@pytest.mark.usefixtures("status_read")
def test_share_prints_a_running_conversation_as_running(api_server, capsys):
    requests = api_server(project(sharing_enabled=2), snapshot())

    assert run("share", PROJECT_ID, "--json") == 0

    shared = json.loads(capsys.readouterr().out)
    assert shared["visibility"] == "public"
    assert (shared["status_name"], shared["latest_run_status"]) == ("RUNNING", "IN_PROGRESS")
    assert paths(requests) == [f"POST /project/{PROJECT_ID}/share", f"GET /projects/{PROJECT_ID}"]


@pytest.mark.usefixtures("status_read")
def test_a_rename_that_went_through_does_not_fail_where_the_conversation_cannot_be_read(api_server, caplog):
    unavailable = [httpx.Response(503, text="Unavailable")] * api_request.RETRY_ATTEMPTS
    requests = api_server(project(description="fifo"), *unavailable)

    assert run("rename", PROJECT_ID, "fifo") == 0

    assert f'Project {PROJECT_ID} renamed to "fifo".' in caplog.messages
    assert len(requests) == 1 + api_request.RETRY_ATTEMPTS


def test_tasks_lists_a_conversation_s_work_as_its_one_task(api_server, capsys):
    api_server(project(), snapshot("idle", index=4), DONE)

    assert run("tasks", PROJECT_ID, "--json") == 0

    page = json.loads(capsys.readouterr().out)
    assert [(task["agent_task_id"], task["status"]) for task in page["tasks"]] == [(PROJECT_ID, "COMPLETE")]
    assert page["pagination_key"] is None


def summary(project_id: str, created_at: str, status: str = "idle") -> dict:
    return {
        "project_id": project_id,
        "title": f"Without tasks, {created_at[:10]}",
        "created_at": created_at,
        "archived_at": None,
        "status": status,
        "pause_reason": "credit_check_in" if status == "paused" else None,
        "credit_check_in": None,
        "has_files": False,
        "visibility": "private",
    }


OLD, MID, NEW, NEWEST = (f"{digit * 8}-0b6c-4c1e-9d8e-2a4b5c6d7e8f" for digit in "1234")


def test_list_shows_conversations_among_the_other_projects_by_creation_and_pages_through_both(api_server, capsys):
    with_tasks = [
        listed(MID, "2026-11-03T00:00:00", **{MARK: False}),
        listed(OLD, "2026-11-01T00:00:00", **{MARK: False}),
    ]
    without = [summary(NEWEST, "2026-11-04T00:00:00", "running"), summary(NEW, "2026-11-02T00:00:00")]
    requests = api_server(
        httpx.Response(200, json={"projects": with_tasks, "pagination_key": "key-old"}),
        httpx.Response(200, json={"projects": without, "next_page_token": "token-new"}),
        # Each list is asked again for the key past the one project of its two that the page shows.
        httpx.Response(200, json={"projects": with_tasks[:1], "pagination_key": "key-mid"}),
        httpx.Response(200, json={"projects": without[:1], "next_page_token": "token-newest"}),
        # The next page.
        httpx.Response(200, json={"projects": with_tasks[1:], "pagination_key": None}),
        httpx.Response(200, json={"projects": without[1:], "next_page_token": None}),
    )

    assert run("list", "--limit", "2", "--json") == 0

    out = capsys.readouterr().out
    page = json.loads(out)
    assert [shown["project_id"] for shown in page["projects"]] == [NEWEST, MID]
    assert [(shown["status_name"], shown["latest_run_status"]) for shown in page["projects"]] == [
        ("RUNNING", "IN_PROGRESS"),
        ("IDLE", None),
    ]
    assert json.loads(base64.urlsafe_b64decode(page["pagination_key"])) == ["key-mid", "token-newest"]
    assert [dict(request.url.params) for request in requests[2:]] == [
        {"limit": "1"},
        {"limit": "1", "archived": "false"},
    ]
    assert "conversation" not in out

    assert run("list", "--limit", "2", "--pagination-key", page["pagination_key"], "--json") == 0

    page = json.loads(capsys.readouterr().out)
    assert [shown["project_id"] for shown in page["projects"]] == [NEW, OLD]
    assert page["pagination_key"] is None
    assert requests[-2].url.params["pagination_key"] == "key-mid"
    assert requests[-1].url.params["page_token"] == "token-newest"


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_list_says_which_conversations_are_public_and_where_aristotle_doesnt_say(api_server, capsys, flags):
    # Public, private, a value this version doesn't know, and a server that leaves it out.
    without = [
        summary(NEWEST, "2026-11-04T00:00:00") | {"visibility": "public"},
        summary(NEW, "2026-11-03T00:00:00"),
        summary(MID, "2026-11-02T00:00:00") | {"visibility": "unlisted"},
        {key: value for key, value in summary(OLD, "2026-11-01T00:00:00").items() if key != "visibility"},
    ]
    api_server(
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(200, json={"projects": without, "next_page_token": None}),
    )

    assert run("list", *flags) == 0

    out = capsys.readouterr().out
    if flags:
        assert [shown["visibility"] for shown in json.loads(out)["projects"]] == ["public", "private", None, None]
    else:
        lines = out.splitlines()
        public = lines[0].index("PUBLIC")
        assert [line[public:].rstrip() for line in lines[2:]] == ["yes", "-", "?", "?"]


def test_list_shows_once_a_project_that_both_lists_hold(api_server, capsys):
    # As a project with tasks that a message made a conversation, should a server list it among both kinds.
    requests = api_server(
        httpx.Response(200, json={"projects": [listed(MID, "2026-11-03T00:00:00")], "pagination_key": "key-mid"}),
        httpx.Response(
            200, json={"projects": [summary(MID, "2026-11-03T00:00:00", "running")], "next_page_token": "token-mid"}
        ),
    )

    assert run("list", "--limit", "1", "--json") == 0

    page = json.loads(capsys.readouterr().out)
    # As the conversation it is, with each list's key past it, so the next page shows it from neither.
    assert [(shown["project_id"], shown["status_name"]) for shown in page["projects"]] == [(MID, "RUNNING")]
    assert json.loads(base64.urlsafe_b64decode(page["pagination_key"])) == ["key-mid", "token-mid"]
    assert len(requests) == 2


def test_list_and_tasks_show_how_a_stopped_conversation_ended(api_server, capsys):
    endings = {NEWEST: "canceled", NEW: "stopped_at_check_in", MID: "out_of_budget", OLD: "incomplete"}
    without = [
        summary(project_id, f"2026-11-0{day}T00:00:00") | {"unresolved_reason": ending}
        for day, (project_id, ending) in zip("5432", endings.items(), strict=True)
    ]
    # As a server that doesn't say how a prompt ended lists it.
    without.append(summary(PROJECT_ID, "2026-11-01T00:00:00"))
    api_server(
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(200, json={"projects": without, "next_page_token": None}),
        project(),
        snapshot("idle", index=4, unresolved_reason="canceled"),
        DONE,
    )

    assert run("list", "--json") == 0

    assert [shown["latest_run_status"] for shown in json.loads(capsys.readouterr().out)["projects"]] == [
        "CANCELED",
        "CANCELED",
        "OUT_OF_BUDGET",
        "COMPLETE",
        "COMPLETE",
    ]

    # Its one task reads as the list does, though Aristotle had replied before the cancel.
    assert run("tasks", PROJECT_ID, "--json") == 0

    assert [task["status"] for task in json.loads(capsys.readouterr().out)["tasks"]] == ["CANCELED"]


def test_list_shows_a_conversation_that_needs_the_user_and_one_in_a_status_of_a_newer_server(api_server, capsys):
    without = [
        summary(NEWEST, "2026-11-04T00:00:00") | {"unresolved_reason": "incomplete", "blocked": True},
        summary(NEW, "2026-11-02T00:00:00", "resting"),
    ]
    api_server(
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(200, json={"projects": without, "next_page_token": None}),
    )

    assert run("list", "--json") == 0

    assert [shown["latest_run_status"] for shown in json.loads(capsys.readouterr().out)["projects"]] == [
        "COMPLETE_WITH_ERRORS",
        "UNKNOWN",
    ]


def test_list_shows_ids_in_full_for_conversations_which_only_their_full_id_finds(api_server, capsys, monkeypatch):
    monkeypatch.setattr("aristotlelib.cli.table.terminal_width", lambda: 200)
    api_server(
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(
            200, json={"projects": [summary(NEW, "2026-11-02T00:00:00", "paused")], "next_page_token": None}
        ),
    )

    assert run("list") == 0

    row = capsys.readouterr().out.splitlines()[2].split()
    assert (row[0], row[-3], row[-2], row[-1]) == (NEW, "IDLE", "PAUSED", "-")


@pytest.mark.parametrize("answer", [NOT_OFFERED, httpx.Response(200, json={"projects": [], "next_page_token": None})])
def test_list_keeps_the_key_of_projects_with_tasks_where_there_are_no_conversations(api_server, capsys, answer):
    with_tasks = [listed(MID, "2026-11-03T00:00:00", **{MARK: False})]
    requests = api_server(
        httpx.Response(200, json={"projects": with_tasks, "pagination_key": "key-mid"}),
        answer,
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
    )

    assert run("list", "--limit", "1", "--json") == 0

    assert json.loads(capsys.readouterr().out)["pagination_key"] == "key-mid"

    assert run("list", "--limit", "1", "--pagination-key", "key-mid", "--json") == 0

    # Such a key lists only the projects with tasks: the conversations were listed to their end.
    assert paths(requests[-1:]) == ["GET /project"]
    assert requests[-1].url.params["pagination_key"] == "key-mid"


def test_list_filters_conversations_by_status_too(api_server, capsys):
    without = [summary(NEWEST, "2026-11-04T00:00:00", "running"), summary(NEW, "2026-11-02T00:00:00", "failed")]
    requests = api_server(
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(200, json={"projects": without, "next_page_token": None}),
    )

    assert run("list", "--status", "IDLE", "--json") == 0

    assert requests[0].url.params["status"] == "2"
    assert [shown["project_id"] for shown in json.loads(capsys.readouterr().out)["projects"]] == [NEW]


def test_list_by_status_reads_past_the_conversations_with_another_status(api_server, capsys):
    # The two newest projects are conversations Aristotle works on. They filled the page, which then showed no project.
    working = [summary(NEWEST, "2026-11-05T00:00:00", "running"), summary(NEW, "2026-11-04T00:00:00", "running")]
    requests = api_server(
        httpx.Response(200, json={"projects": [listed(MID, "2026-11-03T00:00:00", **{MARK: False})]}),
        httpx.Response(200, json={"projects": working, "next_page_token": "token-new"}),
        httpx.Response(200, json={"projects": [summary(OLD, "2026-11-01T00:00:00")], "next_page_token": None}),
    )

    assert run("list", "--status", "IDLE", "--limit", "2", "--json") == 0

    page = json.loads(capsys.readouterr().out)
    # An idle project with tasks shows among the idle conversations, by creation.
    assert [shown["project_id"] for shown in page["projects"]] == [MID, OLD]
    assert page["pagination_key"] is None
    assert requests[2].url.params["page_token"] == "token-new"


def test_list_leaves_it_to_the_server_to_find_the_running_conversations(api_server, capsys):
    # Few of an account's conversations run, so reading past the others page by page would take a request for each.
    requests = api_server(
        httpx.Response(200, json={"projects": [listed(MID, "2026-11-03T00:00:00", status=1, **{MARK: False})]}),
        httpx.Response(
            200, json={"projects": [summary(OLD, "2026-11-01T00:00:00", "running")], "next_page_token": None}
        ),
    )

    assert run("list", "--status", "RUNNING", "--json") == 0

    assert requests[1].url.params["status"] == "running"
    assert [shown["project_id"] for shown in json.loads(capsys.readouterr().out)["projects"]] == [MID, OLD]


SHARES = httpx.Response(
    200, json={"organization_id": "org-1", "name": "Acme", "organization_type": 2, "role": 2, "projects_shared": True}
)
"""The read of an organization whose members share projects."""
YOURS = {"display_name": "Jo Example", "initials": "JE", "picture": None}
"""How a list of the organization's projects names the caller."""
YOURS_ONLY = (
    "Aristotle listed only your own conversation projects, those it works on as a single conversation, so other "
    "members' are left out. To read a teammate's, pass its full id, as in the link to it in the web app."
)


def owned(project: dict, owner: str | None = None) -> dict:
    """``project`` as a list of the organization's projects gives it: someone else's, named ``owner``, or else the
    caller's."""
    named = YOURS if owner is None else {"display_name": owner, "initials": "AL", "picture": None}
    return project | {"owner": named, "read_only": owner is not None, "can_archive": owner is None}


def test_organization_lists_every_members_conversations_among_its_other_projects_and_pages_through_both(
    api_server, capsys, caplog
):
    with_tasks = [
        owned(listed(MID, "2026-11-03T00:00:00", **{MARK: False}), "Ada Lovelace"),
        owned(listed(OLD, "2026-11-01T00:00:00", **{MARK: False})),
    ]
    without = [
        owned(summary(NEWEST, "2026-11-04T00:00:00", "running"), "Ada Lovelace"),
        owned(summary(NEW, "2026-11-02T00:00:00")),
    ]
    requests = api_server(
        SHARES,
        httpx.Response(200, json={"projects": with_tasks, "pagination_key": "key-old"}),
        httpx.Response(200, json={"projects": without, "next_page_token": "token-new"}),
        httpx.Response(200, json={"projects": with_tasks[:1], "pagination_key": "key-mid"}),
        httpx.Response(200, json={"projects": without[:1], "next_page_token": "token-newest"}),
        SHARES,
        httpx.Response(200, json={"projects": with_tasks[1:], "pagination_key": None}),
        httpx.Response(200, json={"projects": without[1:], "next_page_token": None}),
    )

    assert run("list", "--organization", "--limit", "2", "--json") == 0

    page = json.loads(capsys.readouterr().out)
    assert [(shown["project_id"], shown["owner"], shown["read_only"]) for shown in page["projects"]] == [
        (NEWEST, "Ada Lovelace", True),
        (MID, "Ada Lovelace", True),
    ]
    # A conversation's record has the keys of any other project's.
    assert sorted(page["projects"][0]) == sorted(page["projects"][1])

    assert run("list", "--organization", "--limit", "2", "--pagination-key", page["pagination_key"], "--json") == 0

    out = capsys.readouterr().out
    page = json.loads(out)
    assert [(shown["project_id"], shown["owner"], shown["read_only"]) for shown in page["projects"]] == [
        (NEW, None, False),
        (OLD, None, False),
    ]
    assert page["pagination_key"] is None
    assert YOURS["display_name"] not in out
    listings = [request for request in requests if request.url.path != "/api/v3/organization"]
    assert [request.url.params.get("scope") for request in listings] == ["organization"] * 6
    assert requests[-1].url.params["page_token"] == "token-newest"
    assert YOURS_ONLY not in caplog.messages


def test_organization_table_names_the_owner_of_each_conversation_and_you_for_yours(api_server, capsys, monkeypatch):
    monkeypatch.setattr("aristotlelib.cli.table.terminal_width", lambda: 200)
    without = [
        owned(summary(NEWEST, "2026-11-04T00:00:00"), "Ada Lovelace"),
        owned(summary(NEW, "2026-11-02T00:00:00")),
    ]
    api_server(
        SHARES,
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        httpx.Response(200, json={"projects": without, "next_page_token": None}),
    )

    assert run("list", "--organization") == 0

    header, _, *rows = capsys.readouterr().out.splitlines()
    owner, name = header.index("OWNER"), header.index("NAME")
    assert [(row.split()[0], row[owner:name].rstrip()) for row in rows] == [(NEWEST, "Ada Lovelace"), (NEW, "you")]


@pytest.mark.parametrize("flags", [[], ["--json"]], ids=["table", "--json"])
def test_organization_says_other_members_conversations_are_left_out_where_the_server_lists_only_yours(
    api_server, capsys, caplog, monkeypatch, flags
):
    monkeypatch.setattr("aristotlelib.cli.table.terminal_width", lambda: 200)
    teammates = owned(listed(MID, "2026-11-03T00:00:00", **{MARK: False}), "Ada Lovelace")
    # As a server that predates the organization's list of conversations answers: with the caller's, owner unsaid.
    api_server(
        SHARES,
        httpx.Response(200, json={"projects": [teammates], "pagination_key": None}),
        httpx.Response(200, json={"projects": [summary(NEW, "2026-11-02T00:00:00")], "next_page_token": None}),
    )

    assert run("list", "--organization", *flags) == 0

    out = capsys.readouterr().out
    if flags:
        shown = [(listed["project_id"], listed["owner"], listed["read_only"]) for listed in json.loads(out)["projects"]]
        assert shown == [(MID, "Ada Lovelace", True), (NEW, None, False)]
    else:
        header, _, *rows = out.splitlines()
        owner, name = header.index("OWNER"), header.index("NAME")
        assert [row[owner:name].rstrip() for row in rows] == ["Ada Lovelace", "you"]
    assert caplog.messages[-1] == YOURS_ONLY


def test_an_empty_organization_page_still_says_other_members_conversations_are_left_out(api_server, capsys, caplog):
    api_server(
        SHARES,
        httpx.Response(200, json={"projects": [], "pagination_key": None}),
        # The caller's one conversation, running, which --status IDLE leaves out of the page.
        httpx.Response(200, json={"projects": [summary(NEW, "2026-11-02T00:00:00", "running")]}),
    )

    assert run("list", "--organization", "--status", "IDLE") == 0

    assert capsys.readouterr().out == ""
    assert caplog.messages[-2:] == ["No projects found in your organization.", YOURS_ONLY]


@pytest.mark.parametrize(
    ("whose", "expected"),
    [
        (
            {"owner": {"display_name": "Ada Lovelace", "initials": "AL"}, "read_only": True, "can_archive": False},
            ("Ada Lovelace", True, False),
        ),
        (
            {"owner": {"display_name": " ", "initials": "AL"}, "read_only": True, "can_archive": True},
            ("AL", True, True),
        ),
        ({"owner": YOURS, "read_only": False, "can_archive": True}, (None, False, True)),
        ({}, (None, False, False)),
    ],
    ids=["a teammate's", "an admin's view of a teammate's without a name", "yours", "a server that predates owners"],
)
async def test_the_library_reads_whose_each_conversation_of_the_organization_is(api_server, whose, expected):
    requests = api_server(
        httpx.Response(200, json={"projects": [summary(NEW, "2026-11-02T00:00:00") | whose], "next_page_token": None})
    )

    page = await Conversation.list_projects(limit=10, page_token=None, archived=False, organization=True)

    assert page is not None
    assert requests[0].url.params["scope"] == "organization"
    [shown] = [as_project(listed) for listed in page.projects]
    assert (shown.owner, shown.read_only, shown.can_archive) == expected


TEAMMATES = {"read_only": True, "owner_initials": "AL"}
"""What a read of a teammate's project by its id says of whose it is."""
OWNER_ONLY = ("aristotle continue", "aristotle cancel", "--answer", "Answer with")
"""What the CLI suggests only for a project of the caller's own."""
WAITING_FOR_ITS_OWNER = (
    "Aristotle is waiting for answers, which only the project's owner can give. See the questions with:\n"
    f"  aristotle questions {PROJECT_ID}"
)


@pytest.mark.parametrize(
    ("served", "said"),
    [
        (
            snapshot("paused", index=4, pause_reason="credit_check_in", credit_check_in=CHECK_IN),
            "Aristotle paused at a credit check-in after using 1,200 credits. Nothing runs until the project's owner "
            "resumes it or cancels it.",
        ),
        (
            snapshot("paused", index=4, pause_reason="out_of_credits"),
            "Aristotle paused because your organization ran out of credits. It keeps what it did. Nothing runs until "
            "the organization has credits and the project's owner resumes it, or cancels it.",
        ),
        (
            snapshot("paused", index=4, pause_reason="out_of_credits", out_of_credits_scope="member"),
            "Aristotle paused because the project's owner reached their monthly credit budget. It keeps what it did. "
            "Nothing runs until an organization admin raises that budget or the month ends in UTC, and the project's "
            "owner resumes it, or cancels it.",
        ),
        (snapshot("idle", index=4, unresolved_reason="canceled"), "Task was canceled."),
        (snapshot("idle", index=4, unresolved_reason="out_of_budget"), "Task ran out of budget."),
        (snapshot("failed", index=4), "Task failed due to an internal error. The team at Harmonic has been notified."),
        (
            snapshot("idle", index=4, unresolved_reason="incomplete", blocked=True),
            "FIFO holds.\n\n## Aristotle stopped before finishing\n\nIt needs decisions only the project's owner can "
            "make, listed in the summary above.",
        ),
    ],
    ids=["check-in", "out of credits", "a member's monthly budget", "canceled", "out of budget", "failed", "blocked"],
)
def test_show_of_a_teammates_conversation_suggests_no_command_only_its_owner_can_run(api_server, caplog, served, said):
    api_server(project(**TEAMMATES), served, DONE, property_page())

    assert run("show", PROJECT_ID) == 0

    assert said in caplog.messages
    assert not [text for text in OWNER_ONLY if text in caplog.text]


@pytest.mark.parametrize("flags", [[], ["--non-interactive"]], ids=["show", "non-interactive"])
def test_a_teammates_conversation_waiting_for_an_answer_says_only_its_owner_can_give_one(
    api_server, capsys, caplog, flags
):
    history = events(message(1, "user", "Prove it"), event(3, "question", question=question()), status_event(5, "idle"))
    waiting = snapshot("idle", index=5, questions=[question()], unresolved_reason=None, blocked=False)
    api_server(project(**TEAMMATES), waiting, history, property_page())

    assert run("show", PROJECT_ID, *flags) == (10 if flags else 0)

    assert WAITING_FOR_ITS_OWNER in caplog.messages
    assert not [text for text in OWNER_ONLY if text in caplog.text]
    if flags:
        # The project as it stands, as a wait on someone else's run with tasks gives it, not the questions to answer.
        result = json.loads(capsys.readouterr().out)
        assert (result["task"]["status"], result["task"]["read_only"]) == ("COMPLETE", True)
        assert "questions" not in result


def a_teammates_run_that_asks() -> list[httpx.Response]:
    """What a wait on a teammate's conversation reads while Aristotle asks a question and then stops to wait for its
    answer: the project, its events, and each read of it again after an event that changes how it stands."""
    asked, stopped = event(4, "question", question=question()), status_event(5, "idle")
    return [
        project(**TEAMMATES),
        snapshot(),
        PROMPTED,
        events(asked),
        snapshot(index=4, questions=[question()]),
        events(message(1, "user", "Prove it"), asked),
        events(stopped),
        snapshot("idle", index=5, questions=[question()]),
        events(message(1, "user", "Prove it"), asked, stopped),
        # Read again once the wait ends.
        project(**TEAMMATES),
    ]


def test_a_non_interactive_wait_on_a_teammates_conversation_goes_on_past_its_question(api_server, capsys, caplog):
    stopped = events(message(1, "user", "Prove it"), event(4, "question", question=question()), status_event(5, "idle"))
    requests = api_server(*a_teammates_run_that_asks(), stopped, property_page())

    assert run("show", PROJECT_ID, "--non-interactive") == 10

    # It read on after the question, until Aristotle stopped.
    assert [request.url.params["after"] for request in requests if "after" in request.url.params] == ["3", "4"]
    result = json.loads(capsys.readouterr().out)
    assert "questions" not in result
    assert result["task"]["read_only"] is True
    assert WAITING_FOR_ITS_OWNER in caplog.messages
    assert not [text for text in OWNER_ONLY if text in caplog.text]


async def test_the_library_s_wait_on_a_teammates_conversation_hands_back_no_question(api_server):
    """As a wait on a teammate's run with tasks: only the project's owner can answer."""
    requests = api_server(*a_teammates_run_that_asks())
    teammates = await Project.from_id(PROJECT_ID)
    [task], _ = await teammates.get_tasks()

    assert await task.wait_for_completion(stop_on_questions=True) == []

    # It read on after the question, until Aristotle stopped.
    assert [request.url.params["after"] for request in requests if "after" in request.url.params] == ["3", "4"]


@pytest.mark.usefixtures("terminal_size")
def test_following_a_teammates_conversation_at_a_terminal_says_only_its_owner_can_answer(api_server, caplog):
    api_server(*a_teammates_run_that_asks(), property_page())
    terminal = Terminal()

    with patch("sys.stdout", new=terminal):
        assert run("show", PROJECT_ID) == 10

    assert "1 question pending — only the project's owner can answer" in terminal.getvalue()
    assert "answer with" not in terminal.getvalue()
    assert WAITING_FOR_ITS_OWNER in caplog.messages
    assert not [text for text in OWNER_ONLY if text in caplog.text]


def test_an_interrupted_wait_on_a_teammates_conversation_names_no_cancel(api_server, capsys, caplog):
    api_server(project(**TEAMMATES), snapshot(), PROMPTED, ctrl_c_before_answering)

    assert run("show", PROJECT_ID, "--wait", "--json") == 130

    assert f"Task {PROJECT_ID} is still running.\nFollow it with: aristotle show {PROJECT_ID}" in caplog.messages
    assert "aristotle cancel" not in caplog.text
    assert json.loads(capsys.readouterr().out)["task"]["read_only"] is True


@pytest.mark.parametrize(
    ("command", "task_of"),
    [("tasks", lambda result: result["tasks"][0]), ("questions", lambda result: result["task"])],
    ids=["tasks", "questions"],
)
def test_a_teammates_conversation_s_work_reads_as_a_task_of_someone_else_s(api_server, capsys, command, task_of):
    api_server(project(**TEAMMATES), snapshot("idle", index=4), DONE)

    assert run(command, PROJECT_ID, "--json") == 0

    assert task_of(json.loads(capsys.readouterr().out))["read_only"] is True


async def test_the_library_reads_a_teammates_conversation_s_work_as_a_task_of_someone_else_s(api_server):
    api_server(project(**TEAMMATES), snapshot("idle", index=4), DONE)

    teammates = await Project.from_id(PROJECT_ID)
    [task], _ = await teammates.get_tasks()

    assert task.read_only is True
