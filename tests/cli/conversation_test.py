"""Tests for the CLI's commands on a conversation, a project that has no tasks, against a mock server."""

import base64
import io
import json
import logging
import os
import tarfile
import uuid
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from aristotlelib import api_request, local_file_utils
from aristotlelib.agent_task import TaskStatus
from aristotlelib.ci import manifest
from aristotlelib.cli.controller import main
from aristotlelib.conversation import Conversation
from aristotlelib.conversation_models import ProjectFileLineRange
from aristotlelib.declaration import DeclarationStatus
from aristotlelib.project import AgentQuestionsSetting, Project, ProjectStatus
from tests.cli.conftest import ctrl_c_before_answering

PROJECT_ID = "3f1002f7-0b6c-4c1e-9d8e-2a4b5c6d7e8f"
QUESTION_ID = "8a1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d"
UPLOAD_ID = "0d9c8b7a-6f5e-4d3c-8b2a-1f0e9d8c7b6a"
UPLOAD_URL = "https://storage.example/upload?session=abc"
# As the server sends a project's times: in UTC, without a zone. An event's time ends in Z.
CREATED_AT = "2026-11-01T12:00:00.123456"
# The field the server marks a conversation with.
MARK = Project.model_fields["conversation"].validation_alias.choices[0]

ENABLED = httpx.Response(422, json={"detail": [{"loc": ["body", "prompt"], "msg": "Field required"}]})
NOT_ENABLED = httpx.Response(403, json={"detail": "Projects are not enabled for this organization"})
NOT_OFFERED = httpx.Response(404, json={"detail": "Not Found"})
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
    """A conversation as its own routes give it."""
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
        "properties": [],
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
    requests = api_server(ENABLED, snapshot(), snapshot(), PROMPTED)

    assert run("submit", "Prove it", "--json") == 0

    assert paths(requests) == [
        "POST /projects",
        "POST /projects",
        f"GET /projects/{PROJECT_ID}",
        f"GET /projects/{PROJECT_ID}/events",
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
    idle = snapshot("idle", index=4, properties=[stated("proved")])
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
    assert paths(requests)[11] == f"POST /projects/{PROJECT_ID}/messages"
    # The task's events are the project's, newest first unless asked otherwise.
    latest, older = await again.get_events(limit=2)
    assert ([shown.content for shown in latest], older) == (["Now prove it is bounded", "FIFO holds."], "3")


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
    requests = api_server(ENABLED, UPLOAD, httpx.Response(200), snapshot(), snapshot(), PROMPTED)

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
        # The wait's own read of the project, and the read that finds no files to save.
        project(),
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
    )

    assert run("submit", "Prove it", "--wait", "--json") == 0

    result = json.loads(capsys.readouterr().out)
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
    requests = api_server(project(), waiting, history)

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
    # Nothing is followed: it doesn't run.
    assert len(requests) == 3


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
    api_server(project(), snapshot("idle", index=5, questions=[question()]), history)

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
    )

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"
    assert [requests[index].url.params["after"] for index in (3, 6)] == ["3", "3"]


def test_a_wait_reads_the_project_again_when_no_event_comes(api_server, capsys):
    api_server(project(), snapshot(), PROMPTED, events(next_after=3), snapshot("idle", index=4), DONE, project())

    assert run("show", PROJECT_ID, "--wait", "--json", "--limit", "0") == 0

    assert json.loads(capsys.readouterr().out)["task"]["status"] == "COMPLETE"


def test_a_wait_reads_on_past_the_events_it_has_no_use_for(api_server, capsys):
    # Most of what comes while Aristotle works is a tool call's. Reading the project again for each takes two more
    # requests, one of them for its latest 500 events.
    tool_calls = events(event(4, "tool_call", name="exec"), event(5, "tool_result", call_id="call-1"))
    stopped = [events(status_event(6, "idle")), snapshot("idle", index=6), DONE]
    requests = api_server(project(), snapshot(), PROMPTED, tool_calls, *stopped, project())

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


def test_show_prints_a_conversation_as_a_task(api_server, caplog):
    properties = [stated("proved", name="Queue.fifo"), stated("unresolved", "out_of_budget"), stated("definition")]
    api_server(project(), snapshot("idle", index=4, properties=properties), DONE)

    assert run("show", PROJECT_ID) == 0

    status, name, task, shown, reply = caplog.messages[0].split("\n") + [caplog.messages[1]]
    assert status.startswith("COMPLETE (started ")
    assert (name, task, shown) == ("Prove the queue is FIFO", f"Task: {PROJECT_ID}", f"Project: {PROJECT_ID}")
    assert reply == "FIFO holds."
    # Its definitions aren't counted.
    assert caplog.messages[2:] == ["Properties: 1 proved · 0 refuted · 0 in progress · 1 unresolved"]


def test_show_json_gives_the_properties_as_a_task_s_result_does(api_server, capsys):
    properties = [stated("proved"), stated("refuted"), stated("in_progress"), stated("unresolved", "canceled")]
    api_server(project(has_files=True), snapshot("idle", index=4, properties=properties), DONE)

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
    # The files that support a result, as `download --artifact` takes them, without the source it is about.
    assert result["properties"][1]["artifact_paths"] == ["Spec/Queue.lean", "reports/refuted.txt"]
    assert (result["project"]["status_name"], result["project"]["latest_run_status"]) == ("IDLE", "COMPLETE")
    assert result["events"] == []
    assert "conversation" not in out


def test_show_counts_no_properties_while_aristotle_works(api_server, capsys):
    api_server(project(), snapshot(properties=[stated("in_progress")]), PROMPTED)

    assert run("show", PROJECT_ID, "--json", "--limit", "0") == 0

    result = json.loads(capsys.readouterr().out)
    assert (result["property_counts"], len(result["properties"])) == (None, 1)


