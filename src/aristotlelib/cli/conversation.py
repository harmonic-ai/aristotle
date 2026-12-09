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
from typing import Any

import pydantic

from aristotlelib import local_file_utils, progress_utils
from aristotlelib.agent_task import TERMINAL_STATUSES, AgentTask, TaskStatus, ending_notice, follow_hint
from aristotlelib.api_request import AristotleAPIError
from aristotlelib.cli.api_action import (
    REJECTED_PAGINATION_KEY,
    log_next_steps,
    print_json,
    print_questions_pending,
    refresh_quietly,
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
from aristotlelib.project import Project, ProjectStatus, build_archive, filelist_note
from aristotlelib.question import Question, QuestionClosed
from aristotlelib.results import NO_SUMMARY, PropertySummary, SubmitResult, TaskSnapshot, summarize_properties
from aristotlelib.shell import shell_hint
from aristotlelib.verilog import bundle as verilog_bundle

# How long a cancel waits for Aristotle to stop, in seconds.
_STOP_SECONDS = 20
# How Aristotle ends the summary of a run with tasks that it stopped for decisions only the user can make. `aristotle ci`
# tells such a run by the heading, and fails the build.
_STOPPED = "## Aristotle stopped before finishing\n\nIt needs decisions only you can make, listed in the summary above."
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
        fresh, *_ = await _state(self._project)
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
        self.status = TaskStatus.CANCELED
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
        on. This wait draws nothing and prompts for nothing, whatever ``shown`` asks of a task's wait."""
        after = self._project.index
        while self._project.status == "running" and not (stop_on_questions and self._awaited):
            page = await self._project.get_events(after=after, wait=MAX_EVENT_WAIT_SECONDS)
            if _outdates(page, after):
                await self.refresh()
            after = page.next_after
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


async def _state(project: Conversation) -> tuple[_Task, list[Question], list[Declaration]]:
    """``project``'s work as a task, its questions, and its properties and definitions, as of its last refresh and its
    latest events, as many as one page holds. Each prompt starts the task anew, as a prompt to another project starts
    a new one."""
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
    # Whether the server says how the latest prompt ended. One that doesn't leaves it to the events.
    told = "unresolved_reason" in project.model_fields_set
    if project.pause_reason == "out_of_credits":
        summary = (
            "Aristotle paused because your organization ran out of credits. It keeps what it did. Nothing runs until "
            "the organization has credits and you resume the project, or you cancel it."
        )
    elif project.status == "paused":
        check_in = project.credit_check_in
        used = "" if check_in is None else f" after using {check_in.credits_used:,} credits"
        summary = (
            f"Aristotle paused at a credit check-in{used}. Nothing runs until you resume the project or cancel it."
        )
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
        summary = f"{reply}\n\n{_STOPPED}" if reply else _STOPPED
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
    declarations = []
    for stated in project.properties:
        sources = [linked for linked in stated.files if linked.kind == "source"]
        # A file of another kind, such as a public specification, shows as an artifact does.
        artifacts = [linked.file.path for linked in stated.files if linked.kind != "source"]
        created_at, last_updated = stated_at.get(stated.property_id, (project.created_at, project.created_at))
        # Unvalidated: its description is plain text.
        # shortcut: a refutation's evidence reads as UNKNOWN and its message is dropped, read ``stated.refutation``
        # when the CLI should show how a property was refuted.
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
            evidence=DeclarationEvidence.UNKNOWN if stated.status == "refuted" else None,
            filename=artifacts[0] if artifacts else "",
            source_file=sources[0].file.path if sources else None,
            source_anchor=sources[0].anchor if sources else None,
            description=stated.description,
            artifact_paths=artifacts,
            created_at=created_at,
            last_updated=last_updated,
        )
        spec = next((linked for linked in stated.files if linked.kind == "spec"), None)
        if spec is not None and spec.line_range is not None and spec.file.path == declaration.filename:
            declaration._lean_lines = (spec.line_range.start_line, spec.line_range.end_line)
        declarations.append(declaration)
    return task, questions, declarations


