"""What the CLI's commands do with a project Aristotle works on as one conversation, which Project.conversation marks.

It has no tasks, so the commands show its work as one task with the project's id, in the words and the JSON a task
has."""

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import tarfile
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import pydantic

from aristotlelib import local_file_utils, progress_utils
from aristotlelib.agent_task import TERMINAL_STATUSES, AgentTask, TaskStatus, ending_notice, follow_hint
from aristotlelib.api_request import MEMBER_SCOPE, AristotleAPIError
from aristotlelib.aristotle_object import AristotleObject
from aristotlelib.ci import statements
from aristotlelib.cli.api_action import (
    REJECTED_PAGINATION_KEY,
    interrupted_save_hint,
    interrupts_land_at_waits,
    log_next_steps,
    print_json,
    print_questions_pending,
    resume_commands,
    task_exit_code,
)
from aristotlelib.cli.question_flow import pending_footer
from aristotlelib.conversation import (
    MAX_EVENT_WAIT_SECONDS,
    Conversation,
    ConversationEvent,
    ConversationEventPage,
    answer_question,
    as_project,
    interrupt,
    run_status,
    send_message,
)
from aristotlelib.conversation_models import (
    ProjectCreditCheckInEvent,
    ProjectMessageEvent,
    ProjectOutOfCreditsEvent,
    ProjectPropertyEvent,
    ProjectQuestionEvent,
    ProjectRefutation,
    ProjectStatusEvent,
    ProjectSubagentEvent,
)
from aristotlelib.declaration import (
    Declaration,
    DeclarationEvidence,
    DeclarationFailureReason,
    DeclarationSource,
    DeclarationStatus,
    DeclarationType,
)
from aristotlelib.event import Event, EventStatus, EventType
from aristotlelib.exit_codes import EXIT_INFRASTRUCTURE_ERROR, EXIT_QUESTIONS_PENDING
from aristotlelib.project import ArchiveError, Project, ProjectStatus, build_archive, filelist_note
from aristotlelib.question import Question, QuestionClosed
from aristotlelib.results import NO_SUMMARY, PropertySummary, SubmitResult, TaskSnapshot, summarize_properties
from aristotlelib.shell import shell_hint
from aristotlelib.verilog import bundle as verilog_bundle

# How long a cancel waits for Aristotle to stop, in seconds.
_STOP_SECONDS = 20
# How Aristotle ends the summary of a run with tasks that it stopped for decisions only the user can make, `{who}` being
# whoever can make them. `aristotle ci` tells such a run by the heading, and fails the build.
_STOPPED = (
    "## Aristotle stopped before finishing\n\nIt needs decisions only {who} can make, listed in the summary above."
)
_PROPERTY_SOURCES = {"user": DeclarationSource.USER, "agent": DeclarationSource.AGENT}
_PROPERTY_STATUSES = {
    "in_progress": DeclarationStatus.IN_PROGRESS,
    "proved": DeclarationStatus.PROVED,
    "refuted": DeclarationStatus.REFUTED,
    "unresolved": DeclarationStatus.FAILED,
}
_UNRESOLVED_REASONS = {
    "canceled": DeclarationFailureReason.CANCELED,
    "stopped_at_check_in": DeclarationFailureReason.CANCELED,
    "incomplete": DeclarationFailureReason.INCOMPLETE,
    "out_of_budget": DeclarationFailureReason.OUT_OF_BUDGET,
    "system_error": DeclarationFailureReason.SYSTEM_ERROR,
}


