"""Conversations: projects that Aristotle works on as one conversation, with no tasks, which Project.conversation marks.

Only some Aristotle servers offer them, and only to accounts that have them enabled: conversations_enabled() says
whether a new project here is one.
"""

import asyncio
import contextlib
import contextvars
import typing
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import httpx
from typing_extensions import Self

from aristotlelib import api_request, local_file_utils, project
from aristotlelib.agent_task import TaskStatus
from aristotlelib.conversation_models import (
    CreateProjectRequest,
    CreateUploadRequest,
    Project,
    ProjectAnswerRequest,
    ProjectCreditCheckInEvent,
    ProjectDatedProperty,
    ProjectEventPage,
    ProjectInterruptRequest,
    ProjectMessageEvent,
    ProjectMessageRequest,
    ProjectOutOfCreditsEvent,
    ProjectPage,
    ProjectPropertyEvent,
    ProjectPropertyPage,
    ProjectQuestionEvent,
    ProjectStatusEvent,
    ProjectSubagentEvent,
    ProjectSummary,
    Upload,
)

# Each server's longest wait for events, in seconds.
MAX_EVENT_WAIT_SECONDS = 25
# How many properties get_properties() reads in one request: the most a server sends in a page.
PROPERTY_PAGE_SIZE = 100
# How much of an upload goes in one write, as httpx writes a file.
UPLOAD_PIECE_BYTES = 64 * 1024
RUN_STATUSES = {
    "running": TaskStatus.IN_PROGRESS,
    "paused": TaskStatus.PAUSED,
    "idle": TaskStatus.COMPLETE,
    "failed": TaskStatus.FAILED,
}
"""How a project's status reads as a task's, where nothing says how its latest prompt ended."""
SEARCH_LIMIT = 500
"""How many of the account's most recent conversations search() reads: their list takes no filter, and is slow."""
move_sent: contextvars.ContextVar[bool] = contextvars.ContextVar("move_sent", default=False)
"""Set once a send_message() in this context with ``moves`` starts sending its message, after which Aristotle may take
it however the command ends."""
# A message that makes a project with tasks a conversation is answered once the project's files are copied.
_MOVE_TIMEOUT = httpx.Timeout(
    api_request.DEFAULT_TIMEOUT_SECONDS,
    connect=api_request.CONNECT_TIMEOUT_SECONDS,
    read=api_request.UPLOAD_READ_TIMEOUT_MAX_SECONDS,
)

ConversationEvent = (
    ProjectMessageEvent
    | ProjectStatusEvent
    | ProjectQuestionEvent
    | ProjectPropertyEvent
    | ProjectSubagentEvent
    | ProjectCreditCheckInEvent
    | ProjectOutOfCreditsEvent
)
# Each event's model by the kind its schema gives it.
_EVENT_KINDS: dict[str, type[ConversationEvent]] = {
    model.model_fields["kind"].default: model for model in typing.get_args(ConversationEvent)
}


async def conversations_enabled() -> bool:
    """Whether a new project on this account is a conversation: the server offers them and the account has them enabled.
    It asks with a request for one that has no prompt, which the server refuses either way, so nothing is created."""
    async with api_request.AristotleRequestClient() as client:
        try:
            await client.post("/projects", json={}, idempotent=True)
        except api_request.AristotleAPIError as e:
            # The server misses the prompt only once it has checked that the account may create conversations.
            if e.status_code in (403, 404, 422) and not isinstance(e, api_request._IntermediaryError):
                return e.status_code == 422
            raise
    raise api_request.AristotleAPIError("The server accepted a project request without a prompt.")


def run_status(listed: ProjectSummary | Project) -> TaskStatus:
    """How ``listed``'s work stands, as a task's status: UNKNOWN for a status this version doesn't know. A server that
    doesn't say how the latest prompt ended gives one that a cancel or the usage limit ended as COMPLETE."""
    if listed.unresolved_reason in ("canceled", "stopped_at_check_in"):
        return TaskStatus.CANCELED
    if listed.unresolved_reason == "out_of_budget":
        return TaskStatus.OUT_OF_BUDGET
    if listed.unresolved_reason == "system_error":
        return TaskStatus.FAILED
    if listed.blocked:
        # Aristotle left work it couldn't finish on its own.
        return TaskStatus.COMPLETE_WITH_ERRORS
    return RUN_STATUSES.get(listed.status, TaskStatus.UNKNOWN)


