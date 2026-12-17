"""``aristotle ci`` — check the properties in ``aristotle.toml`` as a build step; and what it shares with ``review``."""

import argparse
import asyncio
import contextlib
import dataclasses
import functools
import logging
import math
import os
import posixpath
import signal
import stat
import sys
import tempfile
import time
from abc import abstractmethod
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from pathlib import Path, PurePath, PurePosixPath
from typing import TypeVar

from aristotlelib import local_file_utils
from aristotlelib.agent_task import TERMINAL_STATUSES, BudgetFailureReason, TaskStatus, billing_wait, follow_hint
from aristotlelib.api_request import AristotleAPIError, ReadOnlyFileBudgetError, set_surface
from aristotlelib.ci import cargo, console, context, github, junit, manifest, naming, results, runner, scope, statements
from aristotlelib.ci.record import RunRecord
from aristotlelib.cli import ci_setup
from aristotlelib.cli.api_action import CI_GUIDE_URL, APIAction, project_from_reference
from aristotlelib.declaration import DeclarationFailureReason, DeclarationStatus
from aristotlelib.exit_codes import (
    EXIT_INFRASTRUCTURE_ERROR,
    EXIT_INTERRUPTED,
    EXIT_RATE_LIMITED,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_FAILED,
)
from aristotlelib.printable import on_one_line
from aristotlelib.project import Project, validate_project_name
from aristotlelib.verilog import bundle as verilog_bundle
from aristotlelib.verilog import filelist
from aristotlelib.verilog.filelist import FilelistError

logger = logging.getLogger("aristotle")

DEFAULT_TIMEOUT_MINUTES = 60
"""A run that exhausts the budget is reported unchecked and fails the build, so the default errs long."""
MAX_TIMEOUT_MINUTES = manifest.MAX_WALL_TIME_SECONDS // 60
DEFAULT_JUNIT_PATH = "aristotle-results.xml"
MIN_RUN_MINUTES = 1
"""A run submitted after waiting for a slot is left a quarter of the budget, and never less than this."""
READ_ONLY_REFUSED = (
    "A lean property's statement goes up in the file Aristotle published it in, committed unchanged: restore the Lean "
    "statements' files, or save them again with `aristotle ci setup --from <project>`."
)
"""Follows Aristotle's refusal of a run whose read-only Lean files include one it didn't publish."""
READ_ONLY_FILES_LISTED = (
    "The run lists each lean property's file, and the files of its folder it imports, as read-only."
)
"""Follows Aristotle's refusal of a run that lists more read-only Lean files than an hour's budget admits."""
READ_ONLY_BUDGET_USED_UP = (
    "Run the step again once the hour is out, or with fewer files listed: the run lists each lean property's file, "
    "and the files of its folder it imports, as read-only."
)
"""Follows Aristotle's refusal of a run once the account's hourly budget of read-only Lean files is used up."""
NOT_RUST_KINDS = frozenset({manifest.Kind.SVA, manifest.Kind.C_FUNCTION_NO_UB})
"""The property kinds that can't be about Rust code, so that a run checking only those needs none of it to build."""
SLOT_WAIT_NOTE = "Waiting for a free slot counts toward --timeout."
"""Said wherever the time budget ends a step: --timeout is the whole step's, a wait for a slot or in the queue
included."""

T = TypeVar("T")


class _Errors(logging.Handler):
    """Keeps each error logged while it is attached."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def env_default(name: str, fallback: str) -> str:
    # CI systems pass an unset input as the empty string, so empty means "not provided".
    return os.environ.get(name) or fallback


def env_type(
    env: str, convert: Callable[[str], T], choices: Iterable[object] | None = None, aliases: Iterable[str] = ()
) -> Callable[[str], T]:
    """An argparse type that also validates ``choices``, since argparse checks neither against a string default;
    ``aliases``, old names ``convert`` still takes, pass too, though the error leaves them out."""
    allowed = [str(c) for c in choices] if choices is not None else None
    hidden = set(aliases)

    def parse(value: str) -> T:
        if allowed is not None and value not in allowed and value not in hidden:
            raise argparse.ArgumentTypeError(f"{value!r} is not one of {', '.join(allowed)} (from the flag or {env})")
        try:
            return convert(value)
        except ValueError as e:
            raise argparse.ArgumentTypeError(f"{value!r} is not valid (from the flag or {env}): {e}") from e

    return parse


def _positive_minutes(value: str) -> float:
    try:
        minutes = float(value)
    except ValueError:
        minutes = math.nan
    if not math.isfinite(minutes) or minutes <= 0 or minutes > MAX_TIMEOUT_MINUTES:
        raise ValueError(f"the timeout must be a positive number of minutes, at most {MAX_TIMEOUT_MINUTES}")
    return minutes


def _project_name(value: str) -> str:
    return naming.validate_length(validate_project_name(value))


class Noted(argparse.Action):
    """Store the value, or ``const`` for a flag (``nargs=0``), and add the dest to the namespace's ``given_options``, in
    the order the options are first given."""

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, self.const if self.nargs == 0 else values)
        setattr(namespace, "given_options", tuple(dict.fromkeys([*getattr(namespace, "given_options", ()), self.dest])))


class ReviewOption(argparse.Action):
    """An `aristotle review` option given to `aristotle ci`: a usage error that says where it belongs, whatever its form."""

    def __call__(self, parser, namespace, values, option_string=None):
        # `--paths` (the Action input's spelling) is named as review's `--path`.
        option = "--path" if option_string == "--paths" else option_string
        parser.error(
            f"{option} is an option of `aristotle review`. `aristotle ci` checks the properties in "
            f"{manifest.MANIFEST_NAME} instead; `aristotle ci setup` writes one."
        )


class AppendOverEnv(argparse.Action):
    """Append, except that the first flag replaces globs from the environment instead of adding to them."""

    def __call__(self, parser, namespace, values, option_string=None):
        current = getattr(namespace, self.dest)
        setattr(namespace, self.dest, [*([] if current is self.default else current or []), values])


def env_paths(name: str) -> list[str] | None:
    """Read newline- or comma-separated globs from an environment variable."""
    raw = os.environ.get(name)
    if not raw:
        return None
    parts = [part.strip() for chunk in raw.splitlines() for part in chunk.split(",")]
    return [part for part in parts if part] or None


def _env_path(name: str) -> Path | None:
    raw = os.environ.get(name)
    return Path(raw) if raw else None


def _folder_argument(value: str) -> str:
    """argparse type for --allow-untracked; rejects the empty string."""
    if not value:
        raise argparse.ArgumentTypeError("names no folder")
    return value


@dataclasses.dataclass(frozen=True)
class AllowedFolder:
    """A folder --allow-untracked names: as given, and where it is, with no link on the way."""

    given: str
    path: str
    kept_out: tuple[tuple[tuple[int, int], str], ...] = ()
    """The identity of each folder of _kept_out(), with what it holds, so that no other path to one passes through."""


def allowed_folders(root: Path, given: Iterable[str]) -> list[AllowedFolder]:
    """The folders ``given`` to --allow-untracked, a relative one from the current directory; ``root`` is the folder the
    step uploads.

    Raises:
        ValueError: one is a path filelist.never_read() refuses, isn't a folder, is reached through a link, or is or
            holds a folder of _kept_out().
    """
    if not (given := list(given)):
        return []
    kept_out = _kept_out(root)
    identities = tuple((identity, why) for kept, why in kept_out if (identity := _identity(str(kept))) is not None)
    folders = []
    for value in given:
        if why := filelist.never_read(value):
            raise ValueError(f"--allow-untracked names {why}.")
        path = os.path.normpath(os.path.abspath(value))
        real = os.path.realpath(path)
        if not os.path.isdir(real):
            state = "is not a folder" if os.path.lexists(path) else "doesn't exist"
            raise ValueError(f"--allow-untracked {value}: {path} {state}.")
        if os.path.normcase(real) != os.path.normcase(path):
            raise ValueError(
                f"--allow-untracked {value}: {path} is reached through a link, to {real}. Name the folder by the path "
                "it leads to instead."
            )
        for kept, why in kept_out:
            if relation := _holds(path, kept):
                raise ValueError(
                    f"--allow-untracked {value} {relation} {why}, so a change could send them. Name the folders that "
                    "hold the generated files, or the shared ones, instead."
                )
        folders.append(AllowedFolder(value, path, identities))
    return folders


def _kept_out(root: Path) -> list[tuple[Path, str]]:
    """The folders that hold files of other steps or tools, credentials among them, under names no rule matches, which
    --allow-untracked can't name, nor one above them, each with what it holds: ``root``, the folder the step uploads,
    context.credential_folders(), the home folder, and the temporary folders."""
    return [
        (root, f"the folder the step uploads, {root}, which may hold files git doesn't track, such as credentials"),
        *(
            (folder, f"{folder}, where the CI system keeps the job's credentials, such as its token or secret files")
            for folder in context.credential_folders()
        ),
        (Path(home := os.path.expanduser("~")), f"the home folder, {home}, where tools keep credentials"),
        *(
            (folder, f"a temporary folder, {folder}, where steps and tools keep files")
            for folder in _temporary_folders()
        ),
    ]


def _temporary_folders() -> list[Path]:
    """The temporary folders that exist: Python's, those TMPDIR, TEMP and TMP name, and, outside Windows, the system's
    own, whichever a job's variables point at."""
    names = [tempfile.gettempdir(), *(os.environ.get(name, "") for name in ("TMPDIR", "TEMP", "TMP"))]
    if os.name != "nt":
        names += ["/tmp", "/var/tmp", "/usr/tmp"]
    folders = dict.fromkeys(os.path.normpath(os.path.abspath(name)) for name in names if name)
    return [Path(folder) for folder in folders if os.path.isdir(folder)]


def _identity(path: str) -> tuple[int, int] | None:
    """The identity of the file or folder at ``path``, links followed; None if it has none or can't be read."""
    try:
        return local_file_utils.file_identity(os.stat(path))
    except OSError:
        return None


def _holds(folder: str, path: Path) -> str | None:
    """``is`` when the folder at ``folder`` is ``path``, ``holds`` when it is a folder above it, by name, as ``path``
    is named or resolved, or by identity, however either is spelled; None otherwise."""
    spelled = os.path.normcase(folder)
    names = {os.path.normcase(os.path.abspath(path)), os.path.normcase(os.path.realpath(path))}
    if spelled in names:
        return "is"
    if any(_is_within(name, spelled) for name in names):
        return "holds"
    real = Path(os.path.realpath(path))
    identity = _identity(folder)
    chain = [_identity(str(p)) for p in (real, *real.parents)]
    if identity is None or identity not in chain:
        return None
    return "is" if chain[0] == identity else "holds"