class _Task(AgentTask):
    """A project's work as one task, whose id is the project's: IN_PROGRESS while Aristotle works, PAUSED at a credit
    check-in or out of credits, COMPLETE once it stops, COMPLETE_WITH_ERRORS when it stops with work it couldn't finish
    on its own, OUT_OF_BUDGET at the project's usage limit, and FAILED after an error."""

    _project: Conversation = pydantic.PrivateAttr()
    # The ids of the questions Aristotle waits on: those of the latest prompt without an answer, while it works on the
    # prompt or has stopped to wait for them.
    _awaited: frozenset[str] = pydantic.PrivateAttr(default=frozenset())

    @property
    def live(self) -> bool:
        """Whether an answer can still reach Aristotle: while it works, and after it for any question without one, as
        in the web app. An answer makes Aristotle go on with the prompt that asked, which spends credits."""
        return super().live or any(asked.response is None for asked in self._project.questions)

    async def refresh(self) -> None:
        await self._project.refresh()
        fresh, *_ = await _state(self._project, self.read_only)
        self._adopt(fresh)
        self._awaited = fresh._awaited

    async def cancel(self) -> None:
        if self.status == TaskStatus.CANCELED:
            # As a task cancelled twice.
            return
        # A status this version doesn't know may be of work still going, so the server decides.
        if self._project.status in ("idle", "failed"):
            raise AristotleAPIError(
                f"Task {self.agent_task_id} has already finished ({self.status.name}), so it can't be cancelled.", 404
            )
        await interrupt(self.project_id)
        # Set before the wait, which a caller short of time may cut: the stop is on its way.
        self.status, self.out_of_credits_scope = TaskStatus.CANCELED, None
        # Aristotle stops at its next step, and until then the project reads as running, which would refuse a delete
        # that follows the cancel.
        deadline = time.monotonic() + _STOP_SECONDS
        after = self._project.index
        while self._project.status in ("running", "paused") and (left := deadline - time.monotonic()) > 0:
            after = (await self._project.get_events(after=after, wait=left)).next_after
            await self._project.refresh()

    async def get_events(
        self, pagination_key: str | None = None, limit: int = 50, newest_first: bool = True
    ) -> tuple[list[Event], str | None]:
        """A page of the project's events as a task's, less those a task has no kind for, and the key of the next."""
        if newest_first:
            before = None if pagination_key is None else int(pagination_key)
            page = await self._project.get_events(before=before, limit=limit)
            key = page.next_before
        else:
            after = -1 if pagination_key is None else int(pagination_key)
            page = await self._project.get_events(after=after, limit=limit)
            # The server moves the index past each event it sends, and no further once none is left.
            key = None if page.next_after == after else page.next_after
        events = [shown for event in page.events if (shown := _event(self.project_id, event)) is not None]
        return events[::-1] if newest_first else events, None if key is None else str(key)

    async def wait_for_completion(
        self, num_events: int = 3, *, stop_on_questions: bool = False, **shown: Any
    ) -> list[Question]:
        """Wait until Aristotle stops or pauses, or with ``stop_on_questions`` until it asks: the questions it waits
        on, none for a read-only task, whose questions only the project's owner can answer, as a task's wait gives.
        This wait draws nothing and prompts for nothing, whatever ``shown`` asks of a task's wait."""
        after = self._project.index
        stops = stop_on_questions and not self.read_only
        while self._project.status == "running" and not (stops and self._awaited):
            page = await self._project.get_events(after=after, wait=MAX_EVENT_WAIT_SECONDS)
            if _outdates(page, after):
                await self.refresh()
            after = page.next_after
        if self.read_only:
            return []
        _, questions, _ = await _state(self._project)
        return [question for question in questions if question.question_id in self._awaited]


class _Question(Question):
    async def answer(self, answer: str) -> None:
        try:
            await answer_question(self.project_id, self.question_id, answer)
        except AristotleAPIError as e:
            if e.status_code == 409:
                raise QuestionClosed("This question is already closed") from e
            raise
        self.response = answer