def as_project(listed: ProjectSummary | Project) -> project.Project:
    """``listed`` as a project with tasks reads, its latest run standing as its work does, and whose it is as a list of
    projects says, where ``listed`` is from one."""
    summary = listed if isinstance(listed, ProjectSummary) else None
    owner = None if summary is None else summary.owner
    return project.Project(
        project_id=str(listed.project_id),
        created_at=listed.created_at,
        # Nothing says when it was last updated.
        last_updated=listed.created_at,
        description=listed.title,
        status=project.ProjectStatus.RUNNING if listed.status == "running" else project.ProjectStatus.IDLE,
        latest_run_status=run_status(listed),
        has_input=False,
        has_files=listed.has_files,
        archived_at=listed.archived_at,
        # Project reads a value this version doesn't know as None, which `aristotle list` shows as `?`, not as private.
        visibility=listed.visibility,
        owner=None if owner is None else project.owner_name(owner.display_name, owner.initials),
        read_only=summary is not None and bool(summary.read_only),
        can_archive=summary is not None and bool(summary.can_archive),
        conversation=True,
    )


async def search(archived: bool) -> tuple[list[project.Project], bool]:
    """The account's conversations as projects, newest first, or its archived ones with ``archived``: the SEARCH_LIMIT
    most recent, and whether those are all of them."""
    listed: list[project.Project] = []
    token = None
    for _ in range(SEARCH_LIMIT // 100):
        page = await Conversation.list_projects(limit=100, page_token=token, archived=archived)
        if page is not None:
            listed += [as_project(found) for found in page.projects]
            token = page.next_page_token
        if page is None or token is None:
            return listed, True
    return listed, False


@contextlib.asynccontextmanager
async def _found(project_id: str | uuid.UUID) -> AsyncGenerator[None, None]:
    """Raise AristotleNotFoundError for the server's 403 or 404 about the project."""
    try:
        yield
    except api_request.AristotleAPIError as e:
        if e.status_code in (403, 404) and not isinstance(e, api_request._IntermediaryError):
            raise api_request.AristotleNotFoundError("project", str(project_id), e.status_code) from e
        raise


class ConversationEventPage(NamedTuple):
    """A page of a conversation's events, oldest first."""

    events: list[ConversationEvent]
    """The page's events, less kinds this version doesn't know."""
    next_after: int
    """Pass back as ``after`` for the events that follow."""
    next_before: int | None
    """Pass back as ``before`` for the events that precede the page; None when none do."""


class Conversation(Project):
    """A project Aristotle works on as one conversation, as of its last refresh. ``index`` is the last event it
    reflects."""

    @classmethod
    async def create(
        cls, prompt: str, archive: Path | str | None = None, *, enable_user_questions: bool = True
    ) -> Self:
        """Start a conversation on ``prompt`` and, if given, the files in the gzipped tar at ``archive``. Without
        ``enable_user_questions``, Aristotle can ask nothing, in this prompt or a later one.

        Raises:
            LeanProjectError: If the archive is over local_file_utils.MAX_FILE_SIZE_BYTES.
            ArchiveError: If the archive can't be read, before anything is sent.
        """
        upload_id = None if archive is None else await _upload(Path(archive))
        # Unvalidated, so the server says what it refuses in a prompt.
        request = CreateProjectRequest.model_construct(
            operation_id=uuid.uuid4(), prompt=prompt, upload_id=upload_id, enable_user_questions=enable_user_questions
        )
        async with api_request.AristotleRequestClient() as client:
            project.create_sent.set(True)
            # The operation id makes a repeat create nothing more.
            return await client.post(
                "/projects", json=request.model_dump(mode="json"), idempotent=True, read=api_request.json_as(cls)
            )

    @classmethod
    async def from_id(cls, project_id: str) -> Self:
        """The conversation with id ``project_id``, without its properties from a server that can leave them out:
        get_properties() reads them.

        Raises:
            AristotleNotFoundError: If the account can't see such a conversation here.
        """
        async with api_request.AristotleRequestClient() as client, _found(project_id):
            # An older server ignores the parameter and sends the properties, for get_properties() to fall back to.
            params = {"properties": False}
            return await client.get(_path(project_id), params=params, read=api_request.json_as(cls))

    @classmethod
    async def list_projects(
        cls,
        *,
        limit: int,
        page_token: str | None,
        archived: bool,
        status: str | None = None,
        organization: bool = False,
    ) -> ProjectPage | None:
        """The account's conversations, newest first, ``limit`` (1 to 100) to a page, or its archived ones with
        ``archived``, and with ``status`` only those that have it; pass a page's ``next_page_token`` back as
        ``page_token`` for the next. None from a server that offers no conversations. With ``organization``, those of
        every member of the account's organization where it shares projects between its members, and elsewhere the
        account's; a server that predates that scope lists the account's, each without its ``owner``."""
        params = {"limit": limit, "page_token": page_token, "archived": archived, "status": status}
        if organization:
            params["scope"] = "organization"
        async with api_request.AristotleRequestClient() as client:
            try:
                return await client.get("/projects", params=params, read=api_request.json_as(ProjectPage))
            except api_request.AristotleAPIError as e:
                if e.status_code in (403, 404) and not isinstance(e, api_request._IntermediaryError):
                    return None
                raise

    async def refresh(self) -> None:
        """Read the conversation again."""
        refreshed = await self.from_id(str(self.project_id))
        # Copied from __dict__, where pydantic keeps them: once the API marks a field deprecated, a read of its attribute
        # warns.
        for name in type(self).model_fields:
            setattr(self, name, refreshed.__dict__[name])
        # setattr marks every field as set, and model_fields_set must hold only the fields the server sent.
        self.__pydantic_fields_set__ = refreshed.model_fields_set

    async def get_properties(self) -> list[ProjectDatedProperty]:
        """All of the conversation's properties, definitions too, read a page at a time, last created first. A server
        without that route gives those of the conversation's last refresh, in the order of the project's answer.

        Raises:
            AristotleNotFoundError: If the account can't see the conversation here.
        """

        async def read_page(
            client: api_request.AristotleRequestClient, token: str | None
        ) -> tuple[list[ProjectDatedProperty], str | None]:
            # A property's creation time doesn't change, so a property that changes during the read stays on its page.
            params = {"sort": "created", "limit": PROPERTY_PAGE_SIZE, "page_token": token}
            page = await client.get(
                f"{_path(self.project_id)}/properties", params=params, read=api_request.json_as(ProjectPropertyPage)
            )
            return page.properties, page.next_page_token

        async with api_request.AristotleRequestClient() as client:
            try:
                async with _found(self.project_id):
                    first = await read_page(client, None)
            except api_request.AristotleNotFoundError as e:
                # A server without the route knows no `properties` parameter, so it sends the properties with the
                # project. One that sends none has the route, so its 404 is about the project. Read from __dict__, as
                # refresh() does.
                sent: list[ProjectDatedProperty] | None = self.__dict__["properties"]
                if e.status_code == 404 and sent is not None:
                    return sent
                raise
            async with _found(self.project_id):
                properties, _ = await project._search(client, read_page, first=first)
        return properties

    async def get_events(
        self, *, after: int | None = None, before: int | None = None, limit: int = 200, wait: float = 0
    ) -> ConversationEventPage:
        """Up to ``limit`` (1 to 500) of the conversation's events, oldest first: those after index ``after``, the latest
        before index ``before``, or with neither, the latest. With ``after`` and ``wait``, up to 25 seconds, the server
        waits that long for one when there are none yet."""
        params = {"after": after, "before": before, "limit": limit, "wait": min(wait, MAX_EVENT_WAIT_SECONDS)}

        def page(response: httpx.Response) -> ConversationEventPage:
            read = ProjectEventPage.model_validate(response.json())
            # Most events are of kinds this version has no use for, such as a tool call's, and a newer server adds more.
            events = [
                _EVENT_KINDS[kind].model_validate(raw)
                for raw in read.events
                if (kind := str(raw.get("kind"))) in _EVENT_KINDS
            ]
            return ConversationEventPage(events, read.next_after, read.next_before)

        async with api_request.AristotleRequestClient() as client, _found(self.project_id):
            return await client.get(f"{_path(self.project_id)}/events", params=params, read=page)


async def send_message(project_id: str, text: str, archive: Path | None = None, *, moves: bool = False) -> None:
    """Send ``text`` to the conversation ``project_id`` and, if given, the files in the gzipped tar at ``archive``, each
    replacing the project's file at its path. Aristotle reads it at its next step, or starts working again if it had
    stopped, which uses credits. With ``moves``, ``project_id`` is an idle project with tasks, which the message makes a
    conversation once Aristotle has copied its files: it waits up to 10 minutes for the answer, and isn't sent again
    once it may have reached Aristotle, where a second copy would lose the move to the first and be refused.

    Raises:
        LeanProjectError: If the archive is over local_file_utils.MAX_FILE_SIZE_BYTES.
        ArchiveError: If the archive can't be read, before anything is sent.
        AristotleOutcomeUnknownError: With ``moves``, if Aristotle may have taken the message.
    """
    upload_id = None if archive is None else await _upload(archive)
    # Unvalidated, so the server says what it refuses in a message.
    request = ProjectMessageRequest.model_construct(operation_id=uuid.uuid4(), text=text, upload_id=upload_id)
    if moves:
        move_sent.set(True)
        await _command(project_id, "messages", request, idempotent=False, timeout=_MOVE_TIMEOUT)
    else:
        await _command(project_id, "messages", request)


async def answer_question(project_id: str, question_id: str, answer: str) -> None:
    """Answer the question ``question_id`` of the conversation ``project_id``; the server refuses one that has another
    answer with a 409."""
    question_uuid = uuid.UUID(question_id)
    # The same answer again is the same operation, so a retry gives no second answer.
    request = ProjectAnswerRequest.model_construct(operation_id=uuid.uuid5(question_uuid, answer), answer=answer)
    await _command(project_id, f"questions/{question_uuid}/answer", request)


async def interrupt(project_id: str) -> None:
    """Stop Aristotle's work on the conversation ``project_id``, or its prompt paused at a credit check-in; the project
    keeps what it has done, and a message starts it again."""
    await _command(project_id, "interrupt", ProjectInterruptRequest(operation_id=uuid.uuid4()))


def _path(project_id: str | uuid.UUID) -> str:
    return f"/projects/{quote(str(project_id), safe='')}"


async def _command(
    project_id: str,
    path: str,
    request: ProjectMessageRequest | ProjectAnswerRequest | ProjectInterruptRequest,
    *,
    idempotent: bool = True,
    timeout: httpx.Timeout | None = None,
) -> None:
    async with api_request.AristotleRequestClient() as client, _found(project_id):
        # Its operation id makes a repeat do nothing more, except during a move, which send_message sends once.
        await client.post(
            f"{_path(project_id)}/{path}", json=request.model_dump(mode="json"), idempotent=idempotent, timeout=timeout
        )


async def _upload(archive: Path) -> uuid.UUID:
    """Upload the gzipped tar at ``archive``; its upload id."""
    try:
        content = archive.read_bytes()
    except OSError as e:
        raise project.ArchiveError.wrapping(e) from e
    total = len(content)
    if too_large := local_file_utils.upload_too_large(total):
        raise local_file_utils.LeanProjectError(too_large)
    async with api_request.AristotleRequestClient() as client:
        # An upload nobody attaches does nothing, so a repeat is harmless.
        upload = await client.post(
            "/uploads",
            json=CreateUploadRequest(size=total).model_dump(),
            idempotent=True,
            read=api_request.json_as(Upload),
        )
    # The URL is a resumable upload session, so a failed attempt resumes where it stopped. Errors leave the URL out: it
    # lets anyone upload.
    offset = status = 0

    async def pieces(start: int) -> AsyncGenerator[bytes, None]:
        # The write timeout applies to each piece. A slow connection can't send the whole archive within it.
        for at in range(start, total, UPLOAD_PIECE_BYTES):
            yield content[at : at + UPLOAD_PIECE_BYTES]

    async with api_request.new_http_client(timeout=api_request.upload_timeout(total)) as storage:
        for attempt in range(1, api_request.RETRY_ATTEMPTS + 1):
            try:
                sent = await storage.put(
                    upload.upload_url,
                    content=pieces(offset),
                    # Without the length, httpx sends the pieces in chunked transfer encoding.
                    headers={
                        "Content-Range": f"bytes {offset}-{total - 1}/{total}",
                        "Content-Length": str(total - offset),
                    },
                )
                status = sent.status_code
            except httpx.HTTPError:
                # No response came.
                status = 0
            if status in (200, 201):
                return upload.upload_id
            if status not in (0, 308, 408, 429) and status < 500:
                break
            await asyncio.sleep(api_request.RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1))
            # Where the session stands, to send the rest.
            try:
                session = await storage.put(upload.upload_url, headers={"Content-Range": f"bytes */{total}"})
            except httpx.HTTPError:
                continue
            if session.status_code in (200, 201):
                return upload.upload_id
            if session.status_code == 308:
                stored = session.headers.get("Range")
                offset = int(stored.rpartition("-")[2]) + 1 if stored else 0
    raise api_request.AristotleAPIError(
        f"The files couldn't be uploaded{f' (status {status})' if status else ''}. Try again."
    )
