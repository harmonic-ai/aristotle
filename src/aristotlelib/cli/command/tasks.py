import argparse
import logging

from aristotlelib.agent_task import AgentTask, task_status_label
from aristotlelib.api_request import AristotleAPIError
from aristotlelib.cli import conversation
from aristotlelib.cli.api_action import (
    PROJECT_REFERENCE_HELP,
    TASK_ID_PREFIX_MIN_LENGTH,
    APIAction,
    print_json,
    project_from_reference,
    raise_for_pagination_key,
)
from aristotlelib.cli.table import cell_text, one_line, print_table, shown_ids
from aristotlelib.date_utils import format_relative_time
from aristotlelib.results import TaskPage

PROMPT_WIDTH = 80
"""The most of a prompt the table shows, at a terminal or piped; `--json` has it whole."""


class TasksAction(APIAction):
    @property
    def command_name(self) -> str:
        return "tasks"

    @property
    def description(self) -> str:
        return "List tasks for a project, newest first."

    @classmethod
    def priority(cls) -> int:
        return 70

    def add_action_arguments(self) -> None:
        self.parser.add_argument(
            "project_id",
            type=str,
            help=f"The project: {PROJECT_REFERENCE_HELP}",
        )
        self.parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="How many tasks to list, 1 to 100 (default: 10).",
        )
        self.parser.add_argument(
            "--pagination-key",
            type=str,
            help="Pagination key to start from when retrieving tasks.",
        )
        self.parser.add_argument(
            "--json",
            action="store_true",
            help="Print the tasks as JSON instead of a table.",
        )
        self.parser.add_argument(
            "--full-ids",
            action="store_true",
            help="Show each id in full.",
        )

    def preflight(self, args: argparse.Namespace) -> int | None:
        if not 1 <= args.limit <= 100:
            self.parser.error("--limit must be between 1 and 100")
        return None

    async def run_action(self, args: argparse.Namespace) -> None:
        project = await project_from_reference(args.project_id)
        if project.conversation:
            # A conversation has no tasks, and shows its work as one.
            task, _ = await conversation.read(project.project_id, project.read_only)
            tasks, pagination_key = [task], None
        else:
            try:
                tasks, pagination_key = await project.get_tasks(
                    pagination_key=args.pagination_key,
                    limit=args.limit,
                )
            except AristotleAPIError as e:
                raise_for_pagination_key(self.parser, e, args.pagination_key)

        if args.json:
            print_json(TaskPage(project_id=project.project_id, tasks=tasks, pagination_key=pagination_key))
        elif not tasks:
            logging.info("No tasks found.")
            return
        else:
            self._print_table(tasks, args.full_ids)

        if pagination_key:
            logging.info(f"\nPagination key for next page: {pagination_key}")

    @staticmethod
    def _print_table(tasks: list[AgentTask], full_ids: bool) -> None:
        ids = [task.agent_task_id for task in tasks]
        shown = shown_ids(ids, TASK_ID_PREFIX_MIN_LENGTH, full_ids)
        rows = [
            (
                shown_id,
                format_relative_time(task.created_at),
                one_line(cell_text(task.description or "-"), PROMPT_WIDTH),
                task_status_label(task.status),
            )
            for shown_id, task in zip(shown, tasks)
        ]
        print_table(("ID", "CREATED", "NAME", "STATUS"), rows, cuttable={2})