async def _state(
    project: Conversation, read_only: bool = False
) -> tuple[_Task, list[Question], dict[str, tuple[datetime, datetime]]]:
    """``project``'s work as a task, its questions, and when each of its properties was first and last stated, as of
    its last refresh and its latest events, as many as one page holds. Each prompt starts the task anew, as a prompt to
    another project starts a new one. The task is ``read_only`` where the project is, and its summary then leaves
    resuming the project, and any decisions Aristotle stopped for, to the project's owner."""
    project_id = str(project.project_id)
    events = (await project.get_events(limit=500)).events
    reply = detail = None
    prompt, prompted_at = project.title, project.created_at
    # A question asked or answered before these events reads as asked at the project's start, and answered at its ask.
    asked: dict[uuid.UUID, datetime] = {}
    answered: dict[uuid.UUID, datetime] = {}
    # The questions asked since the latest prompt and not answered: Aristotle goes on with the prompt once they are,
    # where one left from an earlier prompt holds up nothing.
    # shortcut: one asked before these events doesn't count, read further back if a project waits on one that old.
    awaited: set[uuid.UUID] = set()
    # When each property was first and last stated: the project's start, for one stated before these events.
    stated_at: dict[str, tuple[datetime, datetime]] = {}
    for event in events:
        if isinstance(event, ProjectMessageEvent):
            # The reply to the latest prompt; none while Aristotle works on it. A message of a role this version
            # doesn't know is neither.
            if event.role == "agent":
                reply = event.text
            elif event.role == "user":
                reply = None
                prompt, prompted_at = event.text, event.created_at
                awaited.clear()
        elif isinstance(event, ProjectQuestionEvent):
            unanswered = event.question.response is None
            (asked if unanswered else answered)[event.question.question_id] = event.created_at
            (awaited.add if unanswered else awaited.discard)(event.question.question_id)
        elif isinstance(event, ProjectPropertyEvent):
            stated_at[event.property_id] = (stated_at.get(event.property_id, (event.created_at,))[0], event.created_at)
        elif isinstance(event, ProjectStatusEvent):
            detail = event.detail
    status, summary = run_status(project), reply
    scope = None
    # Whether the server says how the latest prompt ended. One that doesn't leaves it to the events.
    told = "unresolved_reason" in project.model_fields_set
    if project.pause_reason == "out_of_credits":
        scope = project.out_of_credits_scope
        resumed = (
            "the project's owner resumes it, or cancels it" if read_only else "you resume the project, or you cancel it"
        )
        if scope == MEMBER_SCOPE:
            whose = "the project's owner reached their" if read_only else "you reached your"
            summary = (
                f"Aristotle paused because {whose} monthly credit budget. It keeps what it did. Nothing runs until an "
                f"organization admin raises that budget or the month ends in UTC, and {resumed}."
            )
        else:
            summary = (
                "Aristotle paused because your organization ran out of credits. It keeps what it did. Nothing runs "
                f"until the organization has credits and {resumed}."
            )
    elif project.status == "paused":
        check_in = project.credit_check_in
        used = "" if check_in is None else f" after using {check_in.credits_used:,} credits"
        resumed = "the project's owner resumes it or cancels it" if read_only else "you resume the project or cancel it"
        summary = f"Aristotle paused at a credit check-in{used}. Nothing runs until {resumed}."
    elif project.status != "running" and detail is not None:
        summary = detail
        if project.status == "idle" and not told:
            # Only the usage limit stops a project idle with a reason.
            status = TaskStatus.OUT_OF_BUDGET
    elif project.status == "idle" and reply is None and not awaited and not told:
        # Aristotle ends a prompt with a reply, unless it stops to wait for an answer, or a cancel stops it first.
        # shortcut: a cancel with a question open reads as that wait, drop the guess once every server says how a
        # prompt ended.
        status = TaskStatus.CANCELED
    elif status == TaskStatus.COMPLETE_WITH_ERRORS:
        # Aristotle left work it couldn't finish on its own, and its reply says what.
        stopped = _STOPPED.format(who="the project's owner" if read_only else "you")
        summary = f"{reply}\n\n{stopped}" if reply else stopped
    task = _Task(
        project_id=project_id,
        agent_task_id=project_id,
        status=status,
        created_at=prompted_at,
        last_updated_at=events[-1].created_at if events else prompted_at,
        started_at=prompted_at,
        file_name=None,
        description=prompt,
        output_summary=summary,
        read_only=read_only,
        out_of_credits_scope=scope,
    )
    task._project = project
    if status in (TaskStatus.IN_PROGRESS, TaskStatus.COMPLETE, TaskStatus.COMPLETE_WITH_ERRORS):
        # A cancel, an error or a usage limit ends the prompt, whatever it asked.
        task._awaited = frozenset(map(str, awaited))
    questions: list[Question] = []
    for posed in project.questions:
        asked_at = asked.get(posed.question_id, project.created_at)
        answered_at = None if posed.response is None else answered.get(posed.question_id, asked_at)
        question = _Question(
            question_id=str(posed.question_id),
            project_id=project_id,
            agent_task_id=project_id,
            content=posed.content,
            suggestions=posed.suggestions,
            response=posed.response,
            created_at=asked_at,
            updated_at=answered_at or asked_at,
            answered_at=answered_at,
        )
        # Each takes its answer until it has one.
        question._run_live = True
        questions.append(question)
    return task, questions, stated_at


def _evidence(refutation: ProjectRefutation | None) -> DeclarationEvidence:
    """How ``refutation`` shows a property false, by the kinds of evidence its list contains, whatever else it holds:
    UNKNOWN where it holds neither kind this version knows, or the server doesn't say."""
    kinds = [] if refutation is None else refutation.evidence
    counterexample, negation_proved = "counterexample" in kinds, "negation_proved" in kinds
    if counterexample and negation_proved:
        return DeclarationEvidence.BOTH
    if counterexample:
        return DeclarationEvidence.COUNTEREXAMPLE
    if negation_proved:
        return DeclarationEvidence.NEGATION_PROVED
    return DeclarationEvidence.UNKNOWN


async def _declarations(project: Conversation, stated_at: dict[str, tuple[datetime, datetime]]) -> list[Declaration]:
    """``project``'s properties and definitions, in the order of Conversation.get_properties(), each first and last
    stated when ``stated_at`` says, or at the project's start."""
    project_id = str(project.project_id)
    # As as_project() reads how its work stands. A paused run hasn't ended either: its properties aren't final.
    run: Literal["running", "paused"] | None = (
        "running" if project.status == "running" else "paused" if run_status(project) == TaskStatus.PAUSED else None
    )
    declarations = []
    for stated in await project.get_properties():
        spec = next((linked for linked in stated.files if linked.kind == "spec"), None)
        source = next((linked for linked in stated.files if linked.kind == "source"), None)
        disproofs = [linked.file.path for linked in stated.files if linked.kind == "disproof"]
        # A file of another kind, such as a counterexample, shows as an artifact does.
        artifacts = [linked.file.path for linked in stated.files if linked.kind not in ("spec", "source", "disproof")]
        created_at, last_updated = stated_at.get(stated.property_id, (project.created_at, project.created_at))
        refutation = stated.refutation
        # Unvalidated: its description is plain text.
        declaration = Declaration.model_construct(
            project_id=project_id,
            declaration_id=stated.property_id,
            declaration_type=DeclarationType.DEFINITION if stated.status == "definition" else DeclarationType.PROPERTY,
            source=_PROPERTY_SOURCES.get(stated.source or "", DeclarationSource.UNKNOWN),
            # The short label it was stated under, where it has one.
            name=stated.name or stated.description,
            # A definition is in progress forever, as the other projects' are.
            status=_PROPERTY_STATUSES.get(stated.status, DeclarationStatus.IN_PROGRESS),
            failure_reason=_UNRESOLVED_REASONS.get(stated.unresolved_reason or ""),
            evidence=_evidence(refutation) if stated.status == "refuted" else None,
            evidence_message=None if refutation is None else refutation.message,
            filename="" if spec is None else spec.file.path,
            source_file=None if source is None else source.file.path,
            source_anchor=None if source is None else source.anchor,
            description=stated.description,
            artifact_paths=artifacts,
            disproof_paths=disproofs,
            # A definition has no priority, whatever the server sends.
            priority=None if stated.status == "definition" else stated.priority,
            priority_reason=None if stated.status == "definition" else stated.priority_reason,
            created_at=created_at,
            last_updated=last_updated,
        )
        if spec is not None and spec.line_range is not None:
            declaration._lean_lines = (spec.line_range.start_line, spec.line_range.end_line)
        declaration._run = run
        declarations.append(declaration)
    return declarations


