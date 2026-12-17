import argparse
import logging

from aristotlelib.api_request import AristotleAPIError, _IntermediaryError
from aristotlelib.cli.api_action import (
    PROJECT_REFERENCE_HELP,
    APIAction,
    print_json,
    read_project_quietly,
    refused_change,
)
from aristotlelib.exit_codes import EXIT_NOT_FOUND
from aristotlelib.project import Project
from aristotlelib.shell import shell_hint


class ArchiveAction(APIAction):
    @property
    def command_name(self) -> str:
        return "archive"

    @property
    def description(self) -> str:
        return "Archive a project, taking it out of `list`."

    @classmethod
    def priority(cls) -> int:
        return 87

    def add_action_arguments(self) -> None:
        self.parser.add_argument("project", type=str, help=f"The project: {PROJECT_REFERENCE_HELP}")
        self.parser.add_argument(
            "--json",
            action="store_true",
            help="Print the archived project as JSON.",
        )

    async def run_action(self, args: argparse.Namespace) -> int | None:
        project_id = await Project.resolve_id(args.project)
        try:
            project = await Project.archive_by_id(project_id)
        except AristotleAPIError as e:
            if isinstance(e, _IntermediaryError):
                raise
            if e.status_code == 404:
                logging.error(await refused_change(project_id, "archive", admins=True))
                return EXIT_NOT_FOUND
            if e.status_code == 409:
                going = f"A run of project {project_id} is still going, so it can't be archived until the run ends"
                # An admin of the organization can archive a member's project, but not stop its run.
                whose = await read_project_quietly(project_id)
                if whose is not None and whose.read_only:
                    logging.error(f"{going}. Only the project's owner can stop it.")
                else:
                    stop = shell_hint("Wait for it to finish, or stop it with", ["aristotle", "cancel", project_id])
                    logging.error(f"{going}.\n{stop}")
                return EXIT_NOT_FOUND
            raise
        logging.info(
            f"Project {project.project_id} archived.\n"
            + shell_hint("Unarchive it with", ["aristotle", "unarchive", project.project_id])
        )
        if args.json:
            print_json(project)
        return None
