"""The default name of the project a CI run creates."""

import dataclasses
import functools
import logging
import re
import unicodedata
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit

from aristotlelib import local_file_utils
from aristotlelib.ci import context, scope
from aristotlelib.ci.manifest import MANIFEST_NAME
from aristotlelib.printable import escape_controls

logger = logging.getLogger("aristotle")

GIT_TIMEOUT_SECONDS = 5
"""Longest each git call made for the name may take; a part git cannot give in time is left out."""

MAX_GLOBS_IN_NAME = 3

MAX_NAME_CHARS = 200
"""The most characters Aristotle takes in a project's name, counted as it counts them: code points, without the
whitespace around the name."""

ELLIPSIS = "…"

_PARTS, _COMMIT = range(2)
"""The tiers of a name's parts, cut in this order: every part but the commit, then the commit."""

_JOINERS = re.compile(
    "[\u0e33\u0eb3\u1160-\u11ff\u200c\u200d\ud7b0-\ud7ff\uff9e\uff9f\U00016d63\U00016d67-\U00016d6a"
    "\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]"
)
"""Characters besides combining marks that a cut keeps with the one before them: the Thai and Lao vowel sign am, a
decomposed Hangul syllable's vowel and final, the zero-width non-joiner and joiner, a halfwidth voiced sound mark, a
Kirat Rai vowel sign, an emoji modifier and a tag."""

_REGIONAL_INDICATOR = re.compile("[\U0001f1e6-\U0001f1ff]")
"""Half of a flag."""


@dataclasses.dataclass(frozen=True)
class Run:
    """What a run checks, as its project's name says: ``kind``, then a manifest's ``path`` or a review's ``globs``."""

    kind: str
    path: str | None = None
    globs: tuple[str, ...] = ()


def _git(root: Path, *args: str) -> str | None:
    """The stripped output of a read-only git command, or None when it fails or prints nothing."""
    try:
        output = scope._run_git(root, *args, timeout=GIT_TIMEOUT_SECONDS).strip()
    except scope.ScopeError as e:
        logger.debug(f"Naming the project without git {' '.join(args)}: {e}")
        return None
    return output or None


def repository_name(remote_url: str) -> str | None:
    """The last segment of a git remote's path, less ``.git``; never its user, password or host."""
    # A remote helper's <transport>::<address>; the address is a URL, or an ext:: command line.
    remote_url = re.sub(r"^[A-Za-z][A-Za-z0-9+.-]*::", "", remote_url)
    if "://" in remote_url:
        try:
            path = unquote(urlsplit(remote_url).path)
        except ValueError:
            # Newer urlsplit refuses a bracketed host that is not an IP address, as in git's ssh://[host]:port/path.
            path = unquote(re.sub(r"^[^/?#]*|[?#].*", "", remote_url.split("://", 1)[1], flags=re.DOTALL))
    elif re.match(r"[^/\\]*:", remote_url) and not re.match(r"[A-Za-z]:[/\\]", remote_url):
        # scp-like syntax, [user@]host:path, where git skips a bracketed host as [host:port] or user@[::1] first; a
        # Windows drive letter is a local path.
        start = remote_url.find("@[") + 1
        end = remote_url.find("]", start) if remote_url.startswith("[", start) else 0
        path = remote_url[max(end, 0) :].partition(":")[2]
    else:
        path = remote_url
    name = re.split(r"[/\\]", path.rstrip("/\\"))[-1].removesuffix(".git")
    return name or None


def _repository(root: Path, build: context.CIContext) -> str:
    """Origin's repository name, else the CI system's, else the name of the checkout's top folder."""
    url = _git(root, "remote", "get-url", "origin")
    if url and (name := repository_name(url)):
        return name
    if build.repo_slug and (name := build.repo_slug.rstrip("/").rsplit("/", 1)[-1]):
        return name
    toplevel = _git(root, "rev-parse", "--show-toplevel")
    return Path(toplevel).name if toplevel else root.name


def _revision(root: Path, build: context.CIContext) -> tuple[str | None, str | None]:
    """The branch the CI system reports, else git's current one, and HEAD's short commit, with ``+changes`` when a
    tracked file under ``root`` differs from it, staged or not, as the upload then does; either may be missing. Where
    HEAD is GitHub's merge of a pull request into its base, the commit is the pull request's head, as long. Submodules,
    which the upload leaves out, don't count; tracked files it leaves out otherwise, such as a credential file or one
    an ignore rule holds back, still do."""
    branch = build.branch or _git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    commit = _git(root, "rev-parse", "--short", "HEAD")
    if (
        commit
        and build.pull_request_head
        and build.commit_sha
        and _git(root, "rev-parse", "HEAD") == build.commit_sha.lower()
    ):
        commit = build.pull_request_head[: len(commit)]
    # status, not diff: diff rewrites the index under its lock, which a timeout's kill would leave behind. Without
    # renames: only whether there is a change matters, and pairing many of them up can take longer than the timeout.
    status = ("-c", "status.renames=false", "--no-optional-locks", "status", "--porcelain", "--untracked-files=no")
    if commit and _git(root, *status, "--ignore-submodules=all", "--", local_file_utils.git_pathspec(root)):
        logger.info(f"Checking uncommitted changes, so the project's name says {commit}+changes.")
        commit += "+changes"
    return branch, commit