async def with_statement(project: Project, declaration: Declaration) -> Declaration:
    """``declaration``, one of ``project``'s, with the lines its public specification cites as its ``lean_code``, as
    the project last published that file, which can lag the property while Aristotle works; as it is where it has its
    Lean text already or cites no lines, or the project has no such file, or the file has no such lines or they aren't
    one whole declaration, as `aristotle ci setup` checks them, since a file that lags can hold other text there; and
    as it is, with a warning that says why, where the file can't be read. Where the project's run was going or paused
    as ``declaration`` was read, a warning says that the file can lag the property, whether its lines show or not, or
    that the download found no such file; otherwise, where the file was read, one says why its lines don't show.
    That reading, not ``project``'s status, says how the run stands: a listed record of a conversation says IDLE.

    A conversation's declarations leave ``lean_code`` empty: each would take a download, and `aristotle ci` reads the
    lines itself, from the files it downloads anyway."""
    lines = declaration._lean_lines
    if declaration.lean_code or lines is None:
        return declaration
    file = declaration.filename
    text = None
    try:
        with tempfile.TemporaryDirectory() as folder:
            async for _, saved in project.save_files([file], folder):
                text = None if saved is None else statements.normalized(saved.read_bytes())
    except UnicodeDecodeError:
        logging.warning(f"WARNING: The statement in {file} couldn't be read: the file isn't UTF-8 text.")
        return declaration
    except (AristotleAPIError, OSError, ValueError) as e:
        # So the property still shows, without its statement, and nobody takes it that it has none.
        logging.warning(f"WARNING: The statement in {file} couldn't be read: {e}")
        return declaration
    code = None if text is None else _declaration_at(text, lines)
    first, last = lines
    if declaration._run is not None:
        working = "Aristotle is still working" if declaration._run == "running" else "Aristotle's run is paused"
        if text is None:
            # Usually the project hasn't published the file yet, but any 404 that isn't an HTML page lands here, a
            # gateway's plain-text one included, so this says what the download saw rather than why.
            logging.warning(f"WARNING: {working}, and the download found no {file}, so no Lean statement shows.")
        elif code is None:
            logging.warning(
                f"WARNING: {working}, and {file} as last published has no whole declaration at lines {first} to "
                f"{last} yet, so no Lean statement shows: the file can lag the property."
            )
        else:
            logging.warning(
                f"WARNING: {working}, so the Lean statement is lines {first} to {last} of {file} as last published, "
                "which can lag the property and may not hold its statement yet."
            )
    elif code is None and text is not None:
        if statements.cited_lines(text, lines) is None:
            logging.warning(f"WARNING: {file} has no lines {first} to {last}, so no Lean statement shows.")
        else:
            logging.warning(
                f"WARNING: Lines {first} to {last} of {file} aren't one whole declaration whose text the file holds "
                "only once, as `aristotle ci setup` checks a statement, so no Lean statement shows."
            )
    return declaration if code is None else declaration.model_copy(update={"lean_code": code})


def _declaration_at(text: str, lines: tuple[int, int]) -> str | None:
    """``lines``, the first and last, 1-based, of ``text``, Lean, where they are one whole declaration, as
    `aristotle ci setup` checks them; else None."""
    code = statements.cited_lines(text, lines)
    declared = None if code is None else statements.declared_at(text, *lines)
    if code is None or declared is None or not statements.whole_declaration(text, code, declared):
        return None
    return code


async def read(project_id: str, read_only: bool = False) -> tuple[AgentTask, list[Question]]:
    """The work of the conversation with id ``project_id`` as a task, ``read_only`` where the project is, and every
    question Aristotle asked, oldest first."""
    task, questions, _ = await _state(await Conversation.from_id(project_id), read_only)
    return task, questions


