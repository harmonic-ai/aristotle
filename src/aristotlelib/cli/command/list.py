import argparse
import logging

from aristotlelib.agent_task import task_status_label
from aristotlelib.api_request import AristotleAPIError
from aristotlelib.cli import conversation
from aristotlelib.cli.api_action import APIAction, print_json, raise_for_pagination_key
from aristotlelib.cli.table import print_table, shown_ids
from aristotlelib.date_utils import format_relative_time
from aristotlelib.project import PROJECT_ID_PREFIX_MIN_LENGTH, Project, ProjectStatus
from aristotlelib.results import ProjectPage


class ListAction(APIAction):
    @property
    def command_name(self) -> str:
        return "list"

    @property
    def description(self) -> str:
        return "List your projects, newest first."

    @classmethod
    def priority(cls) -> int:
        return 50

    def add_action_arguments(self) -> None:
        self.parser.add_argument(
            "--status",
            nargs="+",
            action="extend",
            choices=[s.name for s in ProjectStatus if s != ProjectStatus.UNKNOWN],
            help="Only list projects with these statuses.",
        )
        self.parser.add_argument(
            "--archived",
            action="store_true",
            help="List archived projects instead.",
        )
        self.parser.add_argument(
            "--limit",
            type=int,
            default=10,
            help="How many projects to list, 1 to 100 (default: 10).",
        )
        self.parser.add_argument(
            "--pagination-key",
            type=str,
            help="Pagination key to start from when retrieving projects.",
        )
        self.parser.add_argument(
            "--json",
            action="store_true",
            help="Print the projects as JSON instead of a table.",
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
        status_filter = None
        if args.status:
            try:
                status_filter = [ProjectStatus[s] for s in args.status]
            except ValueError:
                logging.error(f"Invalid statuses: {args.status}")
                return

        try:
            projects, pagination_key = await conversation.list_projects(
                args.pagination_key, args.limit, status_filter, args.archived
            )
        except AristotleAPIError as e:
            raise_for_pagination_key(self.parser, e, args.pagination_key)

        if args.json:
            print_json(ProjectPage(projects=projects, pagination_key=pagination_key))
        elif not projects:
            logging.info("No archived projects found." if args.archived else "No projects found.")
            return
        else:
            # Commands other than unarchive take an archived project only by its full id, and a conversation too.
            self._print_table(projects, args.full_ids or args.archived or any(p.conversation for p in projects))

        if pagination_key:
            logging.info(f"\nPagination key for next page: {pagination_key}")

    @staticmethod
    def _print_table(projects: list[Project], full_ids: bool) -> None:
        ids = [project.project_id for project in projects]
        shown = shown_ids(ids, PROJECT_ID_PREFIX_MIN_LENGTH, full_ids)
        rows = [
            (
                shown_id,
                format_relative_time(project.created_at),
                project.description or "-",
                project.status.name,
                # How the latest run stands or ended, which STATUS, running or idle, doesn't tell.
                task_status_label(project.latest_run_status) if project.latest_run_status else "-",
            )
            for shown_id, project in zip(shown, projects)
        ]
        print_table(("ID", "CREATED", "NAME", "STATUS", "LAST RUN"), rows, cuttable={2})
