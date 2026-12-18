import argparse
import logging

import pydantic

from aristotlelib import api_request
from aristotlelib.agent_task import task_status_label
from aristotlelib.api_request import AristotleAPIError, _IntermediaryError
from aristotlelib.cli import conversation
from aristotlelib.cli.api_action import APIAction, print_json, raise_for_pagination_key
from aristotlelib.cli.login_flow import ORGANIZATION, PERSONAL_ORGANIZATION_TYPE
from aristotlelib.cli.table import print_table, shown_ids
from aristotlelib.date_utils import format_relative_time
from aristotlelib.exit_codes import EXIT_NOT_FOUND
from aristotlelib.project import PROJECT_ID_PREFIX_MIN_LENGTH, Project, ProjectStatus
from aristotlelib.results import ProjectPage
from aristotlelib.shell import shell_hint


class _Organization(pydantic.BaseModel):
    """The organization the caller's key acts for, as Aristotle describes it."""

    organization_type: int | None = None
    projects_shared: bool | None = None
    """Whether its members can see each other's projects; None from a server that doesn't say."""


async def _organization() -> _Organization:
    async with api_request.AristotleRequestClient() as client:
        return await client.get(ORGANIZATION, read=api_request.json_as(_Organization))


def _unshared(organization: _Organization) -> str:
    """What `list --organization` says, before `aristotle list`, where ``organization`` shares no projects, or Aristotle
    doesn't say whether it does."""
    if organization.projects_shared is None:
        return "Aristotle doesn't say whether your organization shares projects between its members. List your own with"
    if organization.organization_type == PERSONAL_ORGANIZATION_TYPE:
        return "This key is for your personal organization, which has no other members. List your own projects with"
    return "Your organization doesn't share projects between its members, so you can see only your own. List them with"


_YOURS_ONLY = (
    "Aristotle listed only your own conversation projects, those it works on as a single conversation, so other "
    "members' are left out. To read a teammate's, pass its full id, as in the link to it in the web app."
)
"""What `list --organization` says where a server that predates the organization's list of conversations gave only the
account's."""


def _owner(project: Project) -> str:
    return (project.owner or "-") if project.read_only else "you"


# What the PUBLIC column shows for each visibility: None where Aristotle doesn't say.
_PUBLIC_MARKS: dict[str | None, str] = {"public": "yes", "private": "-", None: "?"}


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
            "--organization",
            action="store_true",
            help="List your organization's projects, with their owners.",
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

    async def run_action(self, args: argparse.Namespace) -> int | None:
        status_filter = None
        if args.status:
            try:
                status_filter = [ProjectStatus[s] for s in args.status]
            except ValueError:
                logging.error(f"Invalid statuses: {args.status}")
                return None

        if args.organization:
            archived_flag = ["--archived"] if args.archived else []
            try:
                organization = await _organization()
            except AristotleAPIError as e:
                # A server that predates sharing projects has no such answer.
                if e.status_code != 404 or isinstance(e, _IntermediaryError):
                    raise
                organization = _Organization()
            if not organization.projects_shared:
                logging.error(shell_hint(_unshared(organization), ["aristotle", "list", *archived_flag]))
                return EXIT_NOT_FOUND

        try:
            projects, pagination_key, yours_only = await conversation.list_projects(
                args.pagination_key, args.limit, status_filter, args.archived, args.organization
            )
        except AristotleAPIError as e:
            raise_for_pagination_key(self.parser, e, args.pagination_key)

        if args.json:
            print_json(ProjectPage(projects=projects, pagination_key=pagination_key))
        elif not projects:
            kind = "archived projects" if args.archived else "projects"
            logging.info(f"No {kind} found in your organization." if args.organization else f"No {kind} found.")
        else:
            # Commands take a teammate's project and a conversation only by its full id, and all but unarchive take an
            # archived project so too.
            full_ids = args.full_ids or args.archived or args.organization or any(p.conversation for p in projects)
            self._print_table(projects, full_ids, owners=args.organization)

        if yours_only:
            logging.warning(_YOURS_ONLY)
        if pagination_key:
            logging.info(f"\nPagination key for next page: {pagination_key}")
        return None

    @staticmethod
    def _print_table(projects: list[Project], full_ids: bool, owners: bool) -> None:
        ids = [project.project_id for project in projects]
        shown = shown_ids(ids, PROJECT_ID_PREFIX_MIN_LENGTH, full_ids)
        owner_header = ["OWNER"] if owners else []
        rows = [
            (
                shown_id,
                format_relative_time(project.created_at),
                *([_owner(project)] if owners else []),
                project.description or "-",
                project.status.name,
                # How the latest run stands or ended, which STATUS, running or idle, doesn't tell.
                task_status_label(project.latest_run_status) if project.latest_run_status else "-",
                # Anyone with its link can open it, as `share` makes it. A server that doesn't say gets its own mark, so
                # that a public project there doesn't list as a private one.
                _PUBLIC_MARKS[project.visibility],
            )
            for shown_id, project in zip(shown, projects)
        ]
        # An owner's name may be an email, as long as a project's name.
        cuttable = {2, 3} if owners else {2}
        print_table(("ID", "CREATED", *owner_header, "NAME", "STATUS", "LAST RUN", "PUBLIC"), rows, cuttable=cuttable)