async def declarations(project_id: str, kind: DeclarationType | None) -> list[Declaration]:
    """The properties or the definitions, or without ``kind`` both, of the conversation with id ``project_id``, last
    created first, or from a server without the route of a conversation's properties, in the order of the project's
    answer."""
    project = await Conversation.from_id(project_id)
    *_, stated_at = await _state(project)
    stated = await _declarations(project, stated_at)
    return [declaration for declaration in stated if kind is None or declaration.declaration_type == kind]


def _outdates(page: ConversationEventPage, after: int) -> bool:
    """Whether ``page``, the events after index ``after``, outdates what a wait holds of the project, which it then
    reads again: the page holds an event that changes how the project stands, or no event of any kind came, as when
    the project stopped without one. Most pages hold only events this version has no use for, such as a tool call's."""
    return page.next_after == after or any(
        isinstance(event, (ProjectQuestionEvent, ProjectCreditCheckInEvent, ProjectOutOfCreditsEvent))
        # The project runs until its last agent stops, and the main agent can stop before its subagents.
        or (isinstance(event, (ProjectStatusEvent, ProjectSubagentEvent)) and event.status != "running")
        for event in page.events
    )


def _event(project_id: str, event: ConversationEvent) -> Event | None:
    """``event`` as a task's event; None for one a task has no kind for."""
    fields: dict[str, Any] = {"explanation": None, "status": EventStatus.COMPLETE}
    if isinstance(event, ProjectMessageEvent) and event.role in ("user", "agent"):
        kind, content = (EventType.MESSAGE if event.role == "user" else EventType.AGENT_FOLLOW_UP), event.text
    elif isinstance(event, ProjectQuestionEvent):
        kind, content = EventType.AGENT_QUESTION, event.question.content
        fields |= {"suggestions": event.question.suggestions, "explanation": event.question.response}
        if event.question.response is None:
            # As a question that still awaits its answer.
            fields["status"] = EventStatus.SENT
    elif isinstance(event, ProjectPropertyEvent):
        stated = event.property or event.previous
        if stated is None:
            return None
        content = f"{stated.description}: {stated.status.replace('_', ' ')}"
        fields["declaration_id"] = event.property_id
        if event.property is None:
            kind = EventType.PROPERTY_REMOVED
        elif event.change == "added":
            kind = EventType.PROPERTY_ADDED
        elif event.previous is not None and event.previous.status != event.property.status:
            kind = EventType.PROPERTY_STATUS_CHANGED
            fields["declaration_status"] = _PROPERTY_STATUSES.get(event.property.status)
        else:
            kind = EventType.PROPERTY_MODIFIED
    elif isinstance(event, ProjectStatusEvent) and event.status in ("idle", "failed"):
        kind, content = (EventType.FINISHED if event.status == "idle" else EventType.ERROR), event.detail or ""
    else:
        return None
    return Event(
        event_id=str(event.index),
        agent_task_id=project_id,
        event_type=kind,
        created_at=event.created_at,
        content=content,
        file_path=None,
        **fields,
    )


