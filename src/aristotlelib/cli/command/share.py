import argparse
import logging
from typing import Literal

from aristotlelib.api_request import AristotleAPIError, _IntermediaryError
from aristotlelib.cli.api_action import PROJECT_REFERENCE_HELP, APIAction, print_json, refused_change
from aristotlelib.exit_codes import EXIT_NOT_FOUND
from aristotlelib.project import Project


async def _set_visibility(args: argparse.Namespace, visibility: Literal["public", "private"]) -> int | None:
    project_id = await Project.resolve_id(args.project)
    try:
        project = await Project.set_visibility_by_id(project_id, visibility)
    except AristotleAPIError as e:
        if e.status_code != 404 or isinstance(e, _IntermediaryError):
            raise
        # A teammate's project says whose it is, as rename and archive do.
        logging.error(await refused_change(project_id, "share" if visibility == "public" else "unshare"))
        return EXIT_NOT_FOUND
    name = f'"{project.description}"' if project.description else f"Project {project.project_id}"
    # What the reply says, not what was asked.
    if project.visibility is None:
        # A server that doesn't say, or a value this version doesn't know: the request went through, so this doesn't
        # fail, but it doesn't claim the change either.
        logging.warning(
            f"Aristotle took the request to make {name} {visibility}, but its answer doesn't say that it is. "
            f"Its page shows whether it is: {project.web_url()}"
        )
    elif project.visibility != visibility:
        # A script that goes on after `aristotle unshare` mustn't take a project Aristotle says is public as private.
        logging.error(f"Aristotle's answer says {name} is {project.visibility}, so it wasn't made {visibility}.")
        return EXIT_NOT_FOUND
    elif visibility == "public":
        logging.info(f"{name} is public. Anyone with this link can view and download it:\n{project.web_url()}")
    else:
        logging.info(f"{name} is private. Only you, and your organization if it shares projects, can open it.")
    if args.json:
        print_json(project)
    return None


class ShareAction(APIAction):
    @property
    def command_name(self) -> str:
        return "share"

    @property
    def description(self) -> str:
        return "Make a project public: anyone with its link can view and download it, and only you can change it."

    @classmethod
    def priority(cls) -> int:
        return 83

    def add_action_arguments(self) -> None:
        self.parser.add_argument("project", type=str, help=f"The project: {PROJECT_REFERENCE_HELP}")
        self.parser.add_argument("--json", action="store_true", help="Print the project as JSON.")

    async def run_action(self, args: argparse.Namespace) -> int | None:
        return await _set_visibility(args, "public")


class UnshareAction(APIAction):
    @property
    def command_name(self) -> str:
        return "unshare"

    @property
    def description(self) -> str:
        return "Make a project private: only you, and members of its organization if it shares projects, can open it."

    @classmethod
    def priority(cls) -> int:
        return 84

    def add_action_arguments(self) -> None:
        self.parser.add_argument("project", type=str, help=f"The project: {PROJECT_REFERENCE_HELP}")
        self.parser.add_argument("--json", action="store_true", help="Print the project as JSON.")

    async def run_action(self, args: argparse.Namespace) -> int | None:
        return await _set_visibility(args, "private")