def default_name(root: Path, build: context.CIContext, prefix: str, run: Run) -> str:
    """``<repository>[/<prefix>]: <run> @ <branch> <commit>``, without the parts git and the CI system don't give, in
    at most MAX_NAME_CHARS characters: a longer one lists fewer of a review's globs while that shortens it, then is cut
    as _fitted cuts it."""
    repository = _repository(root, build)
    folder = prefix.strip("/")
    branch, commit = _revision(root, build)

    def name(listed: int, cuts: dict[int, int]) -> str:
        def cut(tier: int, text: str) -> str:
            return _cut(text, cuts.get(tier))

        text = cut(_PARTS, repository) + (f"/{cut(_PARTS, folder)}" if folder else "") + f": {run.kind}"
        if run.path is not None:
            text += f" {cut(_PARTS, run.path)}"
        if listed:
            text += " " + ", ".join(cut(_PARTS, glob) for glob in run.globs[:listed])
        if len(run.globs) > listed:
            text += f" and {len(run.globs) - listed} more"
        revision = [cut(tier, part) for tier, part in ((_PARTS, branch), (_COMMIT, commit)) if part]
        return f"{text} @ {' '.join(revision)}" if revision else text

    def length(listed: int) -> int:
        return len(name(listed, {}).strip())

    listed = min(len(run.globs), MAX_GLOBS_IN_NAME)
    while listed > 1 and length(listed) > MAX_NAME_CHARS and length(listed - 1) < length(listed):
        listed -= 1
    return _fitted(functools.partial(name, listed))


def _fitted(name: Callable[[dict[int, int]], str]) -> str:
    """``name``, given the length each tier's parts are cut to, without the whitespace around it: uncut if that fits in
    MAX_NAME_CHARS, else with the tiers cut in turn until it fits, each to the longest length at which it does, or to
    ELLIPSIS alone if none."""
    cuts: dict[int, int] = {}

    def fits() -> bool:
        return len(name(cuts).strip()) <= MAX_NAME_CHARS

    # No part is longer than the whole name before its whitespace is dropped.
    longest = len(name(cuts))
    for tier in (_PARTS, _COMMIT):
        if fits():
            break
        low, high = 1, longest
        while low < high:
            cuts[tier] = (low + high + 1) // 2
            if fits():
                low = cuts[tier]
            else:
                high = cuts[tier] - 1
        cuts[tier] = low
    return name(cuts).strip()


def _cut(text: str, length: int | None) -> str:
    """``text`` escaped, if that takes at most ``length`` characters or there is no ``length``; else as many of its first
    characters, with what joins them, as fit in ``length`` with ELLIPSIS after them, less the whitespace before it."""
    # A byte of a path or branch that isn't UTF-8 becomes \xNN, as the API takes only Unicode text.
    escaped = escape_controls(text)
    if length is None or len(escaped) <= length:
        return escaped
    kept: list[str] = []
    room = length - len(ELLIPSIS)
    for cluster in _clusters(text.replace("\r\n", "\n")):
        shown = escape_controls(cluster)
        if len(shown) > room:
            break
        kept.append(shown)
        room -= len(shown)
    return "".join(kept).rstrip() + ELLIPSIS


def _clusters(text: str) -> Iterator[str]:
    """``text`` in the pieces a cut may fall between: each character with the combining marks and _JOINERS after it,
    the character a zero-width joiner or a virama joins to it, or a flag's two regional indicators, paired from the first
    in a row."""
    start = indicators = 0
    for index in range(1, len(text)):
        previous, character = text[index - 1], text[index]
        indicators = indicators + 1 if _REGIONAL_INDICATOR.match(previous) else 0
        if not (
            unicodedata.category(character).startswith("M")
            or _JOINERS.match(character)
            or previous == "\u200d"
            or (unicodedata.combining(previous) == 9 and unicodedata.category(character) == "Lo")
            or (indicators % 2 == 1 and _REGIONAL_INDICATOR.match(character))
        ):
            yield text[start:index]
            start = index
    yield text[start:]


def validate_length(name: str) -> str:
    """``name``; raise ValueError if it has more than MAX_NAME_CHARS characters, which Aristotle refuses."""
    if len(name) > MAX_NAME_CHARS:
        raise ValueError(f"Project name can have at most {MAX_NAME_CHARS} characters; this one has {len(name):,}")
    return name


def ci_run(root: Path, manifest_path: Path) -> Run:
    """``ci``, with the manifest's path under ``root``, or its file name outside it, unless it is the default one."""
    path = manifest_path.resolve()
    if path == root / MANIFEST_NAME:
        return Run("ci")
    try:
        return Run("ci", path.relative_to(root).as_posix())
    except ValueError:
        return Run("ci", path.name)


def review_run(scope_name: scope.Scope, paths: list[str] | None) -> Run:
    """``review <scope>``, with ``paths``, of which a name lists at most the first MAX_GLOBS_IN_NAME."""
    return Run(f"review {scope_name}", globs=tuple(paths or ()))