async def report(
    parser: argparse.ArgumentParser,
    project: Project,
    args: argparse.Namespace,
    result: type[pydantic.BaseModel],
    *,
    follow: bool,
    save: bool,
    sent: bool = False,
) -> int | None:
    """Say how ``project`` stands, as a ``result`` under --json. With ``follow``, first follow it while Aristotle works:
    until it stops, or with --non-interactive asks a question, which prints the questions and exits 10 at once, unless
    the project is read-only, as someone else's, whose questions only its owner can answer. With ``save``, save its
    files once a wait saw it end. With ``sent``, ``project`` was read before a prompt it took since, so a --json result
    reads its record again. The exit code is a wait's, when one was asked for or the project was followed: 10 too where
    Aristotle paused, or stopped to wait for an answer. Each command it suggests is one the caller can run."""
    # Imported here: both modules import this one.
    from aristotlelib.cli.command.show import ShowAction, log_property_counts

    task, questions, stated_at = await _state(await Conversation.from_id(project.project_id), project.read_only)
    _stand(project, task)
    limit = getattr(args, "limit", None)
    num_events = (3 if task._project.status == "running" else 0) if limit is None else limit
    waits = args.wait or args.non_interactive
    followed = follow and task._project.status == "running"
    stops_for_questions = args.non_interactive and not task.read_only

    def print_result(summary: PropertySummary, events: list[Event], result_path: Path | None) -> None:
        # Each result takes the fields it has.
        fields = {
            "project_id": task.project_id,
            "project": project,
            "task": task,
            "web_url": project.web_url(),
            "events": events,
            "result_path": None if result_path is None else str(result_path),
        }
        print_json(result.model_validate(fields | summary._asdict()))

    download_hint = f"Get the project's files with:\n  aristotle download {task.project_id}"

    def cut_short(files_due: bool, events: list[Event], result_path: Path | None = None) -> None:
        """What an interrupt after the wait leaves: with ``files_due``, as the run ended with files, the command that
        gets them, and with a save that it didn't save them; and under --json the result without its properties. With
        no wait, an interrupt leaves no result, as for a task."""
        if files_due:
            if save:
                logging.warning(interrupted_save_hint(task.project_id, getattr(args, "destination", None)))
            else:
                logging.info(download_hint)
        if args.json and (waits or followed):
            print_result(NO_SUMMARY, events, result_path)

    if followed:
        display = None if args.json else progress_utils.ProgressDisplay()
        recent: list[str] = []
        arrived: list[str] = []
        # What the display showed Aristotle say.
        displayed: set[str] = set()
        drawn = None
        after = task._project.index
        try:
            while True:
                pending = len(task._awaited)
                if display is not None:
                    frame = task._status_lines(project.description)
                    new = ([frame[0]] if task.status != drawn else []) + arrived
                    drawn, arrived = task.status, []
                    footer = [pending_footer(pending, task.project_id, read_only=task.read_only)] if pending else []
                    display.draw(frame + recent + footer, new)
                if task._project.status != "running" or (pending and stops_for_questions):
                    break
                page = await task._project.get_events(after=after, wait=MAX_EVENT_WAIT_SECONDS)
                if num_events:
                    shown = [event for raw in page.events if (event := _event(task.project_id, raw)) is not None]
                    arrived = [str(event) for event in shown]
                    recent = (recent + arrived)[-num_events:]
                    if display is not None:
                        displayed |= {event.content for event in shown}
                if _outdates(page, after):
                    await task._project.refresh()
                    task, questions, stated_at = await _state(task._project, task.read_only)
                    _stand(project, task)
                after = page.next_after
        except (KeyboardInterrupt, asyncio.CancelledError):
            if display is not None:
                display.close()
            logging.info(f"Task {task.agent_task_id} is still running.\n{follow_hint(task.project_id, task.read_only)}")
            if args.json:
                print_result(NO_SUMMARY, [], None)
            raise
        finally:
            if display is not None:
                display.close()

    pending_questions = [question for question in questions if question.question_id in task._awaited]
    if pending_questions and stops_for_questions:
        return print_questions_pending(task, pending_questions, getattr(args, "destination", None))
    if followed or (sent and args.json):
        # Read after the conversation was: Aristotle may have published files while it was followed, and a prompt
        # brings an archived project back. Its work stands as the conversation's latest read has it.
        try:
            await _read_record(project)
        except (KeyboardInterrupt, asyncio.CancelledError):
            # After a wait, the conversation, last read when the run stopped, says whether it has files; with none, as
            # for a task, the files go unnamed.
            files_due = task.status in TERMINAL_STATUSES and not task._awaited and task._project.has_files
            cut_short((waits or followed) and files_due, [])
            raise
        _stand(project, task, archived=False)
    running = task._project.status == "running"
    ended = task.status in TERMINAL_STATUSES and not task._awaited
    # After a failed refresh, the project misses the files the run published. The conversation, refreshed when the run
    # stopped, has them.
    has_files = project.has_files or task._project.has_files

    properties: list[Declaration] | None = None
    unread = True

    async def stated_properties() -> list[Declaration] | None:
        """The project's properties, read once, by the first output that shows them; None, debug-logged, when they
        can't be read, so the command still prints."""
        nonlocal properties, unread
        if unread:
            unread = False
            try:
                stated = await _declarations(task._project, stated_at)
            except Exception as e:
                logging.debug(f"Properties unavailable: {e}")
            else:
                properties = [declared for declared in stated if declared.declaration_type == DeclarationType.PROPERTY]
        return properties

    events: list[Event] = []
    key = getattr(args, "pagination_key", None)
    next_key = None
    if result is TaskSnapshot and (args.json or not followed):
        if key is not None and not num_events:
            parser.error("--pagination-key needs --limit for a finished task, which shows no events without it")
        if num_events:
            try:
                next_key = None if key is None else int(key)
            except ValueError:
                parser.error(REJECTED_PAGINATION_KEY)
            # Most of a page's events are of kinds a task has none for, such as a tool call's, so earlier pages are
            # read until enough are shown.
            try:
                while True:
                    page = await task._project.get_events(before=next_key, limit=500)
                    shown = [event for raw in page.events if (event := _event(task.project_id, raw)) is not None]
                    events = shown + events
                    next_key = page.next_before
                    if len(events) >= num_events or next_key is None:
                        break
            except (KeyboardInterrupt, asyncio.CancelledError):
                # The files are saved after the events.
                cut_short((waits or followed) and ended and has_files, [])
                raise
            if len(events) > num_events:
                events = events[-num_events:]
                # The events before the oldest one shown.
                next_key = int(events[0].event_id)

    if not args.json:
        if not followed and result is TaskSnapshot:
            await task.show(title=project.description)
            for event in events:
                logging.info(event)
        elif followed and not task._awaited:
            if task.output_summary and task.output_summary not in displayed:
                # The display's last frame says where it stands: not why it stopped short, nor a reply that came before
                # the wait began.
                logging.info(task.output_summary)
            if task.status == TaskStatus.COMPLETE:
                logging.info("Task complete!")
        if ended and (followed or result is TaskSnapshot):
            try:
                log_property_counts(await stated_properties())
            except (KeyboardInterrupt, asyncio.CancelledError):
                # The files are saved after the counts, or without a save their download is named after them.
                cut_short((waits or followed) and has_files, events)
                raise
        if running and result is TaskSnapshot:
            logging.info(
                f"The task is still running. Follow it at a terminal with `aristotle show {task.project_id}`, or wait "
                f"for it with `aristotle show {task.project_id} --wait`."
            )
    if pending_questions and task.read_only:
        logging.info(
            "Aristotle is waiting for answers, which only the project's owner can give. See the questions with:\n"
            f"  aristotle questions {task.project_id}"
        )
    elif pending_questions:
        logging.info(f"Aristotle is waiting for answers. Answer with:\n  aristotle questions {task.project_id}")
    elif running and result is not TaskSnapshot and not (result is SubmitResult and args.no_questions):
        # A submit with --no-questions created a project in which Aristotle can't ask.
        logging.info(f"If Aristotle asks anything, answer with:\n  aristotle questions {task.project_id}")
    saved, result_path = True, None
    if (waits or followed) and ended:
        if save:
            # Saved and noted with nothing between them for an interrupt to land on.
            with interrupts_land_at_waits():
                try:
                    saved, result_path = await ShowAction._save_files(
                        task.project_id, getattr(args, "destination", None)
                    )
                except (KeyboardInterrupt, asyncio.CancelledError):
                    cut_short(has_files, events)
                    raise
        elif has_files:
            logging.info(download_hint)
    if args.json:
        try:
            summary = summarize_properties(await stated_properties())
        except (KeyboardInterrupt, asyncio.CancelledError):
            cut_short(False, events, result_path)
            raise
        if not ended:
            # As for a task: the counts stand once it has ended.
            summary = summary._replace(property_counts=None, requested_counts=None)
        print_result(summary, events, result_path)
    if next_key is not None:
        logging.info(f"Pagination key for next page: {next_key}")
    resume = resume_commands(task, None, non_interactive=args.non_interactive, json=args.json)
    if task.status == TaskStatus.PAUSED:
        # Its summary says who can resume it.
        if not task.read_only:
            resumed = shell_hint("Resume it on the same project with", *resume)
            logging.info(f"{resumed}\nCancel it with: aristotle cancel {task.project_id}")
    elif (notice := ending_notice(task.status, task.project_id, task.read_only, resume)) is not None:
        logging.log(logging.ERROR if task.status == TaskStatus.FAILED else logging.INFO, notice)
    elif task.status == TaskStatus.UNKNOWN:
        logging.warning(
            "This version of aristotlelib doesn't know the project's status. A newer aristotlelib may be needed."
        )
    if (waits or followed) and not args.json and not running:
        # shortcut: no folder, so no hint of `aristotle ci setup --from`, which names a conversation's properties by
        # their UUIDs; pass the folder the code came from once it names them otherwise.
        # Only a run that completed is told the command that lists its properties.
        completed = task.status in (TaskStatus.COMPLETE, TaskStatus.COMPLETE_WITH_ERRORS)
        log_next_steps(task, await stated_properties() if completed else None, None)
    if not saved:
        return EXIT_INFRASTRUCTURE_ERROR
    if not (waits or followed):
        return None
    # A wait ends on a project that waits in turn: for an answer, or at a credit check-in. One in a status this version
    # doesn't know may do neither.
    return task_exit_code(task.status) if ended or task.status == TaskStatus.UNKNOWN else EXIT_QUESTIONS_PENDING