async def read(project_id: str) -> tuple[AgentTask, list[Question]]:
    """The work of the conversation with id ``project_id`` as a task, and every question Aristotle asked, oldest
    first."""
    task, questions, _ = await _state(await Conversation.from_id(project_id))
    return task, questions


async def declarations(project_id: str, kind: DeclarationType | None) -> list[Declaration]:
    """The properties or the definitions, or without ``kind`` both, of the conversation with id ``project_id``."""
    *_, stated = await _state(await Conversation.from_id(project_id))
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
) -> int | None:
    """Say how ``project`` stands, as a ``result`` under --json. With ``follow``, first follow it while Aristotle works:
    until it stops, or with --non-interactive asks a question, which prints the questions and exits 10 at once. With
    ``save``, save its files once a wait saw it end. The exit code is a wait's, when one was asked for or the project
    was followed: 10 too where Aristotle paused, or stopped to wait for an answer."""
    # Imported here: both modules import this one.
    from aristotlelib.cli.command.show import ShowAction, log_property_counts

    task, questions, stated = await _state(await Conversation.from_id(project.project_id))
    limit = getattr(args, "limit", None)
    num_events = (3 if task._project.status == "running" else 0) if limit is None else limit
    waits = args.wait or args.non_interactive
    followed = follow and task._project.status == "running"

    def print_result(summary: PropertySummary, events: list[Event], result_path: Path | None) -> None:
        running = task._project.status == "running"
        project.status, project.latest_run_status = (
            ProjectStatus.RUNNING if running else ProjectStatus.IDLE,
            task.status,
        )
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
                    display.draw(frame + recent + ([pending_footer(pending, task.project_id)] if pending else []), new)
                if task._project.status != "running" or (pending and args.non_interactive):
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
                    task, questions, stated = await _state(task._project)
                after = page.next_after
        except (KeyboardInterrupt, asyncio.CancelledError):
            if display is not None:
                display.close()
            logging.info(f"Task {task.agent_task_id} is still running.\n{follow_hint(task.project_id)}")
            if args.json:
                print_result(NO_SUMMARY, [], None)
            raise
        finally:
            if display is not None:
                display.close()

    pending_questions = [question for question in questions if question.question_id in task._awaited]
    if pending_questions and args.non_interactive:
        return print_questions_pending(task, pending_questions, getattr(args, "destination", None))
    if followed:
        # It may have published files while it was followed.
        await refresh_quietly(project, task)
    running = task._project.status == "running"
    ended = task.status in TERMINAL_STATUSES and not task._awaited

    properties = [declared for declared in stated if declared.declaration_type == DeclarationType.PROPERTY]
    summary = summarize_properties(properties)
    if not ended:
        # As for a task: the counts stand once it has ended.
        summary = summary._replace(property_counts=None, requested_counts=None)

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
            while True:
                page = await task._project.get_events(before=next_key, limit=500)
                events = [shown for raw in page.events if (shown := _event(task.project_id, raw)) is not None] + events
                next_key = page.next_before
                if len(events) >= num_events or next_key is None:
                    break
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
            log_property_counts(properties)
        if running and result is TaskSnapshot:
            logging.info(
                f"The task is still running. Follow it at a terminal with `aristotle show {task.project_id}`, or wait "
                f"for it with `aristotle show {task.project_id} --wait`."
            )
    if pending_questions:
        logging.info(f"Aristotle is waiting for answers. Answer with:\n  aristotle questions {task.project_id}")
    elif running and result is not TaskSnapshot and not (result is SubmitResult and args.no_questions):
        # A submit with --no-questions created a project in which Aristotle can't ask.
        logging.info(f"If Aristotle asks anything, answer with:\n  aristotle questions {task.project_id}")
    saved, result_path = True, None
    if (waits or followed) and ended:
        if save:
            saved, result_path = await ShowAction._save_files(task.project_id, getattr(args, "destination", None))
        elif project.has_files:
            logging.info(f"Get the project's files with:\n  aristotle download {task.project_id}")
    if args.json:
        print_result(summary, events, result_path)
    if next_key is not None:
        logging.info(f"Pagination key for next page: {next_key}")
    resume = resume_commands(task, None, non_interactive=args.non_interactive, json=args.json)
    if task.status == TaskStatus.PAUSED:
        resumed = shell_hint("Resume it on the same project with", *resume)
        logging.info(f"{resumed}\nCancel it with: aristotle cancel {task.project_id}")
    elif (notice := ending_notice(task.status, task.project_id, resume=resume)) is not None:
        logging.log(logging.ERROR if task.status == TaskStatus.FAILED else logging.INFO, notice)
    elif task.status == TaskStatus.UNKNOWN:
        logging.warning(
            "This version of aristotlelib doesn't know the project's status. A newer aristotlelib may be needed."
        )
    if (waits or followed) and not args.json and not running:
        # shortcut: no folder, so no hint of `aristotle ci setup --from`, which names a conversation's properties by
        # their UUIDs; pass the folder the code came from once it names them otherwise.
        log_next_steps(task, properties, None)
    if not saved:
        return EXIT_INFRASTRUCTURE_ERROR
    if not (waits or followed):
        return None
    # A wait ends on a project that waits in turn: for an answer, or at a credit check-in. One in a status this version
    # doesn't know may do neither.
    return task_exit_code(task.status) if ended or task.status == TaskStatus.UNKNOWN else EXIT_QUESTIONS_PENDING