REVIEW_VARIABLES = ("ARISTOTLE_SCOPE", "ARISTOTLE_PATHS", "ARISTOTLE_BASE_REF", "ARISTOTLE_INSTRUCTIONS")
"""Configuration for ``aristotle review`` that ``aristotle ci`` does not read."""


class VerifyAction(APIAction):
    """Submit the checkout for verification, wait for the verdict, and report each property as a test."""

    docs_url = CI_GUIDE_URL
    default_fail_on = results.FailOn.FAILURE
    timeout_default_help = str(DEFAULT_TIMEOUT_MINUTES)
    on_timeout_help = "Cancel or leave a run cut short (default: cancel)."
    _allowed: tuple[AllowedFolder, ...] = ()
    """The folders --allow-untracked names, as preflight reads them."""

    @abstractmethod
    def add_run_arguments(self) -> None:
        """Add the arguments that say what the run verifies."""

    @staticmethod
    def root(directory: Path | None, build: context.CIContext, holding: str | None = None) -> Path:
        """The folder a run is rooted at: ``directory``, else the checkout the CI system reports; outside CI, from a
        subfolder too, scope.local_root's for ``holding``."""
        if directory:
            return directory.resolve()
        if build.system == context.CISystem.LOCAL:
            return scope.local_root(build.workspace, holding)
        return build.workspace.resolve()

    def add_action_arguments(self) -> None:
        self.add_run_arguments()
        self.parser.add_argument(
            "--timeout",
            action=Noted,
            type=env_type("ARISTOTLE_TIMEOUT", _positive_minutes),
            # None when unset, so that a default from elsewhere can apply.
            default=os.environ.get("ARISTOTLE_TIMEOUT") or None,
            help=f"Time budget in minutes (default: {self.timeout_default_help}).",
        )
        self.parser.add_argument(
            "--on-timeout",
            action=Noted,
            type=env_type("ARISTOTLE_ON_TIMEOUT", str, ["cancel", "leave"]),
            metavar="{cancel,leave}",
            default=env_default("ARISTOTLE_ON_TIMEOUT", "cancel"),
            help=self.on_timeout_help,
        )
        self.parser.add_argument(
            "--fail-on",
            action=Noted,
            type=env_type("ARISTOTLE_FAIL_ON", results.FailOn, list(results.FailOn), results.FAIL_ON_ALIASES),
            metavar="{" + ",".join(map(str, results.FailOn)) + "}",
            default=env_default("ARISTOTLE_FAIL_ON", self.default_fail_on.value),
            help=f"Which results fail the build (default: {self.default_fail_on}).",
        )
        self.parser.add_argument(
            "--junit",
            action=Noted,
            type=Path,
            default=env_default("ARISTOTLE_JUNIT", DEFAULT_JUNIT_PATH),
            help="Where to write the JUnit report.",
        )
        self.parser.add_argument(
            "--no-junit",
            action=Noted,
            nargs=0,
            const=True,
            default=False,
            help="Skip writing the JUnit report.",
        )
        self.parser.add_argument(
            "--directory",
            type=Path,
            default=_env_path("ARISTOTLE_DIRECTORY"),
            help="The repository, or the subproject in it, to check.",
        )
        self.parser.add_argument(
            "--allow-untracked",
            action="append",
            type=_folder_argument,
            default=[],
            metavar="FOLDER",
            help="Let aristotle.f reach untracked files in FOLDER.",
        )
        self.parser.add_argument(
            "--name",
            action=Noted,
            type=env_type("ARISTOTLE_NAME", _project_name),
            default=os.environ.get("ARISTOTLE_NAME") or None,
            help="Name for the project the run creates.",
        )
        self.parser.add_argument(
            "--dry-run",
            action=Noted,
            nargs=0,
            const=True,
            default=False,
            help="Print what would be verified, and submit nothing.",
        )

    def _read_allowed(self, root: Path, args: argparse.Namespace) -> int | None:
        """Read the folders --allow-untracked names, a relative one from the current directory, for ``root``, the folder
        the step uploads; EXIT_USAGE_ERROR, logged, when one can't be taken."""
        try:
            self._allowed = tuple(allowed_folders(root, args.allow_untracked))
        except ValueError as e:
            logger.error(str(e))
            return EXIT_USAGE_ERROR
        return None

    @staticmethod
    def _check_folders(build: context.CIContext, directory: Path | None) -> int | None:
        if problem := _folder_problem(build, directory):
            logger.error(problem)
            return EXIT_USAGE_ERROR
        return None

    def run(self, args: argparse.Namespace) -> int:
        # GitHub names the repository of the action a step runs, and none for a `run:` step.
        set_surface("action" if os.environ.get("GITHUB_ACTION_REPOSITORY") else "ci")
        # A dry run only reads the local repository, so it must work without a key.
        self.local_only = args.dry_run
        self._reported = False
        errors = _Errors()
        # The root logger: the shared command code logs its errors there, and the "aristotle" logger's reach it.
        logging.getLogger().addHandler(errors)
        # CI cancels a job with SIGTERM (after SIGINT on GitHub); as PID 1 in the container, Python would ignore it.
        previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            code = super().run(args)
        except KeyboardInterrupt:
            logger.error("Interrupted before the run finished.")
            code = EXIT_INTERRUPTED
        except BrokenPipeError:
            raise
        except Exception as e:
            # No traceback in the build log; exit on the infrastructure code, not the verification one.
            logger.error(f"Aristotle could not complete the run: {e}")
            logger.debug("Aristotle CI failed", exc_info=True)
            code = EXIT_INFRASTRUCTURE_ERROR
        finally:
            signal.signal(signal.SIGTERM, previous)
            logging.getLogger().removeHandler(errors)
        # The run's report annotates what ended it; without one, only the log would say.
        if code and not self._reported and context.detect_system() == context.CISystem.GITHUB:
            _guarded(
                "the GitHub annotations",
                github.write_error_annotations,
                f"aristotle {self.command_name}",
                errors.messages,
            )
        return code

    def _dry_run(
        self,
        root: Path,
        scope_result: scope.ScopeResult,
        name: str,
        checked: manifest.Manifest | None = None,
        instructions: str | None = None,
        read_only_files: Sequence[str] = (),
        imports: Sequence[str] = (),
    ) -> int:
        """Archive the upload as a run would, to a temporary file, and say what would go up, or why nothing could,
        which files the run would be asked to leave as they are, and which modules they import it would be told the
        upload doesn't hold."""
        with tempfile.TemporaryDirectory() as temp_dir:
            try:
                packaged = runner.package(
                    root,
                    scope_result,
                    Path(temp_dir) / "aristotle-ci.tar.gz",
                    checked,
                    instructions,
                    read_only_files,
                    imports,
                )
            except runner.UnusableUploadError as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            except runner.RunnerError as e:
                logger.error(str(e))
                return EXIT_INFRASTRUCTURE_ERROR
        if scope_result.block is not None:
            logger.info(verilog_bundle.listing(scope_result.block))
        logger.info(f"Dry run: would upload {packaged.summary}.")
        logger.info(f'Dry run: would name the project "{name}".')
        if scope_result.block is not None and (instruction := verilog_bundle.blackbox_instruction(scope_result.block)):
            logger.info(f"Dry run: would ask in the prompt: {instruction}")
        if read_only_files:
            files = ", ".join(read_only_files)
            logger.info(f"Dry run: would ask the run to leave the Lean statements' files as committed: {files}")
        if imports:
            modules = ", ".join(imports)
            logger.info(
                f"Dry run: would tell the run which modules those files import that the upload doesn't hold: {modules}"
            )
        if packaged.record is not None:
            lines = "\n  ".join(packaged.record.lines)
            logger.info(f"Dry run: would end the prompt with the run's record:\n  {lines}")
        return EXIT_SUCCESS

    def _read_block(
        self,
        root: Path,
        scope_result: scope.ScopeResult,
        whole: bool = True,
        allowed: Sequence[AllowedFolder] = (),
    ) -> scope.ScopeResult:
        """With a root ``aristotle.f`` git tracks, ignore rules aside, add the block it describes, logged as submit
        logs it, with each file only a folder of ``allowed`` lets through, and take the files its black boxes leave
        out from the upload, or warn of one git doesn't track: for a run of the ``whole`` checkout, or when Verilog is
        in focus or held back in scope.

        Raises:
            FilelistError: the filelist can't be read.
            verilog_bundle.BundleError: the block can't be uploaded as described, reaches a file git doesn't track
                and no folder of ``allowed`` holds, or a tracked .v, .sv, .vh or .svh file that would go up declares a
                black box beside another design unit.
            scope.ScopeError: git couldn't list the tracked files.
        """
        # From every tracked path: the upload set leaves out what an ignore rule matches, which may be the
        # filelist or every source it names, and the block takes those back.
        tracked = scope.tracked_paths(root)
        canonical = root_filelist(tracked)
        if canonical is None and allowed:
            logger.warning(
                f"--allow-untracked lets through only files a root {verilog_bundle.FILELIST_NAME} reaches, and git "
                f"tracks none in {root}, so it changes nothing."
            )
        held_back_verilog = any(p.suffix.lower() in scope.VERILOG_EXTENSIONS for p in scope_result.held_back_focus)
        if not (whole or scope_result.has_verilog_focus or held_back_verilog):
            return scope_result
        if canonical is None:
            self._warn_untracked_filelist(root, tracked)
            return scope_result
        try:
            is_file = stat.S_ISREG(os.stat(root / canonical).st_mode)
        except PermissionError as e:
            raise FilelistError(f"Can't read {canonical.as_posix()}: {e.strerror or e}") from e
        except OSError:
            is_file = False
        if not is_file:
            raise FilelistError(
                f"{canonical.as_posix()} is tracked, but the checkout has no file there, so the block it describes "
                "can't be read."
            )
        read: dict[Path, AllowedFolder] = {}
        let_through: dict[Path, AllowedFolder] = {}

        def check_filelist(path: Path, real: Path, origin: filelist.Origin) -> None:
            if folder := self._check_filelist(root, tracked, allowed, path, origin):
                read[path] = folder

        def check_file(path: Path, reason: str) -> None:
            if folder := self._check_block_file(root, tracked, allowed, path, reason):
                let_through[path] = folder

        reader = filelist.Reader(
            check=check_filelist,
            no_variables=(
                f"since `aristotle {self.command_name}` expands no environment variable in aristotle.f, so a "
                "change can't send the job's environment"
            ),
        )
        reader.read_file(root / canonical)
        block = verilog_bundle.build(reader.result, root, committed=root / canonical, check=check_file)
        upload_files = scope_result.upload_files
        if block.blackboxes:
            block_paths = {m.archive for m in block.members}
            block.leave_out_unnamed(
                [
                    root / p
                    for p in upload_files
                    if p.suffix.lower() in verilog_bundle.VERILOG_SUFFIXES
                    and p.as_posix() not in block_paths
                    and not local_file_utils.is_secret_path(p, root)
                ],
                "tracked, so it goes up",
            )
            upload_files = [p for p in upload_files if not block.leaves_out(root / p)]
        _check_outside_paths(root, block, {p.as_posix() for p in upload_files})
        logger.info(f"Using the Verilog filelist committed at {canonical.as_posix()}")
        # Files from outside the folder are listed with the folders --allow-untracked names, below.
        notes, warnings = verilog_bundle.report(block, files=False)
        for note in notes:
            logger.info(note)
        for warning in warnings:
            logger.warning(f"WARNING: {warning}")
        members = [(m, let_through[m.path]) for m in block.members if m.path in let_through]
        if lines := _allowed_lines(block, members, list(read.items())):
            logger.info(lines)
        return dataclasses.replace(
            scope_result, block=block, upload_files=upload_files, allowed=frozenset(m.archive for m, _ in members)
        )

    def _warn_untracked_filelist(self, root: Path, tracked: set[str] | None = None) -> None:
        """Warn of a root ``aristotle.f`` in ``root`` that git doesn't track, by ``tracked`` if given, else as git lists
        them, which is neither read nor uploaded; nothing when git can't say."""
        if tracked is None:
            try:
                tracked = scope.tracked_paths(root)
            except scope.ScopeError:
                return
        if root_filelist(tracked) is None and (untracked := verilog_bundle.folder_filelist(root)) is not None:
            logger.warning(
                f"{untracked.name} isn't tracked by git, so `aristotle {self.command_name}` doesn't read it or upload "
                "it. Commit it to use it."
            )

    def _check_block_file(
        self, root: Path, tracked: set[str], allowed: Sequence[AllowedFolder], path: Path, reason: str
    ) -> AllowedFolder | None:
        """Refuses, before it is read, a file the block reaches that isn't tracked by git in ``root``, as ``tracked``
        lists it, unless it resolves into a folder of ``allowed``, through no other path to a folder of _kept_out(),
        which is returned; and one that is in a .git folder, named like a credential, or in /proc, /sys or /dev,
        whatever ``allowed`` says.

        Raises:
            verilog_bundle.BundleError: naming it.
        """
        problem, folder = _block_problem(root, tracked, allowed, path)
        if problem:
            refusal = self._file_refusal(problem, "uploads only files", bool(allowed), _namable(root, path))
            raise verilog_bundle.BundleError(f"{filelist.shown(path)} ({reason}) {refusal}")
        return folder

    def _check_filelist(
        self, root: Path, tracked: set[str], allowed: Sequence[AllowedFolder], path: Path, origin: filelist.Origin
    ) -> AllowedFolder | None:
        """Refuses, before it is read, a filelist as _check_block_file() refuses a file, and returns the folder of
        ``allowed`` it resolves into when only that lets it through.

        Raises:
            FilelistError: naming it.
        """
        problem, folder = _block_problem(root, tracked, allowed, path)
        if problem:
            where = f"{origin}: " if origin.file is not None else ""
            refusal = self._file_refusal(problem, "reads only filelists", bool(allowed), _namable(root, path))
            raise FilelistError(f"{where}{filelist.shown(path)} {refusal}")
        return folder

    def _file_refusal(self, problem: str, does: str, allowed: bool = False, namable: bool = True) -> str:
        """The rest of the message refusing a file with ``problem``, for a step that ``does`` this with what git
        tracks, and, if ``allowed``, with what --allow-untracked lets through; naming the option if ``namable``, when
        a folder it can take could hold the file."""
        if problem == _IN_GIT_FOLDER or problem.endswith(SYSTEM_FOLDERS):
            return f"{problem}, which is never uploaded."
        if problem.endswith("named like a credential"):
            return f"{problem}, and such files are never uploaded. Leave it out of the block."
        if problem.endswith("a folder that holds credentials"):
            return f"{problem}, and such files are never uploaded. Leave it out of the block."
        if problem.endswith((_ESCAPES, _ANOTHER_PATH)):
            return f"{problem}."
        leads = problem.endswith(_LEADS_OUTSIDE)
        if allowed:
            rule = f"no folder --allow-untracked names holds {'what it leads to' if leads else 'it'}"
        else:
            rule = f"`aristotle {self.command_name}` {does} git tracks there"
        if problem == _OUTSIDE:
            advice, option = "Commit the file inside that folder and name it from there", "name a folder that holds it"
        elif leads:
            advice, option = "Commit what the link leads to in its place", "name a folder that holds that"
        else:
            advice, option = "Commit it", "name a folder that holds it"
        ways = f"{advice}, {option} with --allow-untracked" if namable else advice
        return f"{problem}, and {rule}. {ways}, or submit the block with `aristotle submit`."

    async def _verify(
        self,
        args: argparse.Namespace,
        build: context.CIContext,
        root: Path,
        scope_result: scope.ScopeResult,
        budget_minutes: float,
        name: str,
        checked: manifest.Manifest | None = None,
        instructions: str | None = None,
        committed: Mapping[str, str] | None = None,
        imports: Sequence[str] = (),
    ) -> int:
        """Run the checkout through Aristotle and report it: ``checked``'s properties, else whatever the run finds, its
        ``lean`` ones against ``committed``, the text of their files by path, which the run is asked to leave as they
        are, telling it the modules they import that the upload doesn't hold, ``imports``."""
        read_only_files = list(committed or {})
        started = time.monotonic()
        budget = budget_minutes * 60
        deadline = started + budget

        with tempfile.TemporaryDirectory() as temp_dir:
            tarball_path = Path(temp_dir) / "aristotle-ci.tar.gz"
            try:
                project = await runner.submit(
                    root,
                    scope_result,
                    tarball_path,
                    resubmit_by=deadline - max(MIN_RUN_MINUTES * 60, budget / 4),
                    extra_instructions=instructions,
                    manifest=checked,
                    name=name,
                    cancel_on_interrupt=args.on_timeout == "cancel",
                    read_only_files=read_only_files,
                    imports=imports,
                )
            except runner.SlotTimeoutError as e:
                logger.error(str(e))
                logger.info(
                    f"{SLOT_WAIT_NOTE} Cancel a project in progress, raise --timeout, or run CI as a dedicated account "
                    "with its own key."
                )
                return EXIT_RATE_LIMITED
            except runner.UnusableUploadError as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            except runner.RunnerError as e:
                logger.error(str(e))
                return EXIT_INFRASTRUCTURE_ERROR
            except AristotleAPIError as e:
                if read_only_files and isinstance(e, ReadOnlyFileBudgetError):
                    if e.retry_after is None:
                        # No hour admits it, so it is the manifest to change, not a wait.
                        logger.error(f"Aristotle refused the run: {e} {READ_ONLY_FILES_LISTED}")
                        return EXIT_USAGE_ERROR
                    logger.error(f"Aristotle refused the run: {e} {READ_ONLY_BUDGET_USED_UP}")
                    return EXIT_RATE_LIMITED
                if not (read_only_files and runner.refuses_read_only_files(e)):
                    raise
                logger.error(f"Aristotle refused the run: {e} {READ_ONLY_REFUSED}")
                return EXIT_USAGE_ERROR

        logger.info(f"Run submitted: {project.web_url()}")
        if time.monotonic() - started >= 60:
            logger.info(f"{(deadline - time.monotonic()) / 60:.0f} min of the time budget is left for the run.")
        return await self._follow(args, build, root, scope_result, project, started, deadline, checked, committed)

    async def _follow(
        self,
        args: argparse.Namespace,
        build: context.CIContext,
        root: Path,
        scope_result: scope.ScopeResult,
        project: Project,
        started: float,
        deadline: float,
        checked: manifest.Manifest | None = None,
        committed: Mapping[str, str] | None = None,
    ) -> int:
        """Wait for ``project``'s run until ``deadline`` and report it as _verify does, timed from ``started``."""
        try:
            final_status = await runner.wait_for_completion(
                project,
                timeout_seconds=deadline - time.monotonic(),
                cancel_on_timeout=args.on_timeout == "cancel",
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            if args.on_timeout == "leave" and (hint := self._later_hint(project)):
                logger.info(hint.rstrip("\n"))
            raise
        except runner.RunnerError as e:
            logger.error(str(e))
            return EXIT_INFRASTRUCTURE_ERROR

        try:
            declarations = await runner.fetch_declarations(project, checked)
            stopped_summary = (
                await runner.fetch_stopped_summary(project) if final_status == TaskStatus.COMPLETE_WITH_ERRORS else None
            )
            # A run may have published a lean property's file, or one it imports, changed: one that finished, or one
            # that failed or was cancelled with a refutation, the only verdict judged there.
            finished = final_status in (TaskStatus.COMPLETE, TaskStatus.COMPLETE_WITH_ERRORS)
            stopped = final_status in (TaskStatus.FAILED, TaskStatus.CANCELED)
            judged = finished or (stopped and any(results.refuted(d) for d in declarations))
            changed = await runner.changed_files(project, committed) if committed and judged else []
        except (AristotleAPIError, OSError) as e:
            if isinstance(e, AristotleAPIError) and not runner.is_transient(e):
                raise
            reason = e if isinstance(e, AristotleAPIError) else (e.strerror or e)
            logger.error(f"The run finished, but its results could not be fetched: {reason}")
            logger.info(f"See them at {project.web_url()}")
            return EXIT_INFRASTRUCTURE_ERROR
        run_results = results.RunResults.from_declarations(
            declarations,
            duration_seconds=time.monotonic() - started,
            project_url=project.web_url(),
            timed_out=final_status is None,
            never_started=final_status == TaskStatus.QUEUED,
            task_failed=final_status == TaskStatus.FAILED,
            # This job's own cancels (timeout, interrupt) never return CANCELED.
            canceled=final_status == TaskStatus.CANCELED,
            out_of_budget=final_status == TaskStatus.OUT_OF_BUDGET,
            path_prefix=scope_result.prefix,
            requested=checked.properties if checked is not None else None,
            stopped_summary=stopped_summary,
            committed=committed,
            changed_files=changed,
            conversation=project.conversation,
        )
        registered_none = not (
            run_results.properties or run_results.never_started or run_results.cut_short or run_results.stopped_summary
        )
        # The summary usually names a failure's counterexample, and says why a property has no verdict or why a run
        # registered nothing or ran out of budget. A run the time budget cut may still be going: its summary isn't final.
        if not run_results.timed_out and (
            run_results.failed or run_results.without_verdict or run_results.out_of_budget or registered_none
        ):
            # A stopped run's summary is already fetched, without its stop marker.
            summary = stopped_summary
            if summary is None:
                summary, budget_failure_reason = await _fetch_summary(project)
                run_results = dataclasses.replace(run_results, budget_failure_reason=budget_failure_reason)
            if summary != runner.NO_STOPPED_SUMMARY:
                run_results = dataclasses.replace(run_results, run_summary=summary)

        left = None
        if run_results.timed_out and args.on_timeout == "leave":
            state = "is still queued, and starts later" if run_results.never_started else "goes on"
            left = f"The run {state}, as {getattr(args, 'left_by', '--on-timeout leave is set')}."
            run_results = dataclasses.replace(
                run_results, left_note=f"{left} {self._later_hint(project).rstrip()}".rstrip()
            )

        self._report(run_results, args, build, root)
        for message in _statement_failure_errors(run_results):
            logger.error(message)
        if run_results.failed:
            logger.info(
                "The run's files, with any reproducer its summary names, are in its project. Get them with:\n"
                f"  aristotle download {project.project_id}"
            )

        if run_results.task_failed:
            logger.error(
                "The verification run failed due to an internal error. The team at Harmonic has been notified."
            )
        if run_results.canceled:
            logger.error("The verification run was cancelled outside this job before it finished.")
        if run_results.cut_short:
            logger.error(_cut_short_error(run_results, project.web_url()))
        if run_results.never_started:
            logger.error(
                f"Nothing was verified. {results.NEVER_STARTED_REASON} {SLOT_WAIT_NOTE} Raise it, or, if your other "
                "runs in progress held the run up, cancel one you don't need, or run CI as a dedicated account with "
                "its own key."
            )
        elif run_results.nothing_verified:
            logger.error(
                f"No property in the manifest was verified. {_causes_sentence(_likely_causes(run_results))} "
                f"{_summary_pointer(run_results)} {project.web_url()}"
            )
        if run_results.not_registered and not (run_results.cut_short and run_results.nothing_registered):
            logger.warning(_not_registered_warning(run_results))
        if registered_none:
            logger.warning(
                "The run registered no properties, so nothing was verified. --fail-on no-verdict fails a run with no "
                f"properties. {_summary_pointer(run_results)} {project.web_url()}"
            )
        if left is not None:
            logger.info(f"{left}\n{self._later_hint(project)}{follow_hint(project.project_id, project.read_only)}")

        exit_code = run_results.exit_code(args.fail_on)
        if exit_code == EXIT_SUCCESS and args.fail_on == results.FailOn.FAILURE and run_results.from_manifest:
            if run_results.without_verdict:
                logger.warning(_without_verdict_warning(run_results))
        if (
            exit_code == EXIT_VERIFICATION_FAILED
            and args.fail_on == results.FailOn.NO_VERDICT
            and run_results.without_verdict
            and not (run_results.failed or run_results.stopped_summary or run_results.nothing_verified)
        ):
            # The summary line counts a property unresolved or unchecked apart from the ones in progress.
            logger.error(f"{_no_verdict(run_results)} --fail-on no-verdict fails the build on a property without one.")
        if exit_code == EXIT_SUCCESS and (
            run_results.failed
            or run_results.stopped_summary
            or run_results.task_failed
            or run_results.canceled
            or run_results.cut_short
            or run_results.nothing_verified
        ):
            logger.info("--fail-on never is set, so the build is not being failed.")
        return exit_code

    def _later_hint(self, project: Project) -> str:
        """How to report on ``project``'s run in a later command, as a line; empty where there is no way."""
        return ""

    def _report(
        self,
        run_results: results.RunResults,
        args: argparse.Namespace,
        build: context.CIContext,
        root: Path,
    ) -> None:
        """Write every report; any failure but a closed pipe is logged and passed over, so the exit code stands."""
        self._reported = True
        on_github = build.system == context.CISystem.GITHUB
        _guarded("the console report", console.report, run_results, root)
        self._write_junit(run_results, args, build, root)
        if on_github:
            _guarded("the GitHub annotations and job summary", github.report, run_results, root)

    def _write_junit(
        self,
        run_results: results.RunResults,
        args: argparse.Namespace,
        build: context.CIContext,
        root: Path,
    ) -> None:
        if args.no_junit:
            return
        if not _guarded(
            f"the JUnit report to {args.junit}",
            lambda: junit.write(run_results, args.junit, root, _checkout_folders(build, args.directory)),
        ):
            return
        if build.system == context.CISystem.GITHUB:
            _guarded("the junit step output", github.write_output, "junit", str(args.junit))


class CIAction(VerifyAction):
    """Check the properties in the manifest and report each as a test."""

    timeout_default_help = f"manifest, else {DEFAULT_TIMEOUT_MINUTES}"
    # --project leaves the run going by default, so the help names no default.
    on_timeout_help = "Cancel or leave a run cut short."
    _build: context.CIContext
    _root: Path
    _manifest_path: Path
    _manifest: manifest.Manifest
    _project_source = "--project"
    """What named the run to report on: --project, or ARISTOTLE_PROJECT."""

    @property
    def command_name(self) -> str:
        return "ci"

    @property
    def description(self) -> str:
        return f"Check the properties in {manifest.MANIFEST_NAME} and report them to your CI system."

    @classmethod
    def priority(cls) -> int:
        return 15

    def add_run_arguments(self) -> None:
        commands = self.parser.add_subparsers(dest="ci_command", title="commands", metavar="{setup}")
        ci_setup.SetupAction(commands).add_arguments()
        self.parser.add_argument(
            "--manifest",
            type=Path,
            default=_env_path("ARISTOTLE_MANIFEST"),
            help=f"The manifest to check (default: {manifest.MANIFEST_NAME}).",
        )
        self.parser.add_argument(
            "--project",
            action=Noted,
            metavar="PROJECT",
            default=os.environ.get("ARISTOTLE_PROJECT") or None,
            help="Report on a run already started instead of a new one.",
        )
        # Caught here, so that argparse doesn't read the option's value as a command or report it as unrecognized.
        self.parser.add_argument(
            "--scope",
            "--path",
            "--paths",
            "--base-ref",
            "--instructions",
            action=ReviewOption,
            nargs="?",
            default=argparse.SUPPRESS,
            help=argparse.SUPPRESS,
        )

    def preflight(self, args: argparse.Namespace) -> int | None:
        self._build = context.detect()
        searched = not args.directory and not args.manifest and self._build.system == context.CISystem.LOCAL
        logger.info(f"Aristotle CI — {self._build.describe()}")
        if (code := self._check_folders(self._build, args.directory)) is not None:
            return code
        self._root = self.root(args.directory, self._build, None if args.manifest else manifest.MANIFEST_NAME)
        given: tuple[str, ...] = getattr(args, "given_options", ())
        if args.project is not None:
            source = self._project_source = "--project" if "project" in given else "ARISTOTLE_PROJECT"
            if source == "ARISTOTLE_PROJECT":
                # Said, as a variable left set would otherwise report on an old run as if it were this one.
                logger.info(f"Reporting on the run ARISTOTLE_PROJECT names: {args.project}")
            if "dry_run" in given:
                self.parser.error(f"--dry-run starts no run, and {source} reports on a run already started.")
            if "name" in given:
                logger.info(f"--name names the project a new run creates, so {source} ignores it.")
            # Following a run must not end it unless asked to.
            if "on_timeout" not in given and not os.environ.get("ARISTOTLE_ON_TIMEOUT"):
                args.on_timeout = "leave"
                args.left_by = f"{source} leaves it going"
        if ignored := [name for name in REVIEW_VARIABLES if os.environ.get(name)]:
            logger.warning(
                f"{', '.join(ignored)} {'configures' if len(ignored) == 1 else 'configure'} `aristotle review`; "
                f"`aristotle ci` checks the properties in the manifest and ignores "
                f"{'it' if len(ignored) == 1 else 'them'}."
            )

        path = self._manifest_path = args.manifest or self._root / manifest.MANIFEST_NAME
        if problem := _manifest_problem(path, self._root, self._build, args.directory):
            logger.error(problem)
            return EXIT_USAGE_ERROR
        try:
            self._manifest = manifest.load(path)
        except FileNotFoundError:
            if args.manifest:
                logger.error(f"Manifest {path} not found.")
            else:
                try:
                    # Outside a repository, that is the reason, and setup can't help.
                    scope.require_repository(self._root)
                except scope.ScopeError as e:
                    logger.error(str(e))
                    return EXIT_USAGE_ERROR
                logger.error(
                    f"No {manifest.MANIFEST_NAME} found. Write one, or have `aristotle ci setup` propose one: at a "
                    "terminal, or from a finished project with --from <project>."
                )
                start = self._build.workspace.resolve()
                if searched and start != self._root:
                    where = f"in {start} and each folder above it up to {self._root}"
                else:
                    where = f"for {path}"
                logger.info(f"Looked {where}; pass --manifest to read another file.")
            return EXIT_USAGE_ERROR
        except manifest.ManifestError as e:
            logger.error(str(e))
            if e.foreign and not args.manifest:
                logger.info(f"If {path} is not Aristotle's manifest, pass --manifest to read the one that is.")
            return EXIT_USAGE_ERROR

        properties = self._manifest.properties
        logger.info(f"Checking {len(properties)} {'property' if len(properties) == 1 else 'properties'} from {path}:")
        listed = properties[: manifest.MAX_LISTED_PROPERTIES]
        for requested in listed:
            logger.info(f"  {requested.id}  ({requested.kind})")
        if len(properties) > len(listed):
            logger.info(f"  ... and {len(properties) - len(listed):,} more")
        if not_enforced := self._manifest.not_enforced():
            logger.info(f"Accepted but not yet enforced: {', '.join(not_enforced)}.")
        return self._read_allowed(self._root, args)

    async def run_action(self, args: argparse.Namespace) -> int:
        try:
            # A run already started uploads nothing, so there is nothing to warn of leaving out, and its record is
            # compared with a conflicted checkout's as with any other.
            scope_result = scope.resolve_checkout(
                self._root,
                warn=args.project is None,
                allow_empty=tracks_root_filelist(self._root),
                allow_unmerged=args.project is not None,
            )
        except scope.ScopeError as e:
            if args.project is None:
                self._warn_untracked_filelist(self._root)
            logger.error(str(e))
            return EXIT_USAGE_ERROR

        if args.project is not None:
            started = time.monotonic()
            try:
                # The block a fresh run would upload, for the run's record to be checked against; quietly, as nothing
                # goes up.
                with _quietly():
                    scope_result = self._read_block(self._root, scope_result, allowed=self._allowed)
            except (FilelistError, verilog_bundle.BundleError, scope.ScopeError) as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            project = await project_from_reference(args.project)
            try:
                refusal = await _refusal(project, self._root, scope_result, self._manifest, self._project_source)
            except runner.UnusableUploadError as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            except runner.RunnerError as e:
                logger.error(str(e))
                return EXIT_INFRASTRUCTURE_ERROR
            if refusal:
                logger.error(refusal)
                return EXIT_USAGE_ERROR
            try:
                committed = self._statements(self._root, scope_result)
            except (statements.StatementFileError, scope.ScopeError) as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            except OSError as e:
                # Said as the upload's archive says it, with its exit code, as for a file another program holds open
                # on Windows.
                logger.error(local_file_utils.archive_error(e))
                return EXIT_INFRASTRUCTURE_ERROR
            deadline = started + self._budget_minutes(args) * 60
            logger.info(f"Following the run: {project.web_url()}")
            return await self._follow(
                args, self._build, self._root, scope_result, project, started, deadline, self._manifest, committed
            )

        try:
            scope_result = self._read_block(self._root, scope_result, allowed=self._allowed)
        except (FilelistError, verilog_bundle.BundleError, scope.ScopeError) as e:
            logger.error(str(e))
            return EXIT_USAGE_ERROR
        scope.warn_held_back(self._root, scope_result)
        missing = _missing_for_cargo(self._root, scope_result)
        if all(requested.kind in NOT_RUST_KINDS for requested in self._manifest.properties):
            # No verdict of the run's is lost to Rust code that doesn't build.
            if every := missing.every:
                logger.warning(cargo.warning_with_no_rust_property(every))
        else:
            if missing.nested:
                logger.warning(cargo.warning(missing.nested, stopping=bool(missing.top)))
            if missing.top:
                logger.error(cargo.error(missing.top))
                return EXIT_USAGE_ERROR
        try:
            committed = self._statements(self._root, scope_result)
        except (statements.StatementFileError, scope.ScopeError) as e:
            logger.error(str(e))
            return EXIT_USAGE_ERROR
        except OSError as e:
            logger.error(local_file_utils.archive_error(e))
            return EXIT_INFRASTRUCTURE_ERROR
        name = args.name or naming.default_name(
            self._root, self._build, scope_result.prefix, naming.ci_run(self._root, self._manifest_path)
        )
        uploaded = {path.as_posix() for path in scope_result.upload_files} if committed else set()
        imports = statements.unheld_imports(committed, uploaded)

        if args.dry_run:
            return self._dry_run(
                self._root,
                scope_result,
                name,
                checked=self._manifest,
                read_only_files=list(committed),
                imports=imports,
            )

        return await self._verify(
            args,
            self._build,
            self._root,
            scope_result,
            self._budget_minutes(args),
            name,
            checked=self._manifest,
            committed=committed,
            imports=imports,
        )

    def _statements(self, root: Path, scope_result: scope.ScopeResult) -> dict[str, str]:
        """The files the run is to leave as they are, by path, with their committed text, as statements.committed()
        reads it: each ``lean`` property's file under ``root``, from ``scope_result``'s upload, and the files of the
        upload they import, directly or not.

        Raises:
            statements.StatementFileError: one of those files won't go up as committed, as committed() says.
            scope.ScopeError: git couldn't list the tracked files.
            OSError: one couldn't be read otherwise, as committed() says.
        """
        if not statements.lean_properties(self._manifest):
            return {}
        held = [path for path in scope_result.held_back if path.name.endswith(manifest.LEAN_SUFFIX)]
        return statements.committed(
            root,
            self._manifest,
            scope_result.upload_files,
            scope.tracked_paths(root),
            local_file_utils.ignore_rules(root, held) if held else {},
        )

    def _budget_minutes(self, args: argparse.Namespace) -> float:
        """--timeout, else the manifest's check.max_wall_time_seconds, which is logged, else DEFAULT_TIMEOUT_MINUTES."""
        if args.timeout is not None:
            return args.timeout
        if self._manifest.max_wall_time_seconds is not None:
            minutes = self._manifest.max_wall_time_seconds / 60
            logger.info(f"Time budget: {minutes:g} min, from check.max_wall_time_seconds.")
            return minutes
        return DEFAULT_TIMEOUT_MINUTES

    def _later_hint(self, project: Project) -> str:
        if context.in_github_action():
            # The action takes no project input, and passes its step's env on to the CLI.
            return (
                f"Report on it later by setting `ARISTOTLE_PROJECT` to {project.project_id} and re-running this job, if "
                "the step's `env` reads it from a repository variable. Clear the variable once the run is reported.\n"
            )
        return f"Report on it later by running the same command with --project {project.project_id}.\n"


SUMMARY_FETCH_SECONDS = 30
"""Longest fetching the run's summary may take before the reports go out without it."""


@contextlib.contextmanager
def _quietly() -> Generator[None, None, None]:
    """Hold back the CLI's notes and warnings, for work a run logs that --project repeats only to compare."""
    level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(level)


def _missing_for_cargo(root: Path, scope_result: scope.ScopeResult) -> cargo.Missing:
    """What the Rust workspaces in ``scope_result``'s upload from ``root`` need that it lacks, as cargo.missing_paths()
    reads the files the archive would hold: the block's, and the regular files and links scope.uploaded_paths() keeps,
    a link to a block file among them."""
    block = scope_result.block
    members = {m.archive: m.path for m in block.members} if block is not None else {}
    names = [*(posixpath.basename(path) for path in members), *(p.name for p in scope_result.upload_files)]
    if cargo.MANIFEST_NAME not in names:
        return cargo.Missing()
    identities = {identity for path in members.values() if (identity := _identity(str(path))) is not None}
    files = {p.as_posix(): root / p for p in scope.uploaded_paths(root, scope_result.upload_files, identities)}
    return cargo.missing_paths({**files, **members})


def _checkout_record(root: Path, scope_result: scope.ScopeResult, checked: manifest.Manifest) -> RunRecord:
    """The record of a run `aristotle ci` would start from ``root`` as it stands. With a block, of the archive a run
    would upload, quietly: its aristotle.f may be generated, its includes rewritten, and files an ignore rule holds back
    go up, so its upload isn't the checkout's files.

    Raises:
        runner.UnusableUploadError: a file of the block can't be read.
        runner.RunnerError: a file of the block couldn't be archived otherwise.
    """
    if scope_result.block is None:
        return RunRecord.of_checkout(root, scope_result.upload_files, checked)
    with tempfile.TemporaryDirectory() as temp_dir, _quietly():
        tarball_path = Path(temp_dir) / "upload.tar.gz"
        upload = runner.archive(root, scope_result, tarball_path)
        return RunRecord.of_upload(root, tarball_path, upload.uploaded, checked)


async def _refusal(
    project: Project,
    root: Path,
    scope_result: scope.ScopeResult,
    checked: manifest.Manifest,
    source: str = "--project",
) -> str | None:
    """Why ``source``, --project or ARISTOTLE_PROJECT, can't report ``project``'s run as the checkout at ``root``'s, by
    the record its prompt ends with; None when `aristotle ci` started it, and nothing else ran in the project, on the
    files this checkout would upload and the properties ``checked`` lists."""
    fresh = "start a fresh run with plain `aristotle ci`"
    if source == "ARISTOTLE_PROJECT":
        # Plain `aristotle ci` would read the variable again, and refuse the same run.
        fresh = f"unset ARISTOTLE_PROJECT and {fresh}"
    tasks, _ = await project.get_tasks(limit=2)
    if len(tasks) > 1:
        return (
            f"Project {project.project_id} has more than the one run `aristotle ci` starts, such as a follow-up, so its "
            f"results aren't only what that run checked. To check this checkout, {fresh}."
        )
    record = RunRecord.ending(await runner.fetch_prompt(tasks[0]) or "") if tasks else None
    if record is None:
        return (
            f"Project {project.project_id} wasn't started by `aristotle ci`, or was started by an older version that "
            f"doesn't record which files and manifest its run checks. To check this checkout, {fresh}."
        )
    here = _checkout_record(root, scope_result, checked)
    # The record shows `aristotle ci` started the run, so whoever collects it likely started it too; left going, a fresh
    # run would pay for both, and wait on it where an account runs one project at a time. Only the project's owner can
    # stop it.
    going = (
        f" That run hasn't ended: if a fresh run replaces it, stop it first with `aristotle cancel {project.project_id}`."
        if tasks[0].status not in TERMINAL_STATUSES and not project.read_only
        else ""
    )
    if record.files != here.files:
        started, now = (f"commit {commit[:12]}" if commit else "no commit" for commit in (record.commit, here.commit))
        if record.commit == here.commit:
            return (
                f"Project {project.project_id}'s run checks other files than this checkout's, though both are at "
                f"{now}: other uncommitted changes, other files --allow-untracked lets through, another --directory "
                "or --manifest, another folder to run from, or other line-ending or LFS settings can do that. Report "
                f"on that run from the files it started with, or {fresh} to check these.{going}"
            )
        way_on = (
            f"If it started from a clean checkout, check out {started} to report on it; to check this one, {fresh}."
            if record.commit
            else f"To check this checkout, {fresh}."
        )
        return (
            f"Project {project.project_id}'s run checks other files than this checkout's: it started at {started}, and "
            f"this checkout is at {now}. {way_on}{going}"
        )
    if record.manifest != here.manifest:
        return (
            f"{checked.path} doesn't list the properties project {project.project_id}'s run checks: an id, kind, "
            f"statement or assumption differs. Pass the manifest the run was started with, or {fresh}.{going}"
        )
    return None


_IN_GIT_FOLDER = "is inside a .git folder"
_OUTSIDE = "is outside the folder the step uploads"
_LEADS_OUTSIDE = "a link that leads outside the folder the step uploads"
_UNTRACKED = "isn't tracked by git"
_LEADS_UNTRACKED = "leads to a file git doesn't track"
_ESCAPES = "outside every folder --allow-untracked names"
_ANOTHER_PATH = "by another path"

SYSTEM_FOLDERS = ("/proc", "/sys", "/dev")
"""Folders of the system's own state, such as /proc/self/environ, whose files never go up from outside the folder
the step uploads."""


def tracks_root_filelist(root: Path) -> bool:
    """Whether git tracks a root ``aristotle.f`` in ``root``, ignore rules aside: its block brings files an ignore rule
    holds back. False when git can't say, for the scope to report why."""
    try:
        return root_filelist(scope.tracked_paths(root)) is not None
    except scope.ScopeError:
        return False


def root_filelist(tracked: set[str]) -> Path | None:
    """The root ``aristotle.f`` among the ``tracked`` paths, in any case, as spelled; the exact spelling first."""
    names = sorted(
        (t for t in tracked if t.lower() == verilog_bundle.FILELIST_NAME),
        key=lambda t: (t != verilog_bundle.FILELIST_NAME, t),
    )
    return Path(names[0]) if names else None


def _block_problem(
    root: Path, tracked: set[str], allowed: Sequence[AllowedFolder], path: Path
) -> tuple[str | None, AllowedFolder | None]:
    """Why ``path`` can't go up from ``root``, as _tracked_problem() says, unless git's not tracking it there is the
    only reason and it resolves into a folder of ``allowed``, which is then returned instead."""
    problem = _tracked_problem(root, tracked, path)
    if problem is None or not (problem in (_OUTSIDE, _UNTRACKED, _LEADS_UNTRACKED) or problem.endswith(_LEADS_OUTSIDE)):
        return problem, None
    real = os.path.normcase(os.path.realpath(path))
    if folder := next((f for f in allowed if _is_within(real, os.path.normcase(f.path))), None):
        if crossed := _crossing(os.path.realpath(path), folder):
            return f"is in {folder.given}, but {crossed[0]} is {crossed[1]}, {_ANOTHER_PATH}", None
        return None, folder
    named = os.path.normcase(os.path.normpath(os.path.abspath(path)))
    if folder := next((f for f in allowed if _is_within(named, os.path.normcase(f.path))), None):
        return f"is in {folder.given}, but a link leads it to {os.path.realpath(path)}, {_ESCAPES}", None
    return problem, None


def _crossing(real: str, folder: AllowedFolder) -> tuple[str, str] | None:
    """The first folder from the file at ``real``, a resolved path, up to ``folder``, which is by identity a folder of
    _kept_out() reached by another path, such as a bind mount, with what that folder holds; None if none is."""
    top = os.path.normcase(folder.path)
    current = os.path.dirname(real)
    while _is_within(os.path.normcase(current), top):
        identity = _identity(current)
        if why := next((why for kept, why in folder.kept_out if kept == identity), None):
            return current, why
        if os.path.normcase(current) == top:
            break
        current = os.path.dirname(current)
    return None


def _allowed_lines(
    block: verilog_bundle.Bundle,
    members: list[tuple[verilog_bundle.Member, AllowedFolder]],
    filelists: list[tuple[Path, AllowedFolder]],
) -> str:
    """The lines naming each of ``block``'s ``members`` and ``filelists`` read that only --allow-untracked lets through,
    with where each is when that isn't its place in the upload, and the folder that lets it through; empty for none."""
    lines = []
    if members:
        width = max(len(m.archive) for m, _ in members)
        count = f"{len(members)} {'file' if len(members) == 1 else 'files'}"
        lines.append(
            f"Uploading {count} git doesn't track in the folder the step uploads, which --allow-untracked lets through:"
        )
        for member, folder in members:
            moved = block.is_outside(member) or block.is_linked_out(member)
            source = f" <- {os.path.realpath(member.path)}" if moved else ""
            lines.append(f"  {member.archive.ljust(width)}{source}  (--allow-untracked {folder.given})")
    if filelists:
        count = f"{len(filelists)} {'filelist' if len(filelists) == 1 else 'filelists'}"
        lines.append(
            f"Reading {count} git doesn't track in the folder the step uploads, which --allow-untracked lets through:"
        )
        lines += [f"  {filelist.shown(path)}  (--allow-untracked {folder.given})" for path, folder in filelists]
    return "\n".join(lines)


def _system_folder(path: str) -> str | None:
    """The folder of SYSTEM_FOLDERS that ``path``, absolute, after any number of leading slashes, is in; None outside
    them, and on Windows."""
    if os.name == "nt":
        return None
    path = "/" + path.lstrip("/")
    return next((folder for folder in SYSTEM_FOLDERS if _is_within(path, folder)), None)


def _namable(root: Path, path: Path) -> bool:
    """Whether a folder --allow-untracked can take could hold the file ``path`` resolves to: its folder is no folder of
    _kept_out(), nor above one."""
    folder = os.path.dirname(os.path.realpath(path))
    return not any(_holds(folder, kept) for kept, _ in _kept_out(root))


def _check_outside_paths(root: Path, block: verilog_bundle.Bundle, upload: set[str]) -> None:
    """Stops on a file of ``block`` from outside ``root`` that would go up at a path of ``upload``, the folder's files
    that go up, or where it or another of the block's files would need a file to be a folder, as submit does.

    Raises:
        verilog_bundle.BundleError: naming both.
    """
    outside = sorted(m.archive for m in block.members if block.is_outside(m))
    if clash := [path for path in outside if path in upload]:
        raise verilog_bundle.BundleError(
            f"{root} has a file at {clash[0]}, where a file its aristotle.f names from outside it would go up. Rename "
            "that file or its folder."
        )
    names = upload | {m.archive for m in block.members}
    folders: set[str] = set()
    for name in names:
        parent = posixpath.dirname(name)
        while parent and parent not in folders:
            folders.add(parent)
            parent = posixpath.dirname(parent)
    for path in outside:
        if file := next((str(p) for p in PurePosixPath(path).parents if str(p) in names), None):
            overlap = (file, path)
        elif path in folders:
            overlap = (path, min(name for name in names if name.startswith(f"{path}/")))
        else:
            continue
        raise verilog_bundle.BundleError(
            f"{root}'s upload can't hold both {overlap[0]} and {overlap[1]}, which needs {overlap[0]} to be a folder. "
            "Rename one of them or its folder."
        )


def _tracked_problem(root: Path, tracked: set[str], path: Path) -> str | None:
    """Why ``path``, or the file a link at it leads to, can't come from ``root`` in a step that sends only files git
    tracks there, as ``tracked`` lists them; None if it can. A .git folder, in any case, or a git directory under any
    name where it resolves, then a credential, then a folder of SYSTEM_FOLDERS outside ``root`` come first, so no
    advice leads to any, each judged as named and where it leads: below ``root``, or outside it, in full."""
    named, top = os.path.normpath(os.path.abspath(path)), os.path.normpath(os.path.abspath(root))
    real, real_top = os.path.realpath(path), os.path.realpath(root)
    named_in, real_in = _is_within(named, top), _is_within(real, real_top)
    inside = Path(os.path.relpath(named, top)) if named_in else Path(named)
    inside_real = Path(os.path.relpath(real, real_top)) if real_in else Path(real)
    if (
        local_file_utils.in_git_folder(inside)
        or local_file_utils.in_git_folder(inside_real)
        or local_file_utils.in_git_dir(Path(real))
    ):
        return _IN_GIT_FOLDER
    if local_file_utils.is_secret_file(inside):
        return "is named like a credential"
    if local_file_utils.is_in_secret_folder(inside, Path(top) if named_in else None):
        return "is in a folder that holds credentials"
    if local_file_utils.is_secret_file(inside_real):
        return "leads to a file named like a credential"
    if local_file_utils.is_in_secret_folder(inside_real, Path(real_top) if real_in else None):
        return "leads into a folder that holds credentials"
    if not named_in and (system := _system_folder(named)):
        return f"is in {system}"
    if not real_in and (system := _system_folder(real)):
        return f"leads into {system}"
    if not named_in:
        return _OUTSIDE
    if not real_in:
        link = _link_out(top, real_top, inside)
        return (
            f"is {_LEADS_OUTSIDE}"
            if link == Path(named)
            else f"is reached through {filelist.shown(link)}, {_LEADS_OUTSIDE}"
        )
    # By the file the bytes come from: git lists no path through a linked folder.
    if inside_real.as_posix() not in tracked:
        return _UNTRACKED if os.path.normcase(named) == os.path.normcase(real) else _LEADS_UNTRACKED
    return None


def _is_within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def _link_out(top: str, real_top: str, inside: Path) -> Path:
    """The first path from ``top`` along ``inside`` that resolves outside ``real_top``: the link it leaves through."""
    for i in range(1, len(inside.parts) + 1):
        candidate = os.path.join(top, *inside.parts[:i])
        if not _is_within(os.path.realpath(candidate), real_top):
            return Path(candidate)
    return Path(top, inside)


def _folder_problem(build: context.CIContext, directory: Path | None) -> str | None:
    """Why the step can't run: ``directory`` is reached through _checkout_link(), or, in CI, its flag set to ``false``
    included, the current folder resolves outside the workspace; None if neither, with a warning where the workspace
    isn't a folder here."""
    current = os.getcwd()
    if directory is not None and (link := _checkout_link(current, directory)):
        return (
            f"--directory {directory} is reached through {link}, a link in the checkout, which could lead the run out "
            "of it. Remove the link, or pass --directory a path with no link in the checkout."
        )
    if context.detect_system(set_to_false=True) == context.CISystem.LOCAL:
        return None
    real, workspace = os.path.realpath(current), os.path.realpath(build.workspace)
    if _holds(workspace, Path(real)):
        return None
    outside = f"The current folder resolves to {real}, outside the workspace the CI system names, {workspace}"
    if not os.path.isdir(workspace):
        logger.warning(
            f"{outside}. That isn't a folder here, as in a container that mounts the checkout elsewhere, so the "
            "step goes on."
        )
        return None
    return (
        f"{outside}: a link in the checkout may have led the step out of it. Run the step in the workspace, and name "
        "the folder to check with --directory."
    )


def _checkout_link(current: str, directory: Path) -> str | None:
    """The first symbolic link or Windows junction on ``directory``'s way from ``current`` in the checkout ``current`` is
    in, past any mount point, else in the first folder on the way, ``current`` and those above it aside, that holds a
    .git; None if there is none."""
    top = local_file_utils.enclosing_repository(Path(current), across_filesystems=True)
    folder, *names = Path(current, directory).parts
    for name in names:
        if name == os.pardir:
            # As Path.resolve() takes it: as text on Windows, else up from the folder reached so far, links followed.
            folder = os.path.dirname(folder if os.name == "nt" else os.path.realpath(folder))
            continue
        if top is None and os.path.lexists(os.path.join(folder, ".git")) and not _holds(folder, Path(current)):
            top = Path(folder)
        path = os.path.join(folder, name)
        linked = os.path.islink(path) or local_file_utils.is_junction(Path(path))
        if linked and top is not None and _holds(str(top), Path(folder)):
            return path
        folder = path
    return None


class _Checkout:
    """The folders a manifest link may lead into: ``root`` and those of _checkout_folders(), found when first asked
    about, as that runs git, but the file system's root, which never counts, as for the JUnit report."""

    def __init__(self, root: Path, build: context.CIContext, directory: Path | None) -> None:
        self._root, self._build, self._directory = root, build, directory

    @functools.cached_property
    def _folders(self) -> list[Path]:
        folders = [self._root, *_checkout_folders(self._build, self._directory)]
        return [folder for folder in folders if os.path.dirname(real := os.path.realpath(folder)) != real]

    @functools.cached_property
    def _spellings(self) -> list[str]:
        """Each folder's path as given, such as the CI system names its workspace, as resolved, and on Windows as the
        walk spells it through the machine's links."""
        spellings = [os.path.abspath(folder) for folder in self._folders]
        spellings += [os.path.realpath(folder) for folder in self._folders]
        if os.name == "nt":
            # realpath() spells a folder as the disk does, where a junction's target can name it in another case. A
            # spelling that isn't the folder itself, should the walk part from Windows somewhere, is dropped.
            for folder in self._folders:
                walked = _as_walked(os.path.abspath(folder))
                if (identity := _identity(walked)) is not None and identity == _identity(str(folder)):
                    spellings.append(walked)
        return [_by_name(spelled) for spelled in spellings]

    def holds(self, path: str) -> bool:
        """Whether ``path`` is in one of the folders, by name or by identity."""
        return any(_holds(str(folder), Path(path)) for folder in self._folders)

    def contains(self, path: str) -> bool:
        """Whether ``path``, named with no link on the way, is in one of the folders, by name alone."""
        named = _by_name(path)
        return any(_is_within(named, spelled) for spelled in self._spellings)

    def above(self, path: str) -> bool:
        """Whether ``path``, named with no link on the way, is above one of the folders, by name alone, so that looking
        it up says nothing of what is outside them."""
        named = _by_name(path)
        return any(_is_within(spelled, named) for spelled in self._spellings)


def _by_name(path: str) -> str:
    """``path`` as _Checkout compares it by name: on Windows, only its drive's case folds, as a folder there can be
    case-sensitive, as WSL makes its own, where a name in another case is another folder."""
    if os.name != "nt":
        return path
    drive, rest = os.path.splitdrive(path.replace("/", "\\"))
    return drive.upper() + rest


def _as_walked(path: str) -> str:
    """``path``, a full one, as _manifest_problem() spells it on Windows, each link on the way taken as its target
    names it; as given where a name on the way can't be looked up."""
    folder, names = _anchored(Path(path))
    followed = 0
    while names:
        name = names.pop(0)
        if name == os.pardir:
            folder = _parent(folder)
            continue
        candidate = os.path.join(folder, name)
        try:
            linked = local_file_utils.is_link(os.lstat(candidate))
        except OSError:
            return path
        if not linked:
            folder = candidate
            continue
        followed += 1
        if followed > local_file_utils.MAX_LINKS:
            return path
        anchor, parts = _anchored(Path(os.path.normpath(local_file_utils.link_target(candidate))))
        folder = (_volume_root(candidate) if _rooted(anchor) else anchor) or folder
        names[:0] = parts
    return folder


def _parent(folder: str) -> str:
    """The folder a link's .. leads to from ``folder``: on Windows, which takes it from the folder on the volume,
    past the root of a drive that stands for a folder, as a subst drive does, to that folder's parent."""
    parent = os.path.dirname(folder)
    if parent == folder and os.name == "nt":
        parent = os.path.dirname(os.path.realpath(folder))
    return parent


def _anchored(path: PurePath) -> tuple[str, list[str]]:
    """``path``'s anchor, as Python 3.12 takes a \\\\?\\ path's, and the names after it: before 3.12, pathlib makes
    names after a bare \\\\?\\ of a volume's ``Volume{...}``, or of a share's server and share after a ``UNC`` in
    other than upper case, which joined back would be no path."""
    anchor = path.anchor
    names = list(path.parts[1:] if anchor else path.parts)
    if anchor == "\\\\?\\" and names:
        # A share's root holds its server and share too, as \\?\UNC\server\share\ does, in any case.
        size = 3 if names[0].upper() == "UNC" and len(names) >= 3 else 1
        anchor, names = anchor + "".join(f"{name}\\" for name in names[:size]), names[size:]
    return anchor, names


def _rooted(anchor: str) -> bool:
    """Whether a target's ``anchor`` is, on Windows, a root with no drive, as ``\\x``'s."""
    return os.name == "nt" and anchor == "\\"


def _volume_root(link: str) -> str:
    """The root of the volume the link at ``link`` is on, where Windows starts a target rooted with no drive: past a
    drive that stands for a folder, as a subst drive does, the root of that folder's volume."""
    root = _anchored(Path(link))[0]
    return _anchored(Path(os.path.realpath(root)))[0] or root


_WINDOWS_MAX_PATH = 260
"""The length of the shortest path, in UTF-16 code units, that Windows can't look up unless long paths are on."""


def _past_max_path(path: str) -> bool:
    """Whether Windows can't look up ``path``: it is past MAX_PATH, and long paths are off. A \\\\?\\ path, which
    Windows reads as given, has no such limit."""
    if sys.platform != "win32" or path.startswith("\\\\?\\"):
        return False
    if len(path.encode("utf-16-le", "surrogatepass")) // 2 < _WINDOWS_MAX_PATH:
        return False
    return not _long_paths_on()


@functools.cache
def _long_paths_on() -> bool:
    """Whether Windows looks up paths past MAX_PATH for this process; False where it can't say."""
    if sys.platform != "win32":
        return False
    # Here, not at the top: only Windows needs it, and a Python built without _ctypes still runs the CLI elsewhere.
    import ctypes

    try:
        enabled = ctypes.WinDLL("ntdll").RtlAreLongPathsEnabled
    except (AttributeError, OSError):
        return False
    # It returns a BOOLEAN, one byte, and leaves the rest of the register undefined.
    enabled.restype, enabled.argtypes = ctypes.c_ubyte, ()
    return bool(enabled())


_TARGET_END = ""
"""Among the names the walk takes, where a link's target's names end; no name is empty."""


def _manifest_problem(path: Path, root: Path, build: context.CIContext, directory: Path | None) -> str | None:
    """Why the manifest at ``path`` can't be read: following its path one name at a time, each link's target too, as
    the system does, a symbolic link or Windows junction in the checkout leads out of it or nowhere, or a name can't be
    looked up; None otherwise. After such a link, nothing outside the checkout but the folders above it is looked up,
    and a target that is a network path, a device or a drive's current folder never is."""
    checkout = _Checkout(root, build, directory)
    # As the system takes the path: on Windows a .. drops the name before it unfollowed, elsewhere it leaves the folder
    # reached so far.
    whole = Path(os.path.abspath(path)) if os.name == "nt" else Path(os.getcwd(), path)
    folder, own_names = _anchored(whole)
    # Each name to follow, with the link in the checkout whose target names it, if any; after a link's target's names,
    # _TARGET_END and the link.
    names: list[tuple[str, str | None]] = [(name, None) for name in own_names]
    # Each link in the checkout followed, with its target; the last of them; the link the manifest's path ends at; and
    # one whose target ended out of the checkout, until the walk is back in it.
    targets: dict[str, Path] = {}
    last: str | None = None
    own: str | None = None
    escaped: str | None = None
    followed = 0

    def refuse(link: str, leads: str) -> str:
        return _manifest_link_error(path, whole, link, targets[link], leads, link == own)

    def refuse_out(link: str | None, after: str) -> str:
        """The error for a path out of the checkout: through ``link``, else by the manifest's own .. after ``after``."""
        return _manifest_path_error(path, after, targets[after]) if link is None else refuse(link, "out of it")

    while names:
        name, owner = names.pop(0)
        if name == _TARGET_END:
            # ``owner`` is the link whose target's names are all taken, judged by where they end.
            if checkout.holds(folder):
                escaped = None
            elif escaped is None:
                escaped = owner
            continue
        if name == os.pardir:
            folder = _parent(folder)
            continue
        if owner is not None and os.path.splitdrive(name)[0]:
            # Joined, a later name of a target that starts with a drive would put that drive's current folder in place
            # of the folder, which never_read() refuses at a target's start.
            return refuse(owner, "out of it")
        candidate = os.path.join(folder, name)
        more = any(entry != _TARGET_END for entry, _ in names)
        if last is not None:
            # A name in a folder of the checkout is in it too, however the folder is spelled.
            inside = checkout.contains(candidate) or checkout.holds(folder)
            if not (inside or checkout.above(candidate)):
                return refuse_out(escaped or owner, last)
            if inside:
                escaped = None
        if (
            owner is not None
            and os.name == "nt"
            and not filelist.never_read(candidate)
            and filelist.never_read(os.path.abspath(candidate))
        ):
            # Windows takes a device's name, as COM1 or NUL, in a folder of a drive as that device, which looking it up
            # would open, where following the link takes it as a name in the folder. It takes no name so in a network
            # path or a \\?\ one, as the walk is on for a checkout on a share.
            return refuse(owner, "out of it")
        try:
            found = os.lstat(candidate)
        except (FileNotFoundError, NotADirectoryError):
            # Windows says a path past MAX_PATH isn't there while long paths are off, though it follows a link along
            # one; before any link, reading the manifest meets the same limit.
            if followed and _past_max_path(candidate):
                return (
                    f"Cannot look up {candidate} on the way to {path}: Windows looks up no path that long while long "
                    "paths are off."
                )
            found = None
        except OSError as e:
            # As reading the manifest says it, before any link or at the manifest's own name.
            if not followed or (owner is None and not more):
                return f"Cannot read {path}: {e.strerror or e}"
            return f"Cannot look up {candidate} on the way to {path}: {e.strerror or e}"
        linked = found is not None and local_file_utils.is_link(found)
        if found is None or (more and not linked and not stat.S_ISDIR(found.st_mode)):
            # The path ends here, as at a name the system can't find, or a file before more names: reading it says so,
            # unless a link in the checkout led here.
            if owner is None:
                return None
            return refuse(owner, "nowhere" if found is None else "to a file, where the path needs a folder")
        if not linked:
            folder = candidate
            continue
        followed += 1
        target = local_file_utils.link_target(candidate)
        # Windows takes a target's .. as text, from the link's folder.
        followed_to = Path(os.path.normpath(target)) if os.name == "nt" else target
        anchor, parts = _anchored(followed_to)
        if owner is None and not more:
            own = candidate
        judged = checkout.holds(folder)
        if judged:
            owner = last = candidate
            targets[candidate] = target
            # Judged as written and as followed, which can be a drive's current folder, as `sub\..\D:x` is; one from a
            # root that isn't above the checkout by name, as another drive's, is out of it before anything looks there,
            # and so is one from a root with no drive, which starts on the link's volume, as a subst drive can hide.
            if (
                filelist.never_read(str(target))
                or filelist.never_read(str(followed_to))
                or _rooted(anchor)
                or (anchor and not checkout.above(anchor))
            ):
                return refuse(candidate, "out of it")
        elif _rooted(anchor):
            anchor = _volume_root(candidate)
        if followed > local_file_utils.MAX_LINKS:
            return None if owner is None else refuse(owner, "nowhere")
        folder = anchor or folder
        taken = [(part, owner) for part in parts]
        if judged:
            taken.append((_TARGET_END, candidate))
        names[:0] = taken
    if last is not None and not checkout.holds(folder):
        return refuse_out(escaped, last)
    return None


def _manifest_path_error(path: Path, link: str, target: Path) -> str:
    """The error for the manifest at ``path``, which climbs out of the checkout with its own .. after ``link``, a link
    in the checkout to ``target``."""
    return (
        f"After {link}, a link in the checkout to {target}, {path} climbs out of the checkout. Pass --manifest a path "
        "that stays in it."
    )


def _manifest_link_error(path: Path, whole: Path, link: str, target: Path, leads: str, own: bool) -> str:
    """The error for the manifest at ``path``, ``whole`` made absolute, read through ``link``, a link in the checkout
    to ``target`` that leads as ``leads`` says, with what to do: ``own`` when the manifest's own path ends at it."""
    described = f"a link in the checkout to {target}, which leads {leads}"
    named = described if link == str(whole) else f"reached through {link}, {described}"
    if leads != "out of it":
        fix = "Fix the link, or commit the manifest in its place." if own else "Fix the link."
    elif own:
        fix = "Commit the manifest in place of the link, or pass --manifest the path of the file it leads to."
    else:
        fix = "Fix the link, or pass --manifest the manifest's path outside the checkout."
    return f"{path} is {named}. {fix}"


async def _fetch_summary(project: Project) -> tuple[str | None, BudgetFailureReason | None]:
    """The run's summary, and why billing stopped it; both None, with a warning, when they can't be fetched within
    SUMMARY_FETCH_SECONDS."""
    try:
        return await asyncio.wait_for(runner.fetch_summary(project), SUMMARY_FETCH_SECONDS)
    except asyncio.TimeoutError:
        reason = f"no answer in {SUMMARY_FETCH_SECONDS} s"
    except Exception as e:
        # The verdict is settled, so no failure here may change the exit code.
        reason = str(e) or type(e).__name__
        logger.debug("Fetching the run's summary failed", exc_info=True)
    logger.warning(f"Could not fetch the run's summary: {reason}")
    return None, None


def _summary_pointer(run_results: results.RunResults) -> str:
    """Where the run's summary is, before the run's URL: above, when the log printed it."""
    return "Its summary is above; the run is at" if run_results.run_summary else "See the run's summary at"


def _statement_failure_errors(run_results: results.RunResults) -> list[str]:
    """An error naming the ``lean`` properties whose committed statements no longer build, and one naming those for
    which the run registered another statement, each as _names() names them and saying what to do; none where there
    are none."""

    def failing(label: str) -> list[results.PropertyResult]:
        return [p for p in run_results.failed if p.statement_failure and p.statement_failure.label == label]

    errors = []
    if unbuilt := failing(statements.STATEMENT_DOES_NOT_BUILD):
        one = len(unbuilt) == 1
        errors.append(
            f"Aristotle reports that the committed {'statement' if one else 'statements'} of {_names(unbuilt)} no "
            f"longer {'builds' if one else 'build'} against the code, so {'it fails' if one else 'they fail'}. Make "
            f"the code fit {'it' if one else 'them'} again, or replace {'the property' if one else 'the properties'}: "
            "in plain language, or with a statement a new run publishes for the code as it is now, which "
            "`aristotle ci setup` saves."
        )
    if other := failing(statements.NOT_THE_COMMITTED_STATEMENT):
        one = len(other) == 1
        errors.append(
            f"The run didn't keep to the committed {'statement' if one else 'statements'} of {_names(other)}, as "
            f"{'its reason' if one else 'their reasons'} above {'says' if one else 'say'}, so "
            f"{'it fails' if one else 'they fail'}: a lean property passes only on the statement its file holds, "
            "unchanged. The run's summary may say why. Run the step again, and if it happens again, state the "
            f"{'property' if one else 'properties'} in plain language instead."
        )
    return errors


def _cut_short_error(run_results: results.RunResults, url: str) -> str:
    """The error for a run that ran out of budget or time, or that billing stopped: why its results are unchecked, or
    why it has none."""
    if (reason := run_results.budget_failure_reason) is not None:
        again = None if (wait := billing_wait(reason)) is None else f"{wait}, run it again."
        if not run_results.nothing_registered:
            parts = [run_results.unchecked_reason, "None of them counts as proved or refuted.", again]
        else:
            parts = [run_results.unchecked_reason, again, f"{_summary_pointer(run_results)} {url}"]
        return " ".join(part for part in parts if part)
    timed_out = not run_results.out_of_budget
    note = f" {SLOT_WAIT_NOTE}" if timed_out else ""
    if not run_results.nothing_registered:
        advice = f" Raise --timeout.{note}" if timed_out else ""
        return f"{run_results.unchecked_reason} None of them counts as proved or refuted.{advice}"
    see = f"See how far it got at {url}" if timed_out else f"{_summary_pointer(run_results)} {url}"
    advice = f", and raise --timeout if it needs longer.{note}" if timed_out else ""
    return f"{run_results.unchecked_reason} {see}{advice}"


def _no_verdict(run_results: results.RunResults) -> str:
    """Which properties have no verdict, and where Aristotle may say why."""
    without = run_results.without_verdict
    whose = "the manifest's" if run_results.from_manifest else "the run's"
    properties = "property" if run_results.total == 1 else "properties"
    have = "has" if len(without) == 1 else "have"
    why = " Aristotle's summary of the run, above, may say why." if run_results.run_summary else ""
    return f"{len(without)} of {whose} {run_results.total} {properties} {have} no verdict: {_names(without)}.{why}"


def _names(properties: Sequence[results.PropertyResult]) -> str:
    """The names of ``properties``, each kept to one line, up to manifest.MAX_LISTED_PROPERTIES of them, then how many
    more there are."""
    named = ", ".join(on_one_line(p.name) for p in properties[: manifest.MAX_LISTED_PROPERTIES])
    more = len(properties) - manifest.MAX_LISTED_PROPERTIES
    return f"{named}, and {more:,} more" if more > 0 else named


def _without_verdict_warning(run_results: results.RunResults) -> str:
    """Which manifest properties have no verdict in a run whose build passes under --fail-on failure, and how to fail
    it on them."""
    return (
        f"{_no_verdict(run_results)} The build still passes: --fail-on failure doesn't fail it on a property without "
        "a verdict, and --fail-on no-verdict does."
    )


def _not_registered_warning(run_results: results.RunResults) -> str:
    """Which manifest ids the run has no property under, and when it stopped, if it didn't finish."""
    missing = run_results.not_registered
    ids = f"id{'s' if len(missing) > 1 else ''} {_names(missing)}"
    them, they_are = ("them", "they are") if len(missing) > 1 else ("it", "it is")
    if stop := run_results.stop_clause:
        return (
            f"The run had no property under the manifest {ids} when {stop}, so {they_are} reported without a verdict."
        )
    return (
        f"Aristotle registered no property under the manifest {ids}, or withdrew {them}, "
        f"so {they_are} reported without a verdict."
    )


def _likely_causes(run_results: results.RunResults) -> list[str]:
    """Why a manifest run verified nothing, leaving out causes the results rule out."""
    registered = [p.declaration for p in run_results.properties if p.declaration is not None]
    causes: list[str] = []
    if run_results.not_registered:
        causes.append(f"Aristotle registered nothing under {'some of ' if registered else ''}the manifest's ids")
    if any(d.status != DeclarationStatus.FAILED for d in registered):
        causes.append("a property needs a decision only you can make, which its description names")
    if any(d.failure_reason == DeclarationFailureReason.OUT_OF_BUDGET for d in registered):
        causes.append("Aristotle ran out of budget first")
    if any(d.failure_reason == DeclarationFailureReason.PROOF_CHECK_FAILED for d in registered):
        causes.append("a proof Aristotle had no longer checks, so a re-run should re-prove it")
    named = (DeclarationFailureReason.OUT_OF_BUDGET, DeclarationFailureReason.PROOF_CHECK_FAILED)
    if any(d.status == DeclarationStatus.FAILED and d.failure_reason not in named for d in registered):
        causes.append("Aristotle stopped short of a verdict, for the reason the property's result names")
    return causes


def _causes_sentence(causes: list[str]) -> str:
    """``causes`` as a sentence: "Likely cause: a.", "Likely causes: a; or b.", "Likely causes: a; b; or c."."""
    if len(causes) == 1:
        return f"Likely cause: {causes[0]}."
    return f"Likely causes: {'; '.join(causes[:-1])}; or {causes[-1]}."


def _checkout_folders(build: context.CIContext, directory: Path | None) -> list[Path]:
    """The folders besides the one a run checks that a checkout's links can be in: the CI system's workspace, its flag
    set to ``false`` included, and the top level of the repository of the current folder and of ``directory`` as
    given."""
    starts = [Path(os.curdir), *([directory] if directory is not None else [])]
    tops = [top for start in starts if (top := scope.top_level(start)) is not None]
    on_runner = context.detect_system(set_to_false=True) != context.CISystem.LOCAL
    return ([build.workspace] if on_runner else []) + tops


def _guarded(what: str, reporter: Callable[..., object], *reporter_args: object) -> bool:
    """Run ``reporter``, logging a failure so a broken report cannot mask the verdict; a closed pipe still raises."""
    try:
        reporter(*reporter_args)
    except BrokenPipeError:
        raise
    except Exception as e:
        logger.warning(f"Could not write {what}: {e}")
        logger.debug(f"Writing {what} failed", exc_info=True)
        return False
    return True
