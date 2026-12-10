"""The line a command ends with when Aristotle names a newer release of the CLI than this one."""

import contextlib
import json
import logging
import os
import re
import sys
import tomllib
from datetime import datetime, timedelta, timezone

from aristotlelib import api_request, credentials, shell
from aristotlelib.ci import context
from aristotlelib.cli.version import get_version, release_numbers

logger = logging.getLogger("aristotle")

STATE_FILENAME = "update-notice.json"
"""The file in the CLI's config folder, beside the credentials, that records when the notice last showed."""
INTERVAL = timedelta(days=1)
"""The least time between two notices on one machine."""
SILENCE_VARIABLE = "ARISTOTLE_NO_UPDATE_NOTICE"
"""Turns the notice off wherever it is set to anything but 0 or false, as the Docker image sets it."""

_OWN_VERSION = re.compile(
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)(?P<pre>(?:a|b|rc)[0-9]+)?(?P<post>\.post[0-9]+)?(?P<dev>\.dev[0-9]+)?"
)
"""A version as PEP 440 normalizes it, without the epoch or local label that this package's versions never have."""

_INDEX_REQUIREMENT_KEYS = frozenset({"name", "specifier", "index", "extras", "marker"})
"""The keys of a uv tool's receipt for a requirement taken from a package index; a path, git or URL one has its own."""

_HARMLESS_OPTIONS = frozenset(
    {"prerelease", "index-strategy", "keyring-provider", "link-mode", "compile-bytecode", "index-url", "find-links"}
)
"""The options of a uv tool's receipt that `uv tool upgrade` replays without holding the tool back, the default index the
user chose among them, which `uv tool install` would leave out; any other, such as a date limit, a lowest resolution or
an extra index, may."""


def newer_release(latest: str, own: str) -> bool:
    """Whether ``latest``, a final release, is newer than ``own``, this CLI's version, by their release numbers, a
    pre-release or development version such as 3.7.0rc1 counting as older than its release; False when either can't
    be read."""
    match = _OWN_VERSION.fullmatch(own)
    latest_numbers = release_numbers(latest)
    own_numbers = None if match is None else release_numbers(match["release"])
    if match is None or latest_numbers is None or own_numbers is None:
        return False
    if latest_numbers != own_numbers:
        return latest_numbers > own_numbers
    # A development version of a post-release follows its release.
    return match["pre"] is not None or (match["dev"] is not None and match["post"] is None)


def _prerelease(own: str) -> bool:
    """Whether ``own`` is a pre-release or development version, such as 3.8.0rc1 or 3.8.0.dev0."""
    match = _OWN_VERSION.fullmatch(own)
    return match is not None and (match["pre"] is not None or match["dev"] is not None)


def _upgradable() -> bool:
    """Whether `uv tool upgrade aristotlelib` can take this uv tool to a newer release: it is aristotlelib's, from a
    package index, without a version or with lower bounds alone, with no constraint or override, and with no option but
    _HARMLESS_OPTIONS, the highest resolution, a default index, and extra indexes under unsafe-best-match; False for a
    receipt that can't be read."""
    try:
        with open(os.path.join(sys.prefix, "uv-receipt.toml"), "rb") as file:
            receipt = tomllib.load(file)
    except (OSError, ValueError, RecursionError):
        return False
    tool = receipt.get("tool")
    if not isinstance(tool, dict):
        return False
    options = tool.get("options", {})
    if tool.get("constraints") or tool.get("overrides") or not isinstance(options, dict):
        return False
    others = options.keys() - {"resolution", "index", "extra-index-url"}
    if not others <= _HARMLESS_OPTIONS or options.get("resolution", "highest") != "highest":
        return False
    indexes = options.get("index", [])
    if not isinstance(indexes, list) or not all(isinstance(entry, dict) for entry in indexes):
        return False
    # uv reads an index other than the default first and, unless the strategy is unsafe-best-match, takes the tool's
    # versions from it alone once it has any.
    extra = options.get("extra-index-url") or any(entry.get("default") is not True for entry in indexes)
    if extra and options.get("index-strategy") != "unsafe-best-match":
        return False
    requirements = tool.get("requirements")
    # uv writes the tool's own package first, then those --with and --with-executables-from add.
    requirement = requirements[0] if isinstance(requirements, list) and requirements else None
    if not isinstance(requirement, dict) or requirement.get("name") != "aristotlelib":
        return False
    specifier = requirement.get("specifier")
    if not requirement.keys() <= _INDEX_REQUIREMENT_KEYS or not isinstance(specifier, str | None):
        return False
    return specifier is None or all(clause.strip().startswith(">") for clause in specifier.split(","))


def upgrade_command(latest: str, own: str) -> str:
    """The command that upgrades this CLI, of version ``own``, to ``latest``, as it was installed: as a uv tool, by
    `uv tool install` for a pre-release and wherever `uv tool upgrade aristotlelib` might not move it, as pinned, held
    back or another package's tool; with pipx; or else with pip, run by this environment's Python."""
    if os.path.isfile(os.path.join(sys.prefix, "uv-receipt.toml")):
        if _upgradable() and not _prerelease(own):
            return "uv tool upgrade aristotlelib"
        return f'uv tool install "aristotlelib>={latest}"'
    if os.path.isfile(os.path.join(sys.prefix, "pipx_metadata.json")):
        return "pipx upgrade aristotlelib"
    return f"{shell.program_word(sys.executable or 'python')} -m pip install --upgrade aristotlelib"


def notice() -> str | None:
    """The line naming the newest release an answer named, if newer than this CLI, and the command that upgrades to it;
    None in library use, for `aristotle ci` and `aristotle review`, in CI, as `CI` or a CI system's own variables say,
    and where SILENCE_VARIABLE turns it off."""
    latest = api_request.latest_cli_version()
    if (
        latest is None
        or api_request.surface() != "cli"
        or context.turned_on("CI")
        or context.detect_system() != context.CISystem.LOCAL
        or context.turned_on(SILENCE_VARIABLE)
    ):
        return None
    own = get_version()
    if not newer_release(latest, own):
        return None
    return f"Aristotle CLI {latest} is out (you have {own}). Update with: {upgrade_command(latest, own)}"


def _shown_within_interval(now: datetime) -> bool:
    """Whether the state file records a notice in the INTERVAL before ``now``; a file that can't be read records none."""
    try:
        state = json.loads((credentials.config_dir() / STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    shown_at = state.get("shown_at") if isinstance(state, dict) else None
    try:
        shown = datetime.fromisoformat(shown_at) if isinstance(shown_at, str) else None
    except ValueError:
        return False
    return shown is not None and shown.tzinfo is not None and timedelta(0) <= now - shown < INTERVAL


def _record(now: datetime) -> None:
    """Record ``now`` in the state file as when the notice last showed; raises OSError if it can't be written."""
    folder = credentials.config_dir()
    # Made as the credentials file's folder is: private, and on Windows under %APPDATA%'s access list.
    folder.mkdir(mode=0o777 if os.name == "nt" else 0o700, parents=True, exist_ok=True)
    (folder / STATE_FILENAME).write_text(json.dumps({"shown_at": now.isoformat()}) + "\n", encoding="utf-8")


def show() -> None:
    """Log notice(), at most once in INTERVAL as the state file records it, or after every command where that file
    can't be written."""
    line = notice()
    if line is None:
        return
    now = datetime.now(timezone.utc)
    if _shown_within_interval(now):
        return
    with contextlib.suppress(OSError):
        _record(now)
    logger.info(line)