def test_show_pages_through_the_events(api_server, capsys, caplog):
    page = events(message(28, "user", "Prove it"), message(29, "agent", "FIFO holds."), next_before=28)
    requests = api_server(project(), snapshot("idle", index=30), DONE, page)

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
    requests = api_server(project(), snapshot("idle", index=9), DONE, latest, earlier)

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
    requests = api_server(project(), snapshot("idle", index=4), DONE)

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
    # A server that predates such a field leaves it out, where a newer one sends null.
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
    api_server(project(), httpx.Response(200, json=body), history, history)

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
    body = json.loads(snapshot("idle", index=4, properties=properties, of_a_newer_server=[1]).content)
    del body["visibility"], body["owner_name"], body["restoring_files"]
    api_server(project(), httpx.Response(200, json=body), DONE)

    assert run("show", PROJECT_ID) == 0

    assert caplog.messages[0].startswith("COMPLETE (started ")
    # A status this version doesn't know counts as in progress.
    assert caplog.messages[2:] == ["Properties: 1 proved · 0 refuted · 1 in progress"]


async def test_a_property_says_whether_it_is_finalized_and_where_its_specification_is_where_the_server_says(api_server):
    spec = {"kind": "spec", "file": {"path": "Spec/Queue.lean"}, "anchor": None}
    sent = stated("proved") | {"finalized": True, "files": [spec | {"line_range": {"start_line": 3, "end_line": 9}}]}
    # A server that predates the fields leaves them out, though finalized is never null.
    unsent = {
        name: value for name, value in stated("proved").items() if name != "lean_declaration_fully_qualified_name"
    }
    api_server(snapshot("idle", index=4, properties=[sent, unsent | {"files": [spec]}]))

    read = await Conversation.from_id(PROJECT_ID)

    assert [(listed.finalized, listed.files[0].line_range) for listed in read.properties] == [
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
    api_server(project(), snapshot("idle", index=6), page, page)

    assert run("show", PROJECT_ID, "--limit", "10") == 0

    assert caplog.messages[0].startswith("COMPLETE (started ")
    assert caplog.messages[1] == "FIFO holds."
    assert caplog.messages[2:] == ["MESSAGE: Prove it", "AGENT_FOLLOW_UP: FIFO holds.", "Finished"]


def test_a_conversation_stopped_before_its_reply_reads_as_canceled(api_server, caplog):
    stopped = events(message(1, "user", "Prove it"), status_event(2, "running"), status_event(3, "idle"))
    api_server(project(), snapshot("idle", index=3, properties=[stated("proved")]), stopped)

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
    api_server(project(), snapshot("idle", index=3, unresolved_reason=None), idle)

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
    requests = api_server(project(), snapshot("idle", index=5, properties=properties), history)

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
        ["Spec/Queue.lean", "reports/proved.txt"],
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
    api_server(project(), snapshot("idle", index=4, properties=properties), DONE)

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
    served = (project(), snapshot("idle", index=4, properties=properties), DONE)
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


def test_properties_lists_a_conversation_s_definitions(api_server, capsys):
    properties = [stated("proved"), stated("definition")]
    api_server(project(), snapshot("idle", index=4, properties=properties), DONE)

    assert run("properties", PROJECT_ID, "--kind", "definition", "--json") == 0

    (definition,) = json.loads(capsys.readouterr().out)["declarations"]
    assert (definition["name"], definition["declaration_type_name"]) == ("The queue is definition", "DEFINITION")


def test_properties_of_a_project_with_tasks_asks_nothing_of_a_conversation(api_server, caplog):
    requests = api_server(project(**{MARK: False}), NO_DECLARATIONS)

    assert run("properties", PROJECT_ID) == 0

    assert caplog.messages == ["No properties found."]
    assert len(requests) == 2


def test_property_shows_one_a_conversation_states(api_server, capsys, caplog):
    properties = [stated("proved", name="Queue.fifo"), stated("refuted")]
    api_server(project(), snapshot("idle", index=4, properties=properties), DONE)

    assert run("property", PROJECT_ID, "fifo") == 0

    record = capsys.readouterr().out.splitlines()
    assert record[0] == "Queue.fifo"
    # The line that the property points at comes with the property's file, and its public specification is a file of
    # a kind of its own.
    for line in (
        "Status:        PROVED",
        "Source:        queue.c",
        "Anchor:        int push(int value);",
        "Generated:     Spec/Queue.lean",
        "Artifacts:     Spec/Queue.lean",
        "               reports/proved.txt",
    ):
        assert line in record
    assert f"aristotle download {PROJECT_ID} --artifact Spec/Queue.lean --artifact reports/proved.txt" in caplog.text


def test_property_shows_a_dash_for_each_file_a_conversation_s_property_lacks(api_server, capsys):
    api_server(project(), snapshot("idle", index=4, properties=[stated("in_progress") | {"files": []}]), DONE)

    assert run("property", PROJECT_ID, "p-in_progress") == 0

    record = capsys.readouterr().out.splitlines()
    for line in ("Source:        -", "Generated:     -", "Artifacts:     -"):
        assert line in record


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
        return snapshot("idle", index=4, has_files=True, properties=properties)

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
    assert caplog.messages == [
        f"Prompt submitted to project {PROJECT_ID}, task {PROJECT_ID}",
        f"If Aristotle asks anything, answer with:\n  aristotle questions {PROJECT_ID}",
    ]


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
    assert (row[0], row[-2], row[-1]) == (NEW, "IDLE", "PAUSED")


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
