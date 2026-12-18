import asyncio
import contextvars
import dataclasses
import errno
import io
import itertools
import json
import logging
import os
import re
import stat
import tarfile
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable, Sequence
from contextlib import ExitStack, asynccontextmanager, nullcontext, suppress
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Literal, NamedTuple, TypeVar
from urllib.parse import quote, urlencode

import httpx
import pydantic
from typing_extensions import Self

from aristotlelib import api_request, local_file_utils
from aristotlelib.agent_task import AgentTask, TaskStatus
from aristotlelib.aristotle_object import AristotleObject, SafeIntEnum
from aristotlelib.date_utils import UTCDatetime, format_relative_time
from aristotlelib.declaration import Declaration, DeclarationType
from aristotlelib.endpoints import WEB_URL
from aristotlelib.shell import shell_hint
from aristotlelib.verilog import bundle as verilog_bundle

logger = logging.getLogger("aristotle")
ARISTOTLE_WEB_BASE_URL = WEB_URL


def validate_prompt(prompt: str) -> None:
    if not prompt.strip():
        raise ValueError("Prompt cannot be empty")


def files_refused_while_running(project_id: str, files: str, *, without: str | None = None) -> str:
    """The refusal of ``files``, as the caller names them, with a prompt to project ``project_id`` while it runs a task,
    saying what to do instead: send the prompt without the options ``without`` names, ``files`` by default, or wait."""
    return (
        f"Files can't be added to project {project_id} while it runs a task. Send the prompt without "
        f"{without or files} to reach that task: its agent reads it right away. Or wait for the task to finish "
        f"(`aristotle show {project_id} --wait`), then send the prompt with {files}. "
        # Holds until a task started after a cancel carries over the cancelled task's prompts.
        "Cancelling the task first would lose the prompts it was given, except the project's first."
    )


def validate_project_name(name: str) -> str:
    """Return the name without surrounding whitespace; raise ValueError if nothing is left."""
    name = name.strip()
    if not name:
        raise ValueError("Project name cannot be empty")
    return name


def validate_project_dir(project_dir: Path | str) -> Path:
    """Return ``project_dir`` as a Path; raise ValueError for the empty string, which Path reads as "."."""
    if isinstance(project_dir, str) and not project_dir:
        raise ValueError("Project directory cannot be empty; use . for the current directory")
    return Path(project_dir)


def continuation_uploads(
    files: Sequence[Path | str], *, project_dir: Path | str | None = None
) -> list[tuple[Path, str]]:
    """Local files and their upload paths relative to ``project_dir`` (cwd by default).

    Relative file arguments still name files from cwd. Keep their names inside the root, including names of links
    within it; refuse traversal, files outside it (also through links), duplicate paths and names multipart cannot
    preserve. Raise ValueError before any request when a selection cannot be sent.
    """
    root = Path(os.path.abspath(validate_project_dir(project_dir if project_dir is not None else ".")))
    if not os.path.isdir(root):
        raise ValueError(f"Project directory is not a directory: {root}")
    real_root = Path(os.path.realpath(root))
    uploads: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for file in files:
        path = Path(file)
        if ".." in path.parts:
            raise ValueError(f"File path {path} must not contain ..")
        path = Path(os.path.abspath(path))
        if not path.is_relative_to(root) or not Path(os.path.realpath(path)).is_relative_to(real_root):
            raise ValueError(f"File {path} is outside project directory {root}")
        try:
            is_file = stat.S_ISREG(os.stat(path).st_mode)
        except PermissionError as e:
            # In a folder it can't enter.
            raise ValueError(f"{path} can't be read") from e
        except (OSError, ValueError):
            is_file = False
        if not is_file:
            raise ValueError(f"{path} is not a file")
        if not os.access(path, os.R_OK):
            raise ValueError(f"{path} can't be read")
        relative = path.relative_to(root)
        name = relative.as_posix()
        if not local_file_utils.is_utf8_text(name):
            if not local_file_utils.is_utf8_name(relative):
                raise ValueError(
                    f"the name of {local_file_utils.archive_name(path)} is not UTF-8, which Aristotle can't take; "
                    "rename the file to send it"
                )
            name = local_file_utils.archive_name(relative)
        if name[1:2] == ":" or any(char in '\\"' or ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError(f"File path {name!r} cannot be preserved in an upload; rename the file to send it")
        if name in seen:
            raise ValueError(f"File path {name!r} is selected more than once")
        seen.add(name)
        uploads.append((path, name))
    return uploads


def _folder_name(folder: Path) -> str:
    """``folder``'s name as given, so that a link keeps its own; for "." or "..", which have none, the name of the folder
    the OS opens, as the walk reads it; empty for a root or a working folder that is gone."""
    if folder.name not in ("", ".."):
        return folder.name
    try:
        return Path(os.path.realpath(folder)).name
    except OSError:
        return ""


def validate_project_id(project_id: str) -> str:
    """Return the id in canonical UUID form; raise ValueError if it is not a UUID."""
    try:
        return str(uuid.UUID(project_id))
    except ValueError:
        raise ValueError(f"'{project_id}' is not a project id (a UUID, as `aristotle list --full-ids` shows)") from None


def same_project_id(project_id: str, other: str) -> bool:
    """Whether two ids are equal, or the same UUID whatever their case and dashes."""
    if project_id == other:
        return True
    try:
        return validate_project_id(project_id) == validate_project_id(other)
    except ValueError:
        return False


def owner_name(display_name: object, initials: object) -> str | None:
    """A project's owner as a list of projects names them: by their name, else their initials; None for neither."""
    names = (display_name, initials)
    return next((name.strip() for name in names if isinstance(name, str) and name.strip()), None)


_UNSAFE_IN_FILE_NAME = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
#: Names Windows takes for a device, whatever their case and extension, as Python 3.13's os.path.isreserved has them.
_WINDOWS_DEVICE_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{c}" for c in "123456789\u00b9\u00b2\u00b3"}
    | {f"LPT{c}" for c in "123456789\u00b9\u00b2\u00b3"}
)


def _device_name(name: str) -> bool:
    """Whether Windows takes ``name`` for a device, whatever its case and extension, such as CON or nul.tar.gz."""
    return name.partition(".")[0].rstrip(" ").upper() in _WINDOWS_DEVICE_NAMES


def _safe_file_name(name: str) -> str:
    """The name as one file name on any OS: separators, controls and <>:"|?* become "_", outer dots and spaces go, and
    a Windows device name, such as CON or nul.tar.gz, gets a leading "_"."""
    name = _UNSAFE_IN_FILE_NAME.sub("_", name).strip(". ")
    if _device_name(name):
        return f"_{name}"
    return name