def _stand(project: Project, task: _Task, *, archived: bool = True) -> None:
    """Give ``project`` the work ``task`` has, as its conversation was last read, and with ``archived`` its archive."""
    project.status = ProjectStatus.RUNNING if task._project.status == "running" else ProjectStatus.IDLE
    project.latest_run_status = task.status
    if archived:
        project.archived_at = task._project.archived_at


async def _read_record(project: Project) -> None:
    """Read ``project``'s own record again, whose status says nothing of a conversation's work; one that can't be read
    stays as it stands."""
    try:
        # The record alone: Project.refresh() also reads the conversation, where _state reads how its work stands.
        await AristotleObject.refresh(project)
    except AristotleAPIError as e:
        logging.debug(f"Project refresh failed: {e}")


async def send(
    project: Project,
    prompt: str,
    uploads: list[tuple[Path, str]],
    folder: Path | None,
    block: verilog_bundle.Bundle | None,
    *,
    include_ignored: bool,
    moves: bool = False,
) -> None:
    """Send ``prompt`` to ``project``, with the files ``uploads`` names, each under its name, or with ``folder``'s, as
    Project.ask sends them with ``block`` and ``include_ignored``; with ``moves``, as send_message moves a project.

    Raises:
        LeanProjectError, BundleError, ArchiveError: As Project.ask raises them, before anything is sent; ArchiveError
            too for a file of ``uploads`` that can't be read, or a folder or archive for them that can't be made or read,
            which it names as the upload.
    """
    if folder is None and not uploads:
        await send_message(project.project_id, prompt, moves=moves)
        return
    try:
        temporary = tempfile.TemporaryDirectory()
    except OSError as e:
        raise _as_upload(e) from e
    with temporary as temp_dir:
        archive = Path(temp_dir) / "project.tar.gz"
        try:
            if folder is not None:
                local_file_utils.check_lake_manifest_references_local_deps(folder)
                archived = build_archive(folder, archive, block, include_ignored=include_ignored, follow_up=True)
                logging.info(archived.summary())
                if (note := filelist_note(archived, block)) is not None:
                    logging.info(note)
            else:
                with tarfile.open(archive, "w:gz", encoding="utf-8") as tar:
                    for path, name in uploads:
                        with open(path, "rb") as file:
                            tar.addfile(local_file_utils._file_member(name, os.fstat(file.fileno())), file)
        except OSError as e:
            if e.filename is not None and str(e.filename) == str(archive):
                raise _as_upload(e) from e
            if isinstance(e, ArchiveError):
                raise
            raise ArchiveError.wrapping(e) from e
        try:
            await send_message(project.project_id, prompt, archive, moves=moves)
        except ArchiveError as e:
            # Its read of the archive.
            raise _as_upload(e) from e