async def send(
    project: Project,
    prompt: str,
    uploads: list[tuple[Path, str]],
    folder: Path | None,
    block: verilog_bundle.Bundle | None,
    *,
    include_ignored: bool,
) -> None:
    """Send ``prompt`` to ``project``, with the files ``uploads`` names, each under its name, or with ``folder``'s, as
    Project.ask sends them with ``block`` and ``include_ignored``.

    Raises:
        LeanProjectError, BundleError, ArchiveError: As Project.ask raises them, before anything is sent.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        archive = Path(temp_dir) / "project.tar.gz"
        if folder is not None:
            local_file_utils.check_lake_manifest_references_local_deps(folder)
            archived = build_archive(folder, archive, block, include_ignored=include_ignored, follow_up=True)
            logging.info(archived.summary())
            if (note := filelist_note(archived, block)) is not None:
                logging.info(note)
        elif uploads:
            with tarfile.open(archive, "w:gz", encoding="utf-8") as tar:
                for path, name in uploads:
                    with open(path, "rb") as file:
                        tar.addfile(local_file_utils._file_member(name, os.fstat(file.fileno())), file)
        await send_message(project.project_id, prompt, archive if folder is not None or uploads else None)


async def list_projects(
    pagination_key: str | None, limit: int, status: list[ProjectStatus] | None, archived: bool
) -> tuple[list[Project], str | None]:
    """Project.list_projects' page, with the account's conversations among its other projects by creation date, each
    list filtered by ``status`` before the page is cut. The key of a page that leaves conversations for the next holds
    both lists' keys; a key of the other projects alone stands for itself."""

    async def with_tasks(key: str | None, count: int) -> tuple[list[Project], str | None]:
        return await Project.list_projects(pagination_key=key, limit=count, status=status, archived=archived)

    async def conversations(key: str | None, count: int) -> tuple[list[Project], str | None]:
        # The server's list takes one status. RUNNING is one of its own, and IDLE stands for each of its others, so
        # those are told apart here.
        only = "running" if status and set(status) == {ProjectStatus.RUNNING} else None
        found: list[Project] = []
        while len(found) < count:
            # A page as long as what is missing ends at the last one found, so its key is the key past that one.
            page = await Conversation.list_projects(
                limit=count - len(found), page_token=key, archived=archived, status=only
            )
            if page is None:
                return [], None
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
        return page, None
    if keys[1] == "" and keys[0] is not None:
        return page, keys[0]
    return page, base64.urlsafe_b64encode(json.dumps(keys).encode()).decode()