#: Errors refusing a file beside ``path``, its permissions or access control list, or the move over it, which writing
#: ``path`` in place may still get past: a folder that takes no new file or is mounted read-only, another user's file
#: in a sticky folder, a file mounted on its own, a file system that can't move a file or set its mode.
_REFUSALS = frozenset(
    {errno.EACCES, errno.EPERM, errno.EBUSY, errno.EXDEV, errno.EROFS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
)


#: Extended attributes holding an access control list, which a replacement must carry not to widen who can read it.
_ACL_ATTRIBUTES = ("system.posix_acl_access", "system.nfs4_acl")


def _carry_acl(source: Path, fd: int) -> None:
    """Give the file open as ``fd`` the access control list ``source`` has beyond its mode, and none it hasn't: one the
    file took from its folder's default goes, as it could grant what ``source`` doesn't. Where NFSv4 won't let it go,
    a PermissionError, so the caller writes in place instead, as for any refusal."""
    if not hasattr(os, "listxattr"):
        return
    try:
        names = os.listxattr(source)
    except OSError as e:
        if e.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return
        raise
    inherited = os.listxattr(fd)
    for name in _ACL_ATTRIBUTES:
        if name in names:
            os.setxattr(fd, name, os.getxattr(source, name))
        elif name in inherited:
            try:
                os.removexattr(fd, name)
            except OSError as e:
                # Linux's NFSv4 client never removes its ACL (EINVAL), a refusal like those in _REFUSALS.
                if e.errno != errno.EINVAL:
                    raise
                raise PermissionError(errno.EPERM, f"{name} can't be dropped") from e


def _write_whole(path: Path, content: bytes) -> None:
    """Write ``content`` to ``path``, keeping what was there if the write fails: a new file, or a regular file that can
    be written, is replaced whole. Where that is refused, and for anything else, such as a device, a pipe, a link or a
    read-only file, ``path`` is written in place."""
    try:
        mode: int | None = os.lstat(path).st_mode
    except FileNotFoundError:
        mode = None
    replaceable = mode is None or (stat.S_ISREG(mode) and os.access(path, os.W_OK))
    if not (replaceable and _replace(path, content, mode)):
        path.write_bytes(content)


def _replace(path: Path, content: bytes, mode: int | None) -> bool:
    """Write ``content`` beside ``path``, never readable more widely than ``mode`` and ``path``'s access control list,
    then move it into place with them. On failure ``path`` is as it was and nothing is left beside it; False where the
    file beside it, its access or the move was refused, rather than the write."""
    # Beside a file it replaces, the new one starts owner-only: no one opens it before it has that file's ACL and mode.
    created = 0o666 if mode is None else 0o600
    temporary = path.with_name(f".aristotle-{uuid.uuid4().hex[:8]}.part")
    writing = False
    try:
        with open(temporary, "xb", opener=lambda name, flags: os.open(name, flags, created)) as file:
            if mode is not None:
                _carry_acl(path, file.fileno())
            writing = True
            file.write(content)
        writing = False
        if mode is not None:
            os.chmod(temporary, mode & 0o777)
        os.replace(temporary, path)
    except BaseException as e:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        if not writing and isinstance(e, OSError) and e.errno in _REFUSALS:
            return False
        raise
    return True


def _names_directory(destination: Path | str) -> bool:
    """Whether destination is an existing directory, or a string ending in a path separator."""
    return os.path.isdir(Path(destination)) or (isinstance(destination, str) and destination.endswith(("/", os.sep)))


def validate_destination(destination: Path | str, *, folder: bool = False) -> None:
    """Raise ValueError if get_files could not save to destination, or, with ``folder``, save_files under it, as a
    folder: a non-directory on its path, or no write access; with ``folder``, also a place inside a .git folder or a
    git directory."""
    path = Path(destination)
    directory = folder or _names_directory(destination)
    what = "the files" if folder else "the archive"
    if folder and _in_git_files(path):
        raise ValueError(f"Cannot save the files to {destination}: it is inside a .git folder or a git directory")
    if os.path.exists(path) and not directory:
        target = path
    else:
        target = path if directory else path.parent
        while not os.path.lexists(target) and target != target.parent:
            target = target.parent
        if not os.path.isdir(target):
            raise ValueError(f"Cannot save {what} to {destination}: {target} is not a directory")
    if not os.access(target, (os.W_OK | os.X_OK) if os.path.isdir(target) else os.W_OK):
        raise ValueError(f"Cannot save {what} to {destination}: {target} is not writable")


def _windows_unsavable(segment: str) -> bool:
    """Whether Windows would save ``segment`` under another name, as a stream, or as a device."""
    return bool(_UNSAFE_IN_FILE_NAME.search(segment)) or segment.endswith((".", " ")) or _device_name(segment)


def _as_git_compares(segment: str) -> str:
    """``segment`` as git compares it with a name it looks for on any file system: without an NTFS stream, and as
    local_file_utils.folded_name() folds it."""
    return local_file_utils.folded_name(segment.split(":", 1)[0])


def _names_dot_git(segment: str) -> bool:
    """Whether git reads ``segment`` as .git on some file system, or as its NTFS short name GIT~1."""
    return _as_git_compares(segment) in (".git", "git~1")


def _in_git_files(path: Path | str) -> bool:
    """Whether ``path``, as named or with links followed, is or is inside a .git folder or file, in any spelling
    _names_dot_git() takes, or is inside a git directory by what it holds, as a bare repository is."""
    if any(_names_dot_git(part) for part in Path(os.path.abspath(path)).parts):
        return True
    real = Path(os.path.realpath(path))
    return any(_names_dot_git(part) for part in real.parts) or local_file_utils.in_git_dir(real)


def file_path_error(file_path: str) -> str | None:
    """Why ``file_path`` isn't a path in a project that saves as named inside any folder: relative, of named segments
    joined by "/", with no drive, no .git folder and no file git reads as a repository's HEAD, and on Windows of names it
    can hold; None when it is."""
    if not file_path:
        return "an empty path names no file"
    if "\0" in file_path:
        return "a path in the project can't hold a NUL"
    if "\\" in file_path:
        return "a path in the project uses /, not a backslash"
    if file_path.startswith("/"):
        return "a path in the project is relative, so it can't start with /"
    # One character and a colon is a drive to Windows, as C: is, and as 1: is after subst.
    if file_path[1:2] == ":":
        return "a path in the project can't start with a drive"
    segments = file_path.split("/")
    if ".." in segments or "." in segments:
        return f"a path in the project can't have a {'..' if '..' in segments else '.'} segment"
    if "" in segments:
        return "a path in the project can't have an empty segment, as // or a / at its end leaves"
    if any(_names_dot_git(segment) for segment in segments):
        return "a path in the project can't name a .git folder"
    if _as_git_compares(segments[-1]) == "head":
        return "a path in the project can't name a file HEAD: git takes a folder that holds one for a repository"
    if os.name == "nt":
        for segment in segments:
            if _windows_unsavable(segment):
                return f"Windows can't save a file or folder named {segment!r}"
    return None


def saved_path(folder: Path | str, file_path: str) -> Path:
    """Where Project.save_files saves ``file_path``, a path in the project: at that path under ``folder``.

    Raises:
        ValueError: If file_path_error() refuses ``file_path``, ``folder`` is inside a .git folder or a git directory,
            or links lead its place out of ``folder``, into a .git folder or a git directory, or to a file HEAD.
    """
    if (error := file_path_error(file_path)) is not None:
        raise ValueError(error)
    if _in_git_files(folder):
        raise ValueError(f"{folder} is inside a .git folder or a git directory")
    target = Path(folder, *file_path.split("/"))
    real = Path(os.path.realpath(target))
    if not real.is_relative_to(os.path.realpath(folder)):
        raise ValueError(f"{target} is outside {folder} once links are followed")
    if _in_git_files(target):
        raise ValueError(f"{target} is inside a .git folder or a git directory once links are followed")
    if _as_git_compares(real.name) == "head":
        raise ValueError(
            f"{target} is a file HEAD once links are followed: git takes a folder that holds one for a repository"
        )
    return target


ARTIFACTS_FOLDER = "aristotle-artifacts"
"""Where `aristotle download --artifact` saves the files without --destination, as the commands the CLI prints do."""

_PLAIN_PATH = re.compile(r"[A-Za-z0-9_.+/-]+")
"""Characters every shell reads as written outside quotes."""


def _pastable(file_path: str) -> bool:
    """Whether ``file_path`` is one file_path_error() takes on every OS, of characters no shell reads otherwise."""
    return (
        bool(_PLAIN_PATH.fullmatch(file_path))
        # Python 3.10's argparse drops a value of --, even after =.
        and file_path != "--"
        and file_path_error(file_path) is None
        and not any(_windows_unsavable(segment) for segment in file_path.split("/"))
    )


def download_artifacts_hint(project_id: str, file_paths: Sequence[str]) -> str | None:
    """How to save into ARTIFACTS_FOLDER, by default, those of ``file_paths``, paths in the project, that every OS saves
    as named and every shell reads as written, unquoted: the `aristotle download` command, the same for each shell, its
    lead counting them when it leaves any out; None when it leaves out all."""
    pastable = [file_path for file_path in file_paths if _pastable(file_path)]
    if not pastable:
        return None
    command = ["aristotle", "download", project_id]
    for file_path in pastable:
        # Else a path that starts with "-" reads as an option.
        command += [f"--artifact={file_path}"] if file_path.startswith("-") else ["--artifact", file_path]
    whole = len(pastable) == len(file_paths)
    lead = "Download them with" if whole else f"Download {len(pastable)} of the {len(file_paths)} with"
    return shell_hint(lead, command)


@dataclasses.dataclass(frozen=True)
class Archived:
    """What build_archive() archived."""

    names: list[str]
    """Each file, by its path in the archive."""
    left_out: list[Path]
    """The folder's files an ignore rule kept out, relative to it."""
    included: list[str] = dataclasses.field(default_factory=list)
    """With ``include_ignored``, the files that went up though an ignore rule matches them, by their paths in the
    archive; else none."""
    added: list[str] = dataclasses.field(default_factory=list)
    """The files that went up only because of ``include_ignored``, by their paths in the archive: those of ``included``
    that no block needs, and the links to them."""

    def summary(self) -> str:
        return local_file_utils.upload_summary(len(self.names), len(self.left_out), len(self.included))

    def holds_lean(self) -> bool:
        """Whether a .lean file other than a Lake build file goes up."""
        return any(
            name.endswith(".lean") and PurePosixPath(name).name not in local_file_utils.LEAN_BUILD_FILES
            for name in self.names
        )


class ArchiveError(OSError):
    """A file couldn't be archived, as when one of the block's went away after it was read. It carries the original
    error's errno, strerror and filename, and reads as local_file_utils.archive_error words it."""

    message: str = ""

    @classmethod
    def wrapping(cls, error: OSError) -> "ArchiveError":
        # OSError's own constructor, so that pickle and copy, which call it with errno, strerror and filename, work.
        archive_error = cls(error.errno, error.strerror, error.filename)
        archive_error.message = local_file_utils.archive_error(error)
        return archive_error

    def __str__(self) -> str:
        return self.message or super().__str__()


def check_readable(project_dir: Path) -> None:
    """Raise LeanProjectError if ``project_dir`` can't be listed or entered, or check_withheld() refuses it. Before
    anything reads it: such a folder would otherwise pass for one with nothing to upload, fail on the first path in it,
    or upload what it holds."""
    check_withheld(project_dir)
    try:
        with os.scandir(project_dir) as entries:
            next(entries, None)
        if os.name != "nt":
            # Fails without the search permission a lookup in it needs, which listing doesn't; pathlib drops the ".".
            os.stat(os.path.join(project_dir, os.curdir))
    except OSError as e:
        raise local_file_utils.LeanProjectError(
            f"Nothing to upload: {project_dir} can't be read ({e.strerror or e})."
        ) from e


def check_withheld(folder: Path) -> None:
    """Raise LeanProjectError if ``folder`` is in a .git folder or a git directory, or in a folder that holds
    credentials, as named or resolved: the files below it would go up under names no rule withholds."""
    absolute, real = Path(os.path.abspath(folder)), Path(os.path.realpath(folder))
    if local_file_utils.is_git_dir(real):
        raise local_file_utils.LeanProjectError(
            f"Nothing to upload: {folder} is a git directory, and nothing in one is uploaded."
        )
    if local_file_utils.in_git_folder(absolute) or local_file_utils.in_git_folder(real):
        raise local_file_utils.LeanProjectError(
            f"Nothing to upload: {folder} is inside a .git folder, and nothing in one is uploaded."
        )
    if local_file_utils.in_git_dir(real):
        raise local_file_utils.LeanProjectError(
            f"Nothing to upload: {folder} is inside a git directory, and nothing in one is uploaded."
        )
    if local_file_utils.is_in_secret_folder(absolute / "_") or local_file_utils.is_in_secret_folder(real / "_"):
        raise local_file_utils.LeanProjectError(
            f"Nothing to upload: {folder} is in a folder that holds credentials, and nothing in one is uploaded."
        )


def build_archive(
    project_dir: Path | None,
    tar_file_path: Path,
    block: verilog_bundle.Bundle | None = None,
    *,
    include_ignored: bool = False,
    follow_up: bool = False,
) -> Archived:
    """Archive what submit uploads to ``tar_file_path``: ``project_dir`` as Project.create_from_directory describes
    it, with ``include_ignored`` too, with ``block``'s files and without those its black boxes leave out, from the
    folder too, which the ``aristotle`` logger then names; without ``project_dir``, ``block``'s files and its
    ``aristotle.f`` alone. With ``follow_up``, the archive Project.ask sends: ``block`` only withholds the files its
    black boxes leave out, and the folder's other files, its ``aristotle.f`` included, go up as they are.

    Raises:
        LeanProjectError: nothing in ``project_dir`` would go up, or, without ``block`` or with ``follow_up``, an ignore
            rule leaves out each of its Verilog sources and no .c or .rs file goes up either, git could not say
            which files it ignores, the folder's .gitignore can't be read where it applies, ``project_dir`` has an
            ``_ext`` folder where the block's files from outside it would go, or the archive is over
            local_file_utils.MAX_FILE_SIZE_BYTES.
        verilog_bundle.BundleError: a file of the block changed after it was read, or a .v, .sv, .vh or .svh file in
            ``project_dir`` that would go up declares a black box beside another design unit.
        ArchiveError: a file couldn't be read, or was replaced while it was archived, or the archive written.
    """
    try:
        return _build_archive(project_dir, tar_file_path, block, include_ignored, follow_up)
    except OSError as e:
        raise ArchiveError.wrapping(e) from e


def _build_archive(
    project_dir: Path | None,
    tar_file_path: Path,
    block: verilog_bundle.Bundle | None,
    include_ignored: bool,
    follow_up: bool,
) -> Archived:
    # A follow-up's block withholds its black boxes' files, and nothing else of it applies.
    withhold, block = block, None if follow_up else block
    # Built-in exclusions and .gitignore are checked separately so the summary counts only the latter.
    candidates: list[Path] = []
    empty = False
    found = 0
    skipped: list[Path] = []
    unreadable: list[Path] = []
    junctions: set[Path] = set()
    if project_dir is not None:
        for dirpath, dirnames, filenames in os.walk(
            project_dir, onerror=lambda e: unreadable.append(Path(e.filename).relative_to(project_dir))
        ):
            rel_dir = Path(dirpath).relative_to(project_dir)
            if rel_dir == Path("."):
                empty = not dirnames and not filenames
            # A git directory under any name too, as a vendored lib.git with a token in its config.
            dirnames[:] = [
                d
                for d in local_file_utils.get_pruned_dirnames(dirnames, rel_dir)
                if not local_file_utils.is_git_dir(Path(dirpath, d))
            ]
            if include_ignored:
                junctions.update(rel_dir / d for d in dirnames if local_file_utils.is_junction(Path(dirpath, d)))
            for filename in filenames:
                found += 1
                rel_path = rel_dir / filename
                if local_file_utils.should_skip_input_file(rel_path):
                    skipped.append(rel_path)
                    logger.debug(f"Skipping ignored file: {rel_path}")
                    continue
                if withhold is not None and withhold.leaves_out(project_dir / rel_path):
                    continue
                candidates.append(rel_path)
    reached = (
        frozenset(
            [Path(withhold.filelist_name), *(Path(m.archive) for m in withhold.members if not withhold.is_outside(m))]
        )
        if withhold
        else frozenset()
    )
    # With include_ignored every candidate goes up whatever the ignore rules, so none is named as held back.
    ignored = (
        local_file_utils.gitignored_files(
            project_dir, candidates, frozenset(candidates) if include_ignored else reached if block else frozenset()
        )
        if project_dir is not None
        else set()
    )
    if junctions:
        # include_ignored adds nothing reached through a junction, as nothing goes up through a folder's link.
        behind_junction = {p for p in ignored if not junctions.isdisjoint(p.parents)}
        candidates = [p for p in candidates if p not in behind_junction]
        ignored -= behind_junction
    gitignored = set() if include_ignored else ignored
    if withhold is not None and project_dir is not None and withhold.blackboxes:
        withhold.leave_out_unnamed(
            [
                project_dir / p
                for p in candidates
                if p.suffix.lower() in verilog_bundle.VERILOG_SUFFIXES
                and p not in gitignored
                and p not in reached
                and not local_file_utils.is_secret_path(p, project_dir)
                and local_file_utils.is_utf8_name(p)
            ],
            "goes up with the folder",
            ignorable=not include_ignored,
        )
        candidates = [p for p in candidates if not withhold.leaves_out(project_dir / p)]
        logger.info(verilog_bundle.blackbox_note(withhold, "the prompt" if block else withhold.filelist_name))

    secrets: list[Path] = []
    results: list[Path] = []
    not_utf8: list[Path] = []
    archived: set[tuple[int, int]] = set()
    symlinks: list[tuple[Path, Path, str]] = []
    skipped_symlinks: dict[Path, str] = {}
    members = {m.archive: m for m in block.members} if block is not None else {}
    generated = block.filelist_text if block is not None else None
    filelist_name = block.filelist_name if block is not None else verilog_bundle.FILELIST_NAME
    if block is not None and generated is None and block.committed is not None:
        members.setdefault(filelist_name, verilog_bundle.Member(filelist_name, block.committed, ""))
    outside = {m.archive for m in members.values() if block is not None and block.is_outside(m)}
    if clash := sorted(outside & {p.as_posix() for p in candidates if p not in gitignored}):
        raise local_file_utils.LeanProjectError(
            f"{project_dir} has a file at {clash[0]}, where a file its aristotle.f names from outside it would go "
            "up. Rename that file or its folder."
        )
    going_up = {p.as_posix() for p in candidates if p not in gitignored} | set(members)
    if overlap := _file_and_folder(going_up | ({filelist_name} if generated is not None else set())):
        upload = f"{project_dir}'s upload" if project_dir is not None else "The upload"
        raise local_file_utils.LeanProjectError(
            f"{upload} can't hold both {overlap[0]} and {overlap[1]}, which needs {overlap[0]} to be a folder. Rename "
            "one of them or its folder."
        )
    reached_ignored: list[str] = []
    included: list[str] = []
    linked: list[str] = []
    included_files: set[tuple[int, int] | None] = set()
    names: list[str] = []
    # In UTF-8, as Aristotle reads it, whatever the locale's encoding.
    with tarfile.open(tar_file_path, "w:gz", encoding="utf-8") as tar:
        for rel_path in candidates:
            assert project_dir is not None
            if generated is not None and rel_path.as_posix() == filelist_name:
                continue
            if rel_path.as_posix() in outside:
                # An ignored copy where a file from outside goes; that file goes up after the walk.
                continue
            if (member := members.pop(rel_path.as_posix(), None)) is not None:
                verilog_bundle.write_member(tar, block, member, archived)
                names.append(member.archive)
                if rel_path in ignored:
                    reached_ignored.append(member.archive)
                continue
            if rel_path in gitignored:
                logger.debug(f"Skipping gitignored file: {rel_path}")
                continue
            if local_file_utils.is_secret_path(rel_path, project_dir):
                secrets.append(rel_path)
                continue
            if local_file_utils.is_result_archive(rel_path):
                results.append(rel_path)
                continue
            arcname = str(rel_path)
            if not local_file_utils.is_utf8_text(arcname):
                if not local_file_utils.is_utf8_name(rel_path):
                    not_utf8.append(rel_path)
                    continue
                # UTF-8 that the locale can't decode, as under an ASCII one, goes up as the text it spells.
                arcname = local_file_utils.archive_name(rel_path)

            file_path = project_dir / rel_path
            file_stat = os.lstat(file_path)
            if stat.S_ISLNK(file_stat.st_mode):
                symlinks.append((file_path, rel_path, arcname))
                continue
            if not stat.S_ISREG(file_stat.st_mode):
                logger.debug(f"Skipping non-regular file: {rel_path}")
                skipped.append(rel_path)
                continue

            local_file_utils.add_file(tar, file_path, arcname, file_stat)
            names.append(rel_path.as_posix())
            identity = local_file_utils.file_identity(file_stat)
            if identity is not None:
                archived.add(identity)
            if rel_path in ignored:
                included.append(rel_path.as_posix())
                included_files.add(identity)

        # The block's files the walk didn't reach: from outside the folder, or behind a linked folder.
        for member in members.values():
            verilog_bundle.write_member(tar, block, member, archived)
            names.append(member.archive)

        # After the walk, so that every file a link may point to has been archived.
        for link, rel_path, arcname in symlinks:
            try:
                target = local_file_utils.add_symlinked_file(tar, link, arcname, archived)
            except local_file_utils.SkippedSymlinkError as e:
                skipped_symlinks[rel_path] = str(e)
                continue
            names.append(rel_path.as_posix())
            if rel_path in ignored:
                included.append(rel_path.as_posix())
            elif target in included_files:
                linked.append(rel_path.as_posix())

        # Last, so that it names only the -I folders that hold an uploaded file.
        if block is not None and generated is not None:
            block.filelist_text = block.generate(set(names))
            verilog_bundle.write_text(tar, filelist_name, block.filelist_text)
            names.append(filelist_name)

    local_file_utils.log_excluded_secrets(sorted(secrets))
    if results:
        one = len(results) == 1
        logger.info(
            f"Not uploading {len(results)} {'result archive an earlier run' if one else 'result archives earlier runs'}"
            f" saved; rename {'it' if one else 'one'} to upload it:{local_file_utils.listing(sorted(results))}"
        )
    if reached_ignored:
        logger.info(
            f"Uploading {len(reached_ignored)} {'file' if len(reached_ignored) == 1 else 'files'} an ignore rule "
            f"matches, since the Verilog block needs {'it' if len(reached_ignored) == 1 else 'them'}: "
            + ", ".join(sorted(reached_ignored))
        )
    if not_utf8:
        logger.warning(local_file_utils.not_utf8_warning(sorted(not_utf8), "file"))
    if skipped_symlinks:
        logger.warning("WARNING: " + local_file_utils.skipped_symlinks_warning(skipped_symlinks))
    if project_dir is not None and unreadable and names:
        # A block can name a file in a folder the walk can't list, and nothing in a folder of credentials goes up.
        holding = set(itertools.chain.from_iterable(PurePosixPath(name).parents for name in names))
        unlisted = [
            p
            for p in sorted(unreadable)
            if PurePosixPath(p.as_posix()) not in holding
            and not local_file_utils.is_in_secret_folder(p / "_", project_dir)
        ]
        if unlisted:
            logger.warning(
                f"WARNING: Not uploading {len(unlisted)} folder(s) that can't be read, or anything in them:"
                + local_file_utils.listing(unlisted)
            )
    # Not when nothing goes up and a folder couldn't be read, which nothing_to_upload names.
    if project_dir is not None and block is None and (names or not unreadable):
        boxed_files = itertools.chain.from_iterable(box.files for box in withhold.blackboxes) if withhold else ()
        boxed = any(Path(f).suffix.lower() in _VERILOG_SOURCES for f in boxed_files)
        _check_verilog_left_out(project_dir, names, gitignored, follow_up, boxed)
    if project_dir is not None and not names:
        raise local_file_utils.LeanProjectError(
            local_file_utils.nothing_to_upload(
                project_dir, empty, found, len(gitignored), sorted(skipped), sorted(unreadable)
            )
        )
    if too_large := local_file_utils.upload_too_large(tar_file_path.stat().st_size):
        raise local_file_utils.LeanProjectError(
            f"{too_large} Exclude large files with .gitignore or submit a smaller folder."
        )
    # A committed aristotle.f an ignore rule matches goes up, or a generated one does in its place.
    kept = {*reached_ignored, *([filelist_name] if block is not None else [])}
    archive_names = [local_file_utils.archive_name(Path(name)) for name in names]
    return Archived(
        archive_names,
        sorted(p for p in gitignored if p.as_posix() not in kept),
        _archive_names([*included, *reached_ignored] if include_ignored else []),
        _archive_names([*included, *linked]),
    )


def filelist_note(archived: Archived, block: verilog_bundle.Bundle | None) -> str | None:
    """What a follow-up does with the folder's ``aristotle.f`` when ``archived`` holds one, taking ``block``'s black
    boxes from it, or nothing without ``block``; None when it doesn't hold one."""
    name = next((n for n in archived.names if "/" not in n and n.lower() == verilog_bundle.FILELIST_NAME), None)
    if name is None:
        return None
    takes = "only its black boxes" if block is not None else "nothing"
    return (
        f"{name} goes up as written, in place of the project's, even one submit generated: a follow-up takes {takes} "
        "from it, so a file it names goes up only from inside the folder, and if an ignore rule matches it, only with "
        "--include-ignored (from Python, the include_ignored argument)."
    )


def _archive_names(names: list[str]) -> list[str]:
    """``names``, paths as the walk spells them, as archive_name() spells them in the archive, sorted."""
    return sorted(local_file_utils.archive_name(Path(name)) for name in names)


_VERILOG_SOURCES = (".v", ".sv")
"""Suffixes of a Verilog source file; a header, such as ``.vh``, isn't one."""

_OTHER_SOURCES = (".c", ".rs")
"""Suffixes of a C or Rust file."""

LEAN_FILES_WARNING = (
    "WARNING: The folder holds .lean files. Aristotle writes the Lean itself: it doesn't verify Lean you send, and a "
    "project with only Lean files ends without verifying anything."
)

_LEFT_OUT_SHOWN = 5
"""How many of the Verilog sources an ignore rule leaves out _check_verilog_left_out names."""


def _check_verilog_left_out(
    project_dir: Path, names: list[str], ignored: set[Path], follow_up: bool, boxed: bool
) -> None:
    """When ``ignored``, the files of ``project_dir`` an ignore rule leaves out, hold a Verilog source and ``names``, the
    upload's paths, hold none: raise LeanProjectError if ``names`` hold no .c or .rs file either, else warn;
    for a ``follow_up``, which takes no file from a filelist, suggesting only include_ignored, and, when black boxes
    left out a source, ``boxed``, speaking of the sources they don't."""
    suffixes = [PurePosixPath(name).suffix.lower() for name in names]
    if any(suffix in _VERILOG_SOURCES for suffix in suffixes):
        return
    left_out = sorted(p for p in ignored if p.suffix.lower() in _VERILOG_SOURCES)
    if not left_out:
        return
    stop = not any(suffix in _OTHER_SOURCES for suffix in suffixes)
    rules = local_file_utils.left_out_rules(project_dir, left_out[:_LEFT_OUT_SHOWN])
    sources = "its .v and .sv files that its black boxes don't leave out" if boxed else "its .v and .sv files"
    lines = [
        f"No Verilog source {'would go' if stop else 'goes'} up from {project_dir}: an ignore rule matches each of "
        f"{sources}:"
    ]
    lines += [f"  {local_file_utils.archive_name(p)}" + (f"  ({rule})" if rule else "") for p, rule in rules.items()]
    if len(left_out) > _LEFT_OUT_SHOWN:
        lines.append(f"  and {len(left_out) - _LEFT_OUT_SHOWN} more")
    how = (
        f"{local_file_utils.INCLUDE_IGNORED_HINT}."
        if follow_up
        else f"{local_file_utils.INCLUDE_IGNORED_HINT}, or describe the design with a filelist, which uploads every file "
        f"it names, even one an ignore rule matches: {project_dir / verilog_bundle.FILELIST_NAME}, -F <filelist>, or "
        "--top <module> with -f <filelist> (from Python, the block argument)."
    )
    if stop:
        consequence = (
            "none of the project's sources would be replaced" if follow_up else "the run would have no code to verify"
        )
        lines.append(f"No .c or .rs file would go up either, so {consequence}. To upload them, {how}")
        raise local_file_utils.LeanProjectError("\n".join(lines))
    lines.append(f"To {'upload' if follow_up else 'verify'} them too, {how}")
    logger.warning("WARNING: " + "\n".join(lines))


def _file_and_folder(names: set[str]) -> tuple[str, str] | None:
    """Two of ``names``, paths in an upload, that it can't hold together, a file and a name inside it; None if no name
    is another's folder. An archive with both can't be extracted."""
    for name in sorted(names):
        for parent in PurePosixPath(name).parents:
            if str(parent) in names:
                return str(parent), name
    return None


class ProjectHasNoFilesError(api_request.AristotleAPIError):
    """The project has neither output nor input files to download."""


ARCHIVE_FILES_HEADER = "X-Aristotle-Archive-Files"
"""The header of a follow-up's response giving how many files of its folder the server applied, after its filters."""


class FolderNotAppliedError(api_request.AristotleAPIError):
    """Project.ask's prompt started ``task`` without ``project_dir``'s files: the server answered without
    ARCHIVE_FILES_HEADER, as one that doesn't take a folder with a follow-up does."""

    def __init__(self, project_dir: Path, task: AgentTask):
        super().__init__(
            f"Aristotle didn't apply {project_dir} to project {task.project_id}: the server doesn't take a folder with "
            f"a follow-up, so task {task.agent_task_id} started without the folder's files. "
            + shell_hint("Cancel it with", ["aristotle", "cancel", task.agent_task_id])
        )
        self.project_dir = project_dir
        self.task = task

    def __reduce__(self) -> tuple[type["FolderNotAppliedError"], tuple[Path, AgentTask]]:
        """Rebuilds from the constructor's arguments; args holds only the message."""
        return type(self), (self.project_dir, self.task)


def _files_applied(response: httpx.Response) -> int | None:
    """The count a follow-up's ``response`` gives in ARCHIVE_FILES_HEADER; None when it gives none, or no count."""
    value = response.headers.get(ARCHIVE_FILES_HEADER, "").strip()
    return int(value) if value.isascii() and value.isdigit() else None


PROJECT_ID_PREFIX_MIN_LENGTH = 8
"""Fewest hex digits of an id that Project.resolve_id accepts as a prefix."""

PROJECT_LOOKUP_LIMIT = 2000
"""How many of the caller's most recent projects Project.resolve_id searches for a name or id prefix on a server that
can't filter the project list by them, and for a name too long to send as a filter."""

TASK_LOOKUP_LIMIT = PROJECT_LOOKUP_LIMIT
"""How many of a project's most recent tasks Project._find_tasks searches for an id prefix."""

create_sent: contextvars.ContextVar[bool] = contextvars.ContextVar("create_sent", default=False)
"""Set once a Project.create() in this context starts sending its request, after which Aristotle may act on it however
the command ends."""

PROMPT_NOT_SENT = "The prompt was not sent, so it is safe to send it again."
"""What an AristotleNotProcessedError for a prompt says to do."""

PROJECT_NOT_CREATED = "No project was created, so it is safe to submit it again."
"""What an AristotleNotProcessedError for a create says to do."""

RUN_NOT_STARTED = "No run was started, so it is safe to submit it again."
"""What a create billing refused says to do: Aristotle can refuse its run after making the project."""

lookup_at_terminal: contextvars.ContextVar[bool] = contextvars.ContextVar("lookup_at_terminal", default=False)
"""Whether someone at a terminal waits on this context's lookups, which then say they are searching only after
_LOOKUP_NOTE_SECONDS, rather than as their second page starts."""

_LOOKUP_PAGE_SIZE = 100
_LOOKUP_PAGE_INTERVAL = 0.5
"""Least seconds between asking for two lookup pages, counting a refused page from its answered retry, once the
per-second limit has refused one of the lookup's requests; the server allows each user 10 requests a second."""
_LOOKUP_NOTE_SECONDS = 1.5
_LOOKUP_FILTER_MAX_BYTES = 2048
"""Longest name, in UTF-8, that a lookup sends the server to filter by: servers and proxies refuse a long URL."""
_AMBIGUOUS_MATCHES_SHOWN = 10
_ARCHIVED_MATCH_SECONDS = 10
"""Longest a lookup that matched nothing waits for the archived projects that its message names."""


class AmbiguousProjectError(ValueError):
    """A project name or id prefix matches more than one project; ``matches`` holds them, newest first."""

    def __init__(self, reference: str, matches: list["Project"]):
        lines = [f"'{reference}' matches {len(matches)} projects. Give the id of one instead:", *_match_lines(matches)]
        super().__init__("\n".join(lines))
        self.reference = reference
        self.matches = matches

    def __reduce__(self) -> tuple[type["AmbiguousProjectError"], tuple[str, list["Project"]]]:
        """Rebuilds from the constructor's arguments; args holds only the message."""
        return type(self), (self.reference, self.matches)


def _match_lines(matches: list["Project"]) -> list[str]:
    """A line for each of the first _AMBIGUOUS_MATCHES_SHOWN of ``matches``, then how many more there are."""
    lines = []
    for project in matches[:_AMBIGUOUS_MATCHES_SHOWN]:
        created = format_relative_time(project.created_at)
        lines.append(f"  {project.project_id}  {project.description or '-'} ({project.status.name}, created {created})")
    if len(matches) > _AMBIGUOUS_MATCHES_SHOWN:
        lines.append(f"  and {len(matches) - _AMBIGUOUS_MATCHES_SHOWN} more")
    return lines


def _no_match_message(reference: str, by_prefix: bool, short_hex: bool, window: int | None, archived: bool) -> str:
    """Why resolve_id found nothing: the kind of lookup made, the ``window`` of most recent projects it searched, None
    for all of them, and a prefix that is too short."""
    kind = "archived project" if archived else "project"
    if by_prefix:
        message = f"No {kind} has the id prefix or name '{reference}'"
    else:
        message = f"No {kind} is named '{reference}'"
    if window is None:
        message += "."
    else:
        message += f" among your {window:,} most recent {kind}s. Use the full id of an older one."
    if short_hex:
        message += f" An id prefix needs at least {PROJECT_ID_PREFIX_MIN_LENGTH} characters."
    return message


def _filterable(name: str) -> bool:
    """Whether a lookup can send ``name`` as a filter: UTF-8, which a lone surrogate isn't, of at most
    _LOOKUP_FILTER_MAX_BYTES."""
    try:
        return len(name.encode()) <= _LOOKUP_FILTER_MAX_BYTES
    except UnicodeEncodeError:
        return False


@asynccontextmanager
async def _logged_if_slow(message: str) -> AsyncGenerator[None, None]:
    """Log ``message`` at INFO if the context is still open after _LOOKUP_NOTE_SECONDS."""
    timer = asyncio.get_running_loop().call_later(_LOOKUP_NOTE_SECONDS, logger.info, message)
    try:
        yield
    finally:
        timer.cancel()


_Listed = TypeVar("_Listed")


async def _search(
    client: api_request.AristotleRequestClient,
    read_page: Callable[[api_request.AristotleRequestClient, str | None], Awaitable[tuple[list[_Listed], str | None]]],
    limit: int | None = None,
    note: str | None = None,
    first: tuple[list[_Listed], str | None] | None = None,
) -> tuple[list[_Listed], bool]:
    """What ``read_page`` lists over ``client`` from the page each key starts, up to ``limit`` items of _LOOKUP_PAGE_SIZE
    a page unless None, and whether that reached the last; with ``first``, unless None, as the first page, read already,
    and ``note``, unless None, logged as the second page starts, or at a terminal once it is slow."""
    listed: list[_Listed] = []
    at_terminal = lookup_at_terminal.get()
    pagination_key = None
    pages = None if limit is None else limit // _LOOKUP_PAGE_SIZE
    # One connection for every page, paced as any request is, and slower once the per-second limit refuses one.
    async with _logged_if_slow(note) if note is not None and at_terminal else nullcontext():
        started = time.monotonic()
        for page in itertools.islice(itertools.count(), pages):
            if page == 0 and first is not None:
                items, pagination_key = first
            else:
                if page == 1 and note is not None and not at_terminal:
                    logger.info(note)
                if client.rate_limit_refusals:
                    await asyncio.sleep(max(0.0, started + _LOOKUP_PAGE_INTERVAL - time.monotonic()))
                started, refusals = time.monotonic(), client.rate_limit_refusals
                items, pagination_key = await read_page(client, pagination_key)
                if client.rate_limit_refusals > refusals:
                    started = time.monotonic()
            listed += items
            if not pagination_key or not items:
                return listed, True
    return listed, False


def project_web_url(project_id: str) -> str:
    """The project's page in Aristotle's web app."""
    return f"{api_request.get_web_url()}/projects/{quote(project_id, safe='')}"


class ProjectStatus(SafeIntEnum):
    UNKNOWN = 0
    RUNNING = 1
    IDLE = 2


class AgentQuestionsSetting(SafeIntEnum):
    DISABLED = 1
    TIMEOUT_15_MIN = 2


# The API's sharing_enabled values, by the visibility each gives.
_SHARING_OF_VISIBILITY: dict[str, int] = {"private": 1, "public": 2}
_VISIBILITY_OF_SHARING = {sharing: visibility for visibility, sharing in _SHARING_OF_VISIBILITY.items()}


class Project(AristotleObject):
    project_id: str
    created_at: UTCDatetime
    last_updated: UTCDatetime
    description: str | None = pydantic.Field(
        validation_alias=pydantic.AliasChoices("description", "name"), serialization_alias="name"
    )
    """The project's name, which the CLI's --json gives as ``name``."""
    status: ProjectStatus
    latest_run_status: TaskStatus | None = None
    """The status of the project's latest run, as a task's is named; null before its first run."""
    has_input: bool
    has_files: bool
    archived_at: UTCDatetime | None = None
    """When the project was archived, which leaves it out of list_projects and resolve_id unless they ask for archived
    projects; None for one that isn't, and from a server that predates archiving."""
    visibility: Literal["public", "private"] | None = pydantic.Field(
        default=None, validation_alias=pydantic.AliasChoices("visibility", "sharing_enabled")
    )
    """``public`` when anyone with the project's link can view and download it, ``private`` when only its owner, and
    members of its organization if the organization shares projects, can; None from a server that doesn't say, and for a
    value this version doesn't know."""
    owner: str | None = None
    """The name of the owner of someone else's project, or their email where they have none, as a list of projects
    gives it; None for the caller's own, and where Aristotle doesn't say, as for a project read by its id, or
    refreshed."""
    read_only: bool = False
    """Whether the caller can read the project but not change it: someone else's, or their own read with a key for
    another organization."""
    owner_initials: str | None = pydantic.Field(default=None, exclude=True, repr=False)
    """The owner's initials, which a project read by its id gives in place of their name. The project's JSON leaves it
    out."""
    can_archive: bool = pydantic.Field(default=False, exclude=True, repr=False)
    """Whether the caller may archive, unarchive and delete the project, as its owner or an admin of its organization;
    False from a server that doesn't say. The project's JSON leaves it out."""
    conversation: bool = pydantic.Field(
        default=False, validation_alias=pydantic.AliasChoices("terminal_env", "conversation"), exclude=True, repr=False
    )
    """Whether Aristotle works on the project as one conversation, which has no tasks: aristotlelib.conversation reads
    one. The project's JSON leaves it out."""

    @pydantic.field_validator("latest_run_status", mode="before")
    @classmethod
    def _quiet_unknown_run_status(cls, value: Any) -> Any:
        """A run status this version doesn't know, such as the NOT_STARTED of a run whose upload never finished, as
        UNKNOWN without TaskStatus's warning, which a listing would repeat for every such project."""
        if isinstance(value, str) and value not in {status.value for status in TaskStatus}:
            logger.debug(f"Unknown latest run status {value!r}; treating as UNKNOWN")
            return TaskStatus.UNKNOWN
        return value

    @pydantic.field_validator("visibility", mode="before")
    @classmethod
    def _visibility_from_sharing(cls, value: Any) -> Any:
        """The API's ``sharing_enabled``, 1 disabled and 2 enabled, or a ``visibility``, as the visibility it gives;
        None for a value this version doesn't know, so that a new one doesn't make the project unreadable."""
        if isinstance(value, str):
            return value if value in _SHARING_OF_VISIBILITY else None
        if isinstance(value, int) and not isinstance(value, bool):
            return _VISIBILITY_OF_SHARING.get(value)
        return None

    @pydantic.field_validator("owner", mode="before")
    @classmethod
    def _owner_name(cls, value: Any) -> Any:
        """The API's owner, an object with their ``display_name`` and ``initials``, as owner_name() names them."""
        if not isinstance(value, dict):
            return value
        return owner_name(value.get("display_name"), value.get("initials"))

    @pydantic.model_validator(mode="after")
    def _owner_of_someone_elses(self) -> Self:
        """No owner for the caller's own project, which `aristotle list --organization` shows as ``you``."""
        if not self.read_only:
            self.owner = None
        return self

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def status_name(self) -> str:
        """``status``'s name: ``RUNNING``, ``IDLE``, or ``UNKNOWN`` for one this version doesn't know."""
        return self.status.name

    endpoint_prefix = "project"

    @property
    def object_id(self) -> str:
        return self.project_id

    def __str__(self) -> str:
        ret = f"Project {self.project_id} ({self.status.name})"
        if self.description:
            ret += f"\n{self.description}"
        ret += f"\nCreated: {format_relative_time(self.created_at)}\nLast updated: {format_relative_time(self.last_updated)}"
        return ret

    def web_url(self) -> str:
        return project_web_url(self.project_id)

    def log_created(self) -> None:
        logger.info(f"Project created: {self.project_id}")
        logger.info(f"Open in Aristotle Web: {self.web_url()}")

    async def _with_run(self) -> Self:
        """This project, a conversation with its status and its latest run's as its work stands: its own record says
        IDLE, with no run, whatever Aristotle does."""
        if self.conversation:
            # Imported here: that module imports this one.
            from aristotlelib import conversation

            # shortcut: a second request for each read of a conversation, drop it once the project's own record says
            # how its work stands. One that can't be read stays as its record has it: a rename that went through, or a
            # download, which needs only the record, must not fail with this read.
            with suppress(api_request.AristotleAPIError):
                stands = conversation.as_project(await conversation.Conversation.from_id(self.project_id))
                self.status, self.latest_run_status = stands.status, stands.latest_run_status
        return self

    async def refresh(self) -> None:
        await super().refresh()
        await self._with_run()

    @classmethod
    async def from_id(cls, object_id: str) -> Self:
        return await (await super().from_id(object_id))._with_run()

    @classmethod
    async def create(
        cls,
        prompt: str,
        tar_file_path: Path | str | None = None,
        public_file_path: str | None = None,
        agent_questions_setting: AgentQuestionsSetting = AgentQuestionsSetting.TIMEOUT_15_MIN,
        name: str | None = None,
        read_only_files: Sequence[str] = (),
        *,
        # Private, for the CLI: whether to create the project as a conversation, which takes no name; None asks the
        # server.
        _conversation: bool | None = None,
    ) -> "Project":
        """Create a project from a prompt and a tar file.

        Args:
            prompt: Tells Aristotle what to do.
            tar_file_path: Path to the tar file to upload.
            public_file_path: Public path to use for the uploaded file. If None, uses the tar_file_path.
            agent_questions_setting: Whether the agent can ask questions. By default it can, and waits up to 15
                minutes for each answer; DISABLED turns questions off.
            name: The project's name, without surrounding whitespace; a server that doesn't take one names it as
                it would without, which the returned project's ``description`` shows.
            read_only_files: Files in the upload, by their paths in it, that the run is to leave as they are, as
                `aristotle ci` names the files of the Lean statements it checks. Aristotle records them with the run,
                or, for a conversation, which takes none, the prompt lists them.

        Returns:
            The created Project instance.

        Raises:
            ValueError: If the prompt is empty, or the name is, or file_path_error() refuses a read-only file's path.
            TypeError: If ``read_only_files`` is one string rather than a list of them.
            LeanProjectError: If the tar file is over local_file_utils.MAX_FILE_SIZE_BYTES.
            ArchiveError: For a conversation project, if the tar file can't be read.
        """
        validate_prompt(prompt)
        fields: dict[str, Any] = {"prompt": prompt, "agent_questions_setting": agent_questions_setting.value}
        if name is not None:
            fields["name"] = validate_project_name(name)
        if isinstance(read_only_files, str):
            raise TypeError("read_only_files takes a list of paths, not one string")
        for file_path in read_only_files:
            if (error := file_path_error(file_path)) is not None:
                raise ValueError(f"Read-only file {file_path!r}: {error}")
        if read_only_files:
            fields["read_only_files"] = list(read_only_files)
        # Imported here: that module imports this one.
        from aristotlelib import conversation

        if _conversation is None:
            # Where the account's new projects are conversations, this one is created as one.
            with api_request.before_sending(PROJECT_NOT_CREATED):
                _conversation = await conversation.conversations_enabled()
        if _conversation:
            if read_only_files:
                listed = "\n".join(f"- {file_path}" for file_path in read_only_files)
                prompt = f"{prompt}\n\nThese files are read-only. Do not change them:\n{listed}"
            asks = agent_questions_setting != AgentQuestionsSetting.DISABLED
            return conversation.as_project(
                await conversation.Conversation.create(prompt, tar_file_path, enable_user_questions=asks)
            )
        body = json.dumps(fields)
        with ExitStack() as stack:
            files = None
            # The prompt goes in the same body: form-encoded, which only grows it, or as a part beside the archive.
            size = len(urlencode({"body": body}))
            if tar_file_path is not None:
                public_file_path = public_file_path or str(tar_file_path)
                archive = stack.enter_context(open(tar_file_path, "rb"))
                status = os.fstat(archive.fileno())
                # A file, not bytes: httpx writes a file in chunks, each within the write timeout.
                content: BinaryIO = archive
                archive_size = status.st_size
                if not stat.S_ISREG(status.st_mode):
                    # A pipe has no size to declare up front, so it is read, to one byte past the limit.
                    content = io.BytesIO(archive.read(local_file_utils.MAX_FILE_SIZE_BYTES + 1))
                    archive_size = len(content.getbuffer())
                if too_large := local_file_utils.upload_too_large(archive_size):
                    raise local_file_utils.LeanProjectError(too_large)
                size += archive_size
                files = [("input", (public_file_path, content, "application/x-tar"))]

            async with api_request.AristotleRequestClient() as client:
                # A Ctrl-C during the archive's build, which asyncio.run defers to the next wait, lands here, unsent.
                await asyncio.sleep(0)
                create_sent.set(True)
                try:
                    return await client.post(
                        f"/{cls.endpoint_prefix}",
                        data={"body": body},
                        files=files,
                        idempotency_key=str(uuid.uuid4()),
                        timeout=api_request.upload_timeout(size),
                        read=api_request.json_as(cls),
                    )
                except api_request.AristotleOutcomeUnknownError as e:
                    # TODO: send it again under its key once the server says it takes keys.
                    raise api_request.AristotleOutcomeUnknownError(
                        f"{e} If it did, the project was created, though it may take a few minutes to show up: check "
                        "`aristotle list` before submitting again.",
                        e.status_code,
                    ) from e
                except api_request.AristotleNotProcessedError as e:
                    # Only billing's refusals are not processed with a 402 or a 409.
                    advice = RUN_NOT_STARTED if e.status_code in (402, 409) else PROJECT_NOT_CREATED
                    raise api_request.AristotleNotProcessedError(f"{e} {advice}", e.status_code, e.error_code) from e

    @classmethod
    async def create_from_directory(
        cls,
        prompt: str,
        project_dir: Path | str,
        agent_questions_setting: AgentQuestionsSetting = AgentQuestionsSetting.TIMEOUT_15_MIN,
        name: str | None = None,
        block: verilog_bundle.Bundle | None = None,
        *,
        include_ignored: bool = False,
        # Private, for the CLI: as create() takes it.
        _conversation: bool | None = None,
    ) -> "Project":
        """Create a project from a directory by creating a tar.gz archive.

        Skips files Aristotle wouldn't need to process, files an ignore rule matches unless ``include_ignored`` (a
        tracked one only by a rule in one of the repository's .gitignore files; outside a git work tree, or in a folder
        git ignores, those the directory's top-level .gitignore excludes) but never ``.lake`` or
        ``local_file_utils.LEAN_BUILD_FILES``, files that local_file_utils.is_secret_path calls credentials, by name or
        by folder, result archives an earlier run saved, and files whose names aren't UTF-8; the ``aristotle`` logger
        names which tracked files but .lean ones, which credential files, which result archives and which names that
        aren't UTF-8 it left out, which folders it can't list, but for one of credentials or one holding a file of
        ``block``, without ``block``, the Verilog sources an ignore rule leaves out when none goes up but a .c or .rs
        file does, and, when a .lean file other than Lean's build files goes up, that Aristotle doesn't verify Lean.

        Args:
            prompt: Tells Aristotle what to do.
            project_dir: Path to the directory with the code to verify.
            agent_questions_setting: Whether the agent can ask questions. By default it can, and waits up to 15
                minutes for each answer; DISABLED turns questions off.
            name: The project's name, as for create().
            block: The Verilog block ``project_dir``'s ``aristotle.f`` and the command line's options describe. Every
                file it reaches goes up, at its path in the block, whatever the ignore rules, with its ``aristotle.f``,
                generated or as it is; the files its black boxes leave out don't, from the folder either, nor does
                a .v, .sv, .vh or .svh file there that declares nothing but black boxes.
            include_ignored: Upload the files an ignore rule matches too, which the ``aristotle`` logger's summary
                counts.

        Returns:
            The created Project instance.

        Raises:
            ValueError: If the prompt or the name is empty, or the path is empty or not a directory.
            LeanProjectError: If Aristotle cannot take the directory, nothing in it would go up, or without ``block``
                an ignore rule leaves out each of its Verilog sources and no .c or .rs file goes up either, git
                cannot say which files it ignores, the folder's .gitignore can't be read where it applies, or the
                archive is over local_file_utils.MAX_FILE_SIZE_BYTES.
            verilog_bundle.BundleError: If a file of ``block`` changed after it was read, or a .v, .sv, .vh or .svh
                file in ``project_dir`` that would go up declares a black box beside another design unit.
            ArchiveError: If a file can't be read, or is replaced while it is archived, or the archive written, or
                read for a conversation project: an OSError with the original's errno, strerror and filename, which it
                wraps.
        """
        validate_prompt(prompt)
        if name is not None:
            name = validate_project_name(name)
        project_dir = validate_project_dir(project_dir)
        if not os.path.isdir(project_dir):
            raise ValueError(f"Path is not a directory: {project_dir}")
        check_readable(project_dir)
        local_file_utils.check_lake_manifest_references_local_deps(project_dir)

        file_name = local_file_utils.upload_name(_folder_name(project_dir) or "project")
        with tempfile.TemporaryDirectory() as temp_dir:
            # A fixed local name: the folder's, once escaped, may be too long for a file name.
            tar_file_path = Path(temp_dir) / "project.tar.gz"
            archived = build_archive(project_dir, tar_file_path, block, include_ignored=include_ignored)
            if archived.holds_lean():
                logger.warning(LEAN_FILES_WARNING)

            logger.info(archived.summary())
            return await cls.create(
                prompt=prompt,
                tar_file_path=tar_file_path,
                public_file_path=f"{file_name}.tar.gz",
                agent_questions_setting=agent_questions_setting,
                name=name,
                _conversation=_conversation,
            )

    @classmethod
    async def list_projects(
        cls,
        pagination_key: str | None = None,
        limit: int = 30,
        status: ProjectStatus | list[ProjectStatus] | None = None,
        latest_run_status: list[TaskStatus] | None = None,
        archived: bool = False,
        organization: bool = False,
    ) -> tuple[list["Project"], str | None]:
        """List projects, ordered by creation date (most recent first).

        Args:
            pagination_key: Key to start from when paginating through projects.
            limit: Maximum number of projects to return. Must be between 1 and 100.
            status: Optional project status filter. Can be a single ProjectStatus,
                   a list of ProjectStatus values, or None for all projects.
            latest_run_status: Optional filter on the status of each project's newest task.
            archived: List only archived projects, which are otherwise left out.
            organization: List the projects of every member of your organization, each with its ``owner``, where the
                organization shares projects between its members; elsewhere Aristotle lists only yours.

        Returns:
            Tuple of list of projects and the new pagination key.
        """
        if not 1 <= limit <= 100:
            raise ValueError("Limit must be between 1 and 100")

        params: dict[str, Any] = {"pagination_key": pagination_key, "limit": limit}
        if status is not None:
            if isinstance(status, list):
                params["status"] = [s.value for s in status]
            else:
                params["status"] = status.value
        if latest_run_status is not None:
            params["latest_run_status"] = [s.value for s in latest_run_status]
        if archived:
            params["archived"] = True
        if organization:
            params["scope"] = "organization"

        async with api_request.AristotleRequestClient() as client:
            page = await cls._list_page(client, params)
        return page.projects, page.pagination_key

    @classmethod
    async def _list_page(cls, client: api_request.AristotleRequestClient, params: dict[str, Any]) -> "_ListedPage":
        """One page of the caller's projects, or with ``scope`` in ``params`` their organization's, over an open
        client."""

        def read(response: httpx.Response) -> _ListedPage:
            page = _ProjectPage.model_validate(response.json())
            projects: list[Project] = [cls.model_validate(project) for project in page.projects]
            return _ListedPage(projects, page.pagination_key, page.name, page.id_prefix)

        return await client.get(f"/{cls.endpoint_prefix}", params=params, read=read)

    @classmethod
    async def resolve_id(cls, reference: str, *, archived: bool = False) -> str:
        """Return the id of the project that a UUID, a unique id prefix or a name refers to.

        A UUID, in any case and with or without dashes, is returned in canonical form without a request.
        Anything else is looked up among the caller's projects, archived ones left out, or with ``archived`` among
        their archived ones alone: every one on a server that filters the project list by name and id prefix, and
        otherwise, or for a name too long to send as a filter, the PROJECT_LOOKUP_LIMIT most recent. It matches an id
        prefix of at least PROJECT_ID_PREFIX_MIN_LENGTH hex digits (case and dashes ignored) or an exact name, and
        failing both, a name in another case. Surrounding whitespace is ignored.

        Raises:
            AristotleNotFoundError: If no project matches; without ``archived``, after a second lookup, among archived
                projects, whose matches its message names when they are listed within 10 seconds.
            AmbiguousProjectError: If more than one project matches.
        """
        project_id, _ = await cls._resolve(reference, archived=archived)
        return project_id

    @classmethod
    async def _resolve(
        cls, reference: str, *, archived: bool = False, announce: bool = True
    ) -> tuple[str, "Project | None"]:
        """resolve_id's id, with the project as the lookup listed it; None for a UUID, which takes no request. Without
        ``announce``, the search never says it is searching."""
        reference = reference.strip()
        try:
            return validate_project_id(reference), None
        except ValueError:
            pass
        if not reference:
            raise api_request.AristotleNotFoundError("project", reference)

        digits = reference.replace("-", "").lower()
        is_hex = all(c in "0123456789abcdef" for c in digits)
        by_prefix = is_hex and len(digits) >= PROJECT_ID_PREFIX_MIN_LENGTH
        folded = reference.casefold()

        def has_prefix(project: Project) -> bool:
            return by_prefix and project.project_id.replace("-", "").lower().startswith(digits)

        listed, searched_all = await cls._candidates(reference, digits if by_prefix else None, archived, announce)
        window = None if searched_all else PROJECT_LOOKUP_LIMIT
        # A conversation is on a list of its own, which takes no filter and is slow to read. Every command reads it,
        # also one that only reads, unless the reference starts the id of a project already listed. A message makes
        # a project with tasks a conversation, so projects with one name end up on both lists, and the reference
        # then names both.
        if not any(map(has_prefix, listed)):
            # Imported here: that module imports this one.
            from aristotlelib import conversation

            kind = "archived projects" if archived else "projects"
            note = (
                f"Searching your {conversation.SEARCH_LIMIT:,} most recent {kind} for '{reference}'. "
                "A full project id needs no search."
            )
            async with _logged_if_slow(note) if announce and lookup_at_terminal.get() else nullcontext():
                found, every = await conversation.search(archived)
            # By id, should both lists hold a project, and newest first.
            both = {project.project_id: project for project in [*listed, *found]}
            listed = sorted(both.values(), key=lambda project: project.created_at, reverse=True)
            if not every:
                # The smaller window: each list was searched at least that far.
                window = conversation.SEARCH_LIMIT
        # Those the reference names: by an id prefix or their exact name, else by their name in another case.
        matches: list[Project] = []
        other_case: list[Project] = []
        for project in listed:
            name = (project.description or "").strip()
            if has_prefix(project) or (name and name == reference):
                matches.append(project)
            elif name and name.casefold() == folded:
                other_case.append(project)
        matches = matches or other_case
        if len(matches) == 1:
            return matches[0].project_id, matches[0]
        if matches:
            raise AmbiguousProjectError(reference, matches)
        short_hex = is_hex and 0 < len(digits) < PROJECT_ID_PREFIX_MIN_LENGTH
        message = _no_match_message(reference, by_prefix, short_hex, window, archived)
        if not archived:
            message += await cls._archived_match_note(reference)
        raise api_request.AristotleNotFoundError("project", reference, message=message)

    @classmethod
    async def _archived_match_note(cls, reference: str) -> str:
        """What a lookup that matched nothing adds when ``reference`` matches archived projects: the one and how to
        unarchive it, or several; nothing when none matches, or when the archived projects can't be listed within
        _ARCHIVED_MATCH_SECONDS, a search that logs only at debug level."""
        try:
            with api_request.quietly(lambda: True):
                lookup = cls._resolve(reference, archived=True, announce=False)
                project_id, _ = await asyncio.wait_for(lookup, _ARCHIVED_MATCH_SECONDS)
        except AmbiguousProjectError as e:
            lead = (
                f"{len(e.matches)} archived projects match '{reference}'. Give the full id of one, or unarchive it "
                "with `aristotle unarchive <id>`:"
            )
            return "\n" + "\n".join([lead, *_match_lines(e.matches)])
        except api_request.AristotleNotFoundError:
            return ""
        except asyncio.TimeoutError:
            logger.debug(f"Archived projects weren't listed within {_ARCHIVED_MATCH_SECONDS} s")
            return ""
        except api_request.AristotleAPIError as e:
            logger.debug(f"Archived projects couldn't be listed: {e}")
            return ""
        lead = f"Archived project {project_id} matches '{reference}'. Give its full id, or unarchive it with"
        return "\n" + shell_hint(lead, ["aristotle", "unarchive", project_id])

    @classmethod
    async def _find_tasks(cls, project_id: str, reference: str, digits: str) -> tuple[list[AgentTask], bool]:
        """The tasks among the project's TASK_LOOKUP_LIMIT most recent whose ids start with ``digits``, the hex digits of
        ``reference`` with case and dashes ignored, newest first; and whether that searched them all."""
        note = (
            f"Searching the project's {TASK_LOOKUP_LIMIT:,} most recent tasks for '{reference}'. "
            "A full task id needs no search."
        )

        async def read_page(
            client: api_request.AristotleRequestClient, pagination_key: str | None
        ) -> tuple[list[AgentTask], str | None]:
            params = {"pagination_key": pagination_key, "limit": _LOOKUP_PAGE_SIZE, "ascending": False}
            path = f"/{cls.endpoint_prefix}/{project_id}/tasks"
            page = await client.get(path, params=params, read=api_request.json_as(_TaskPage))
            return page.agent_tasks, page.pagination_key

        try:
            async with api_request.AristotleRequestClient() as client:
                tasks, searched_all = await _search(client, read_page, TASK_LOOKUP_LIMIT, note)
        except api_request.AristotleAPIError as e:
            if isinstance(e, api_request._IntermediaryError):
                raise
            if e.status_code in (403, 404):
                raise api_request.AristotleNotFoundError(cls.endpoint_prefix, project_id, e.status_code) from e
            if e.status_code == 410:
                message = f"Project {project_id} was deleted."
                raise api_request.AristotleNotFoundError(cls.endpoint_prefix, project_id, 410, message) from e
            raise
        return [task for task in tasks if task.agent_task_id.replace("-", "").lower().startswith(digits)], searched_all

    @classmethod
    async def _candidates(
        cls, name: str, id_prefix: str | None, archived: bool, announce: bool
    ) -> tuple[list["Project"], bool]:
        """_resolve's candidates, newest first, and whether they hold every match: of the caller's projects, or with
        ``archived`` their archived ones, those a server's filters by ``name`` and by ``id_prefix`` unless None keep,
        else the PROJECT_LOOKUP_LIMIT most recent. Without ``announce``, the search never says it is searching."""
        listing = {"archived": True} if archived else {}
        filters = {**listing, "name": name, "id_prefix": id_prefix}

        def reader(
            query: dict[str, Any],
        ) -> Callable[[api_request.AristotleRequestClient, str | None], Awaitable[tuple[list[Project], str | None]]]:
            async def read_page(
                client: api_request.AristotleRequestClient, pagination_key: str | None
            ) -> tuple[list[Project], str | None]:
                page = await cls._list_page(
                    client, {**query, "pagination_key": pagination_key, "limit": _LOOKUP_PAGE_SIZE}
                )
                return page.projects, page.pagination_key

            return read_page

        first: tuple[list[Project], str | None] | None = None
        # One connection for the first answer and every page after it.
        async with api_request.AristotleRequestClient() as client:
            if _filterable(name):
                answer = await cls._list_page(client, {**filters, "limit": _LOOKUP_PAGE_SIZE})
                first = (answer.projects, answer.pagination_key)
                if (answer.name, answer.id_prefix) == (name, id_prefix):
                    return await _search(client, reader(filters), first=first)
                # A server that predates the filters ignores them, and answers with its newest page, echoing neither.
                if (answer.name, answer.id_prefix) != (None, None):
                    first = None
            kind = "archived projects" if archived else "projects"
            note = (
                f"Searching your {PROJECT_LOOKUP_LIMIT:,} most recent {kind} for '{name}'. "
                "A full project id needs no search."
            )
            return await _search(client, reader(listing), PROJECT_LOOKUP_LIMIT, note if announce else None, first)

    @classmethod
    async def rename_by_id(cls, project_id: str, name: str) -> "Project":
        """Rename one of your projects.

        Args:
            project_id: The project's UUID.
            name: The new name. Surrounding whitespace is removed.

        Returns:
            The renamed Project.

        Raises:
            ValueError: If the id is not a UUID or the name is empty.
            AristotleAPIError: With status 404 if you own no project with this id.
        """
        project_id = validate_project_id(project_id)
        name = validate_project_name(name)
        async with api_request.AristotleRequestClient() as client:
            renamed = await client.post(
                f"/{cls.endpoint_prefix}/{project_id}/rename",
                json={"name": name},
                idempotent=True,
                read=api_request.json_as(cls),
            )
        return await renamed._with_run()

    async def rename(self, name: str) -> None:
        """Rename this project and update it from the server's reply; see rename_by_id."""
        self._adopt(await self.rename_by_id(self.project_id, name))

    @classmethod
    async def set_visibility_by_id(cls, project_id: str, visibility: Literal["public", "private"]) -> "Project":
        """Make one of your projects public or private. A public project opens for anyone with its link, signed in or
        not: they can view and download its files, properties and results, but only you can change it. Its link stays
        the same either way, and a run that's going carries on.

        Args:
            project_id: The project's UUID.
            visibility: ``public`` or ``private``.

        Returns:
            The Project as Aristotle's answer gives it: its visibility is the one asked for unless the answer says
            otherwise, and None where the answer doesn't say.

        Raises:
            ValueError: If the id is not a UUID or the visibility is neither ``public`` nor ``private``.
            AristotleAPIError: With status 404 if you own no project with this id.
        """
        project_id = validate_project_id(project_id)
        if visibility not in _SHARING_OF_VISIBILITY:
            raise ValueError(f"visibility must be 'public' or 'private', not {visibility!r}")
        async with api_request.AristotleRequestClient() as client:
            changed = await client.post(
                f"/{cls.endpoint_prefix}/{project_id}/share",
                json={"sharing_enabled": _SHARING_OF_VISIBILITY[visibility]},
                idempotent=True,
                read=api_request.json_as(cls),
            )
        return await changed._with_run()

    async def set_visibility(self, visibility: Literal["public", "private"]) -> None:
        """Make this project public or private and update it from the server's reply; see set_visibility_by_id."""
        self._adopt(await self.set_visibility_by_id(self.project_id, visibility))

    @classmethod
    async def archive_by_id(cls, project_id: str) -> "Project":
        """Archive one of your idle projects, or, as an admin of its organization, a member's. list_projects and
        resolve_id then leave it out unless they ask for archived projects, and its shared link keeps working.
        Unarchiving it, or sending it a prompt, brings it back.

        Args:
            project_id: The project's UUID.

        Returns:
            The archived Project.

        Raises:
            ValueError: If the id is not a UUID.
            AristotleAPIError: With status 404 if you can't archive a project with this id, or 409 while one of its runs
                is still going.
        """
        project_id = validate_project_id(project_id)
        async with api_request.AristotleRequestClient() as client:
            archived = await client.post(
                f"/{cls.endpoint_prefix}/{project_id}/archive", idempotent=True, read=api_request.json_as(cls)
            )
        return await archived._with_run()

    async def archive(self) -> None:
        """Archive this project and update it from the server's reply; see archive_by_id."""
        self._adopt(await self.archive_by_id(self.project_id))

    @classmethod
    async def unarchive_by_id(cls, project_id: str) -> "Project":
        """Unarchive one of your projects, or, as an admin of its organization, a member's, which brings it back to
        list_projects and resolve_id. A project that isn't archived stays as it is.

        Args:
            project_id: The project's UUID.

        Returns:
            The unarchived Project.

        Raises:
            ValueError: If the id is not a UUID.
            AristotleAPIError: With status 404 if you can't unarchive a project with this id.
        """
        project_id = validate_project_id(project_id)
        async with api_request.AristotleRequestClient() as client:
            unarchived = await client.post(
                f"/{cls.endpoint_prefix}/{project_id}/unarchive", idempotent=True, read=api_request.json_as(cls)
            )
        return await unarchived._with_run()

    async def unarchive(self) -> None:
        """Unarchive this project and update it from the server's reply; see unarchive_by_id."""
        self._adopt(await self.unarchive_by_id(self.project_id))

    @classmethod
    async def delete_by_id(cls, project_id: str) -> None:
        """Delete one of your projects for good, or, as an admin of its organization, a member's. Its runs and results
        go with it, and its shared link stops working. It can't be undone. Your organization's billing page still lists
        the credits its runs used.

        Args:
            project_id: The project's UUID.

        Raises:
            ValueError: If the id is not a UUID.
            AristotleAPIError: With status 404 if you can't delete a project with this id, or 409 while one of its runs
                is still going.
        """
        project_id = validate_project_id(project_id)
        async with api_request.AristotleRequestClient() as client:
            try:
                await client.delete(f"/{cls.endpoint_prefix}/{project_id}")
            except api_request.AristotleAPIError as e:
                failure = e
            else:
                return
        if failure.status_code != 404 or isinstance(failure, api_request._IntermediaryError):
            raise failure
        # A delete sent again after a lost reply is refused with a 404 once the first one went through, and the project
        # then reads 410.
        try:
            await cls.from_id(project_id)
        except api_request.AristotleNotFoundError as e:
            if e.status_code == 410:
                return
        raise failure

    async def delete(self) -> None:
        """Delete this project for good; see delete_by_id."""
        await self.delete_by_id(self.project_id)

    async def ask(
        self,
        prompt: str,
        files: list[Path | str] | None = None,
        agent_questions_setting: AgentQuestionsSetting = AgentQuestionsSetting.TIMEOUT_15_MIN,
        *,
        project_dir: Path | str | None = None,
        send_folder: bool = False,
        include_ignored: bool = False,
        block: verilog_bundle.Bundle | None = None,
    ) -> AgentTask:
        """Send a prompt to the project.

        Args:
            prompt: The prompt to send.
            files: Optional local file paths, relative to cwd or absolute. Only allowed when the project is idle.
            agent_questions_setting: Whether the agent can ask questions. By default it can, and waits up to 15
                minutes for each answer; DISABLED turns questions off. A running task keeps its own setting.
            project_dir: The local project root, cwd by default. Files keep their paths relative to this root;
                selecting fewer files never changes it. Files outside it, also through links, are refused.
            send_folder: Send the whole ``project_dir`` folder instead of files, only when the project is idle, its
                files picked as create_from_directory picks them, taking only ``block``'s black boxes: each replaces
                the project's file at the same path or is added, and the project's other files stay.
            include_ignored: With ``send_folder``, upload the files an ignore rule matches too.
            block: With ``send_folder``, the Verilog block that the folder's ``aristotle.f`` describes, of which only
                the black boxes apply: the files they leave out stay out, as create_from_directory leaves them out.

        Returns:
            The agent task that was prompted; with ``send_folder``, its ``files_applied`` counts the folder's files the
            server applied.

        Raises:
            ValueError: Before anything is sent, if the prompt is empty, the file selection cannot be uploaded
                under project_dir, send_folder comes without project_dir or with files, the folder is empty or not a
                directory, or include_ignored or ``block`` comes without send_folder; or if files or the folder come
                while the project runs a task.
            LeanProjectError: If Aristotle cannot take the folder send_folder sends, as for create_from_directory.
            verilog_bundle.BundleError: If a .v, .sv, .vh or .svh file in that folder declares one of ``block``'s
                black boxes beside another design unit.
            ArchiveError: If a file of that folder can't be read, or is replaced while it is archived, or the archive
                written; for a conversation project, also if one of ``files`` can't be read, or the archive's folder
                made or the archive read.
            FolderNotAppliedError: If the server started the task without applying that folder.
        """
        validate_prompt(prompt)
        folder = None
        if send_folder:
            if project_dir is None:
                raise ValueError("send_folder needs project_dir, the folder to send")
            if files is not None:
                raise ValueError("send_folder sends the whole folder, so it takes no files")
            folder = validate_project_dir(project_dir)
            if not os.path.isdir(folder):
                raise ValueError(f"Path is not a directory: {folder}")
            check_readable(folder)
            local_file_utils.check_lake_manifest_references_local_deps(folder)
        elif include_ignored:
            raise ValueError("include_ignored needs send_folder, which sends the folder whose ignored files it uploads")
        elif block is not None:
            raise ValueError("block needs send_folder, which sends the folder whose files its black boxes leave out")
        # Read once: the check and the upload both go through it.
        files = list(files or [])
        uploads = (
            continuation_uploads(files, project_dir=project_dir)
            if files or (project_dir is not None and folder is None)
            else []
        )
        if self.conversation:
            # Imported here: that module imports this one.
            from aristotlelib.cli import conversation

            # The project keeps the questions setting it was created with.
            await conversation.send(self, prompt, uploads, folder, block, include_ignored=include_ignored)
            return (await conversation.read(self.project_id))[0]

        data = {
            "prompt": prompt,
            "agent_questions_setting": str(agent_questions_setting.value),
        }

        with ExitStack() as stack:
            if folder is not None:
                # Before any request, so that a folder Aristotle can't take stops with nothing sent.
                archive_path = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "project.tar.gz"
                archived = build_archive(folder, archive_path, block, include_ignored=include_ignored, follow_up=True)
            if files or folder is not None:
                with api_request.before_sending(PROMPT_NOT_SENT):
                    await self.refresh()
                if self.status != ProjectStatus.IDLE:
                    sent = "send_folder" if folder is not None else "files"
                    raise ValueError(files_refused_while_running(self.project_id, sent))

            files_data: list[tuple[str, tuple[Any, ...]]] = []
            # The prompt goes in the same body, as a part beside the files.
            size = len(prompt.encode())
            for file_path, name in uploads:
                f = stack.enter_context(open(file_path, "rb"))
                size += os.fstat(f.fileno()).st_size
                files_data.append(("files", (name, f, "application/octet-stream")))
            if folder is not None:
                logger.info(archived.summary())
                if (note := filelist_note(archived, block)) is not None:
                    logger.info(note)
                archive = stack.enter_context(open(archive_path, "rb"))
                size += os.fstat(archive.fileno()).st_size
                name = local_file_utils.upload_name(_folder_name(folder) or "project")
                files_data.append(("archive", (f"{name}.tar.gz", archive, "application/gzip")))

            async with api_request.AristotleRequestClient() as client:
                try:
                    # httpx uses multipart when both data and files are provided
                    task, response = await client.post(
                        f"/{self.endpoint_prefix}/{self.project_id}/ask",
                        data=data,
                        files=files_data if files_data else [("_", (None, ""))],
                        idempotency_key=str(uuid.uuid4()),
                        timeout=api_request.upload_timeout(size),
                        read=lambda response: (AgentTask.model_validate(response.json()), response),
                    )
                except api_request.AristotleOutcomeUnknownError as e:
                    # TODO: send it again under its key once the server says it takes keys.
                    raise api_request.AristotleOutcomeUnknownError(
                        f"{e} If it did, the prompt was sent, though its task may take a few minutes to show up: "
                        f"check `aristotle tasks {self.project_id}` before sending it again.",
                        e.status_code,
                    ) from e
                except api_request.AristotleNotProcessedError as e:
                    raise api_request.AristotleNotProcessedError(
                        f"{e} {PROMPT_NOT_SENT}", e.status_code, e.error_code
                    ) from e
            if folder is not None:
                task._files_applied = _files_applied(response)
                if task._files_applied is None:
                    raise FolderNotAppliedError(folder, task)
            return task

    async def get_files(self, destination: Path | str | None = None) -> Path:
        """Download the project files.

        Args:
            destination: Where to save the archive, making missing directories and overwriting a file. A
                directory, or a string ending in a path separator, gets it under its default name; so does the
                current directory if None.

        Returns:
            Path to the downloaded file

        Raises:
            ProjectHasNoFilesError: If the project has no files yet.
            OSError: If the archive could not be saved.
        """
        await self.refresh()
        if self.has_files:
            endpoint = f"/{self.endpoint_prefix}/{self.project_id}/result"
        elif self.has_input:
            endpoint = f"/{self.endpoint_prefix}/{self.project_id}/input"
        else:
            raise ProjectHasNoFilesError(f"Project {self.project_id} has no files to download yet.")

        async with api_request.AristotleRequestClient() as client:
            response = await client.get(endpoint)

        # After the client has closed: nothing awaits between the archive's save and the return.
        if destination is None or _names_directory(destination):
            path = Path(destination or ".") / self._archive_name(response.headers.get("content-disposition", ""))
        else:
            path = Path(destination)

        path.parent.mkdir(parents=True, exist_ok=True)
        _write_whole(path, response.content)
        return path

    def _archive_name(self, content_disposition: str) -> str:
        """The server's file name for the archive, else one from the project's name or id, as a single safe name."""
        if "filename=" in content_disposition:
            name = content_disposition.split("filename=")[1].strip('"')
        elif self.description:
            name = f"{self.description[:50]}_aristotle.tar.gz"
        else:
            name = f"{self.project_id}_aristotle.tar.gz"
        return _safe_file_name(name) or f"{self.project_id}_aristotle.tar.gz"

    async def save_files(
        self, file_paths: Iterable[str], folder: Path | str
    ) -> AsyncGenerator[tuple[str, Path | None], None]:
        """Download each of ``file_paths``, paths in the project such as a declaration's ``artifact_paths``, from its
        current output, else its input, in order and over one connection, and save it where saved_path() says, making
        missing folders and replacing a file there; yield each with where it was saved, or None when the project has no
        file there.

        Raises:
            ValueError: If saved_path() refuses a path, checked before its request and again before its write.
            AristotleNotFoundError: If the project can't be seen.
            AristotleAPIError: If a file could not be downloaded, a 404 that comes as an HTML page included.
            OSError: If a file could not be saved.
        """
        endpoint = f"/{self.endpoint_prefix}/{self.project_id}/file/download"
        async with api_request.AristotleRequestClient() as client:
            for file_path in file_paths:
                saved_path(folder, file_path)
                content: bytes | None = None
                try:
                    content = (await client.get(endpoint, params={"file_path": file_path})).content
                except api_request.AristotleAPIError as e:
                    if e.status_code == 403 and not isinstance(e, api_request._IntermediaryError):
                        raise api_request.AristotleNotFoundError(self.endpoint_prefix, self.project_id, 403) from e
                    if e.status_code != 404 or isinstance(e, api_request._IntermediaryError):
                        raise
                if content is None:
                    yield file_path, None
                    continue
                # Links may have changed while the file downloaded.
                target = saved_path(folder, file_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                _write_whole(target, content)
                yield file_path, target

    async def get_declarations(self, declaration_type: DeclarationType | None = None) -> list[Declaration]:
        """Return this project's declarations, optionally filtered by type: most recently updated first, or a
        conversation's as Conversation.get_properties() gives them."""
        if self.conversation:
            # Imported here: that module imports this one.
            from aristotlelib.cli import conversation

            return await conversation.declarations(self.project_id, declaration_type)
        return await Declaration.list_all_for_project(self.project_id, declaration_type=declaration_type)

    async def get_tasks(
        self, pagination_key: str | None = None, limit: int = 10, newest_first: bool = True
    ) -> tuple[list[AgentTask], str | None]:
        """List project tasks, ordered by creation date.

        Args:
            pagination_key: Key to start from when paginating through tasks.
            limit: Maximum number of tasks to return. Must be between 1 and 100.
            newest_first: If true, shows most recent tasks first. If false, shows the oldest first.

        Returns:
            Tuple of list of tasks and the new pagination key.
        """
        if not 1 <= limit <= 100:
            raise ValueError("Limit must be between 1 and 100")
        if self.conversation:
            # Imported here: that module imports this one.
            from aristotlelib.cli import conversation

            # A conversation's work reads as one task.
            return [(await conversation.read(self.project_id, self.read_only))[0]], None

        params: dict[str, Any] = {"pagination_key": pagination_key, "limit": limit, "ascending": not newest_first}
        async with api_request.AristotleRequestClient() as client:
            path = f"/{self.endpoint_prefix}/{self.project_id}/tasks"
            page = await client.get(path, params=params, read=api_request.json_as(_TaskPage))
        return page.agent_tasks, page.pagination_key


class _ProjectPage(pydantic.BaseModel):
    projects: list[dict[str, Any]]
    pagination_key: str | None = None
    name: str | None = None
    id_prefix: str | None = None


class _ListedPage(NamedTuple):
    """A page of the project list, with the ``name`` and ``id_prefix`` filters the server says it applied: None for
    each it didn't, and from a server that predates them."""

    projects: list[Project]
    pagination_key: str | None
    name: str | None
    id_prefix: str | None


class _TaskPage(pydantic.BaseModel):
    agent_tasks: list[AgentTask]
    pagination_key: str | None = None