def _as_upload(error: OSError) -> ArchiveError:
    """An ArchiveError for ``error`` on the folder or archive the CLI makes for an upload, which names the upload, not
    a path the user never gave."""
    return ArchiveError.wrapping(OSError(error.errno, error.strerror) if error.strerror else error)


class ListedPage(NamedTuple):
    """A page of `aristotle list`."""

    projects: list[Project]
    pagination_key: str | None
    yours_only: bool
    """Whether the conversations the organization's page drew on are the account's alone, as from a server that lists
    no other member's."""


async def list_projects(
    pagination_key: str | None,
    limit: int,
    status: list[ProjectStatus] | None,
    archived: bool,
    organization: bool = False,
) -> ListedPage:
    """Project.list_projects' page, the organization's with ``organization``, with the conversations, the
    organization's too, among its other projects by creation date, each list filtered by ``status`` before the page is
    cut. The key of a page that leaves conversations for the next holds both lists' keys; a key of the other projects
    alone stands for itself."""
    yours_only = False

    async def with_tasks(key: str | None, count: int) -> tuple[list[Project], str | None]:
        return await Project.list_projects(
            pagination_key=key, limit=count, status=status, archived=archived, organization=organization
        )

    async def conversations(key: str | None, count: int) -> tuple[list[Project], str | None]:
        nonlocal yours_only
        # The server's list takes one status. RUNNING is one of its own, and IDLE stands for each of its others, so
        # those are told apart here.
        only = "running" if status and set(status) == {ProjectStatus.RUNNING} else None
        found: list[Project] = []
        while len(found) < count:
            # A page as long as what is missing ends at the last one found, so its key is the key past that one.
            page = await Conversation.list_projects(
                limit=count - len(found), page_token=key, archived=archived, status=only, organization=organization
            )
            if page is None:
                return [], None
            # The organization's list names each project's owner. A server that predates it ignores the scope, and
            # lists the account's alone.
            yours_only |= organization and any(summary.owner is None for summary in page.projects)
            listed = [as_project(summary) for summary in page.projects]
            found += [shown for shown in listed if not status or shown.status in status]
            key = page.next_page_token
            if key is None:
                break
        return found, key

    # Each list's key: None at its start, and "" once it has no more.
    keys: list[str | None] = [None, None] if pagination_key is None else [pagination_key, ""]
    if pagination_key is not None:
        with contextlib.suppress(TypeError, ValueError):
            first, second = json.loads(base64.urlsafe_b64decode(pagination_key))
            keys = [first, second]
    lists = (with_tasks, conversations)
    pages = [([], None) if key == "" else await fetch(key, limit) for fetch, key in zip(lists, keys)]
    # By id: a project that both lists hold shows once, as the conversation it is.
    found = {project.project_id: project for projects, _ in pages for project in projects}
    page = sorted(found.values(), key=lambda project: project.created_at, reverse=True)[:limit]
    shown = {project.project_id for project in page}
    for index, (fetch, (listed, next_key)) in enumerate(zip(lists, pages)):
        # By the ids a list gave: a project's own mark doesn't say which list it came from.
        taken = sum(project.project_id in shown for project in listed)
        if taken == len(listed):
            keys[index] = next_key or ""
        elif taken:
            # The key past the ones this page shows.
            keys[index] = (await fetch(keys[index], taken))[1] or ""
    if keys == ["", ""]:
        return ListedPage(page, None, yours_only)
    if keys[1] == "" and keys[0] is not None:
        return ListedPage(page, keys[0], yours_only)
    return ListedPage(page, base64.urlsafe_b64encode(json.dumps(keys).encode()).decode(), yours_only)
