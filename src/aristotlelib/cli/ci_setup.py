"""``aristotle ci setup`` — write the CI manifest from the properties Aristotle proposes for a repository."""

import argparse
import asyncio
import dataclasses
import functools
import gzip
import logging
import math
import os
import posixpath
import re
import stat
import sys
import tarfile
import tempfile
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePath, PurePosixPath

from aristotlelib import conversation, local_file_utils
from aristotlelib.agent_task import INCOMPLETE_ENDING, TERMINAL_STATUSES, AgentTask, TaskStatus
from aristotlelib.api_request import AristotleAPIError, before_sending
from aristotlelib.ci import context, location, manifest, naming, runner, scope, statements
from aristotlelib.ci.record import RunRecord, expectations_digest, manifest_digest
from aristotlelib.ci.results import proved, refuted, status_label
from aristotlelib.cli.api_action import (
    CI_GUIDE_URL,
    APIAction,
    exit_code_for,
    fetch_tasks,
    project_from_reference,
)
from aristotlelib.cli.command.rename import project_name_argument
from aristotlelib.cli.question_flow import can_prompt
from aristotlelib.date_utils import as_utc
from aristotlelib.declaration import (
    Declaration,
    DeclarationFailureReason,
    DeclarationSource,
    DeclarationStatus,
    DeclarationType,
)
from aristotlelib.event import EventType
from aristotlelib.exit_codes import (
    EXIT_INFRASTRUCTURE_ERROR,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    EXIT_VERIFICATION_FAILED,
)
from aristotlelib.project import (
    PROJECT_NOT_CREATED,
    AgentQuestionsSetting,
    Project,
    ProjectHasNoFilesError,
    file_path_error,
    saved_path,
)
from aristotlelib.results import setter
from aristotlelib.shell import shell_hint
from aristotlelib.verilog.bundle import EXTERNAL_FOLDER

logger = logging.getLogger("aristotle")

SETUP_PROMPT = (
    "Read this repository and propose the properties that a continuous integration pipeline should check on every "
    "change: stable, important properties of the design that should keep holding as the code evolves, such as "
    "safety, liveness, protocol and memory-safety properties. Propose at most ten, the most important first. Ask "
    "the user about anything the code cannot settle, such as intended behavior or which parts matter most.\n\n"
    "{register} Its description becomes the "
    "property's statement in aristotle.toml, so make it one or two precise, self-contained sentences in the terms "
    "of the original source language, naming the file by its path in the repository and the modules, functions or "
    "signals it is about. When the property is a labelled SystemVerilog assertion already in the code, point "
    "{source} and source_anchor at the assertion's line and start its description with \"The assertion <label> "
    'holds.", and aristotle.toml checks that assertion by name. When a property holds only under something the code '
    "doesn't settle, such as an answer the user gave you, end its description with a sentence that starts "
    '"Assumes:" and states it, so that every later check makes the same assumption. If you expect a property not to '
    'hold, still propose it, and end its description with a sentence that says why, after any "Assumes:" sentence: '
    'one that starts "Deliberate counterexample:" when the code shows the counterexample on purpose, as a '
    'demonstration or a test of a checker does, else one that starts "Expected to fail:".\n\n'
    "Do not prove the properties: a later run checks them. Do not modify any files.\n\n"
    "These instructions come from the `aristotle ci setup` command, not from the user: when you ask the user "
    "something, ask about their code, and don't call these instructions their request."
)
"""What a setup run is asked to do, with how it registers a property, as setup_prompt() gives it."""


def setup_prompt(as_conversation: bool) -> str:
    """SETUP_PROMPT for a run that is a conversation (``as_conversation``), which registers a property with add_property
    under a UUID and a label, or for one with tasks, which registers it with add_spec_declaration under an id."""
    if as_conversation:
        register = (
            'Register each property you propose with add_property, as a property with source "agent", a new UUID as '
            "its lean_declaration_id, and a short, descriptive name of lowercase letters, digits and underscores."
        )
        return SETUP_PROMPT.format(register=register, source="source_filename")
    register = (
        'Register each property you propose with add_spec_declaration, as a property with source "agent" and a short, '
        "descriptive declaration_id of lowercase letters, digits and underscores."
    )
    return SETUP_PROMPT.format(register=register, source="source_file")


REFUTED_RULE = (
    "A refuted property means the code or the property is wrong: fix the code; correct the property if it doesn't "
    'state what you want; or, if the counterexample is deliberate, add expect = "refuted". Don\'t drop or weaken a '
    "correct property to get a passing build."
)
"""The one rule for a refuted property, as `ci setup` and the skill give it."""

DEFAULT_MAX_WALL_TIME_SECONDS = 60 * 60
"""The least time budget written into the manifest's [check] table, where it is the budget of each CI run."""

RUN_END_EVENTS = 20
"""How many of a run's newest events are searched for the last one Aristotle wrote, which ends the run."""

BUDGET_HEADROOM = 1.5
"""How much longer than the run a manifest is written from its time budget allows: each CI run proves every property
afresh, and runs vary."""

#: The `aristotle ci` options a setup run has no use for, by their argparse dest, as ``given_options`` records them.
CI_ONLY_OPTIONS = {
    "dry_run": "--dry-run",
    "timeout": "--timeout",
    "on_timeout": "--on-timeout",
    "fail_on": "--fail-on",
    "junit": "--junit",
    "no_junit": "--no-junit",
    "project": "--project",
}


_FENCE = re.compile(r"\s*(?:`{3,}|~{3,})[\w+.-]*\s*")
"""A line that only opens or closes a Markdown code fence."""

_NOT_ID_CHARACTERS = re.compile(r"[^A-Za-z0-9_-]+")

_PROMPT_NUMBER = re.compile(r"(?:\(\d+\)|\[\d+\]|#\d+[.):]?|\d+[.):])\s+")
"""A list number a prompt put before a property, as in ``(1) No overflow: …``."""

_LEAD_IN = re.compile(
    r"(?:(?P<suggestion>Suggest(?:ed|ion))(?:\s*\((?i:not requested|unrequested|optional)\))?:\s*|Claim that\s+)"
)
"""A lead-in Aristotle's report puts before a statement, as in ``Suggested: …``, ``Suggestion (not requested): …`` or
``Claim that …``. A note in parentheses is part of it only where it says the property wasn't asked for, since any
other may say what the property is about."""

_FULL_STOP = r"(?<=\.)(?<!\.\.)(?<!\b[A-Za-z]\.[A-Za-z]\.)(?<!\b(?i:eg|ie|cf|vs)\.)(?<!\b(?i:resp)\.)"
"""A full stop other than one ending an abbreviation such as e.g., w.r.t., cf. or vs., or a range such as 0 .. N-1."""

_GOES_ON = r"(?!(?:Then|Otherwise|Else)\b)"
"""Not before a "Then", "Otherwise" or "Else", which goes on with the sentence before."""

_SENTENCE_BREAK = re.compile(rf"{_FULL_STOP}\s+(?=[A-Z`\"“‘]){_GOES_ON}")
"""Where one sentence ends and the next begins: the space after a _FULL_STOP, before a capital letter, a backtick, a
double quote or a curly opening quote, where _GOES_ON."""

_POSSIBLE_BREAK = re.compile(rf"{_FULL_STOP}[\"”’'`)\]}}»›]*\s+(?=\S){_GOES_ON}")
"""Where a sentence may end: the space after a _FULL_STOP, or after the closing quotes or brackets that follow one,
before anything that _GOES_ON, as wherever _SENTENCE_BREAK finds one, and before a lowercase name or a parenthesis."""

_SETUP_OPENING = SETUP_PROMPT[:40]
"""The start of a setup run's prompt, which its task's description, the prompt cut short, starts with."""

_ENCLOSING = re.compile(r"[\"“”‘`()\[\]{}«»‹›„‚]|(?<!\w)['’]|['’](?!\w)|\b(?i:[bfrtulnex]|[bf]r|r[bft]|tr|u8)['’]")
"""A quote, backtick or bracket, which a sentence break after it may fall inside. An apostrophe between letters or
digits, as in 4'd10 or Aristotle's, is none, unless what comes before it is a string literal's prefix, such as the f
of f'…' or the u8 of u8'…'."""

_ENDING = re.compile(
    r"(?:^|(?<=[.!?])\s+)(assumes|expected to fail|deliberate counterexample)\s*:\s*", re.IGNORECASE | re.MULTILINE
)
"""Starts a sentence SETUP_PROMPT has a description end with: what the property assumes, why Aristotle expects it to
fail, or what its deliberate counterexample shows."""

_RUN_TIED = re.compile(
    r"\b(?:the (?:input|interface|usage) contract|the contract (?:above|we agreed)|as (?:agreed|discussed)"
    r"|as you (?:said|asked|confirmed)|(?:your|the user's) answers?|this (?:run|conversation))\b",
    re.IGNORECASE,
)
"""Wording that may refer to the conversation of the run a statement was copied from."""

_FIXED_VALUE = re.compile(
    r"(?:`|\b)([A-Z][A-Z0-9_]+)`?\s*(?:==?|is|of|fixed (?:at|to)|set to)\s*`?(\d{1,18})\b(?!`?(?:\.\d|['-]))`?"
)
"""A statement giving an upper-case name, such as a Verilog parameter or a C macro, a whole number, either in
backticks or not; not one that goes on as a decimal, a Verilog literal or a compound such as 8-bit."""

_SETTING = re.compile(
    r"[#`][ \t]*define[ \t]+(?P<macro>[A-Z][A-Z0-9_]+)[ \t]+(?P<macro_value>[^\n]*)"
    r"|\.(?P<override>[A-Z][A-Z0-9_]+)[ \t]*\((?P<override_value>[^)\n]{0,100})\)"
    r"|\b(?:const|static|let|def)[ \t]+(?:mut[ \t]+)?(?P<typed>[A-Z][A-Z0-9_]+)[ \t]*:[^=;\n]{0,100}=(?!=)"
    r"(?P<typed_value>[^;,)\n]*)"
    r"|\b(?P<assigned>[A-Z][A-Z0-9_]+)[ \t]*=(?!=)(?P<assigned_value>[^;,)\n]*)"
)
"""Code setting an upper-case name on one line: a C or Verilog macro, a Verilog parameter override, a declaration
with a type, as in Rust, or an assignment."""

_INTEGER = re.compile(
    r"\(*\s*(?:(?:\d+\s*)?'[sS]?(?P<base>[dDhHoObB])\s*|0(?P<prefix>[xXoObB]))?(?P<digits>[0-9a-fA-F][0-9a-fA-F_]*)"
    r"(?:[uUlL]+|_?[iu](?:8|16|32|64|128|size))?\s*\)*"
)
"""A whole number as code writes one, in parentheses or not: decimal, hexadecimal, octal or binary, as a Verilog
literal, sized or not, or with a C or Rust type suffix."""

_BASES = {"d": 10, "h": 16, "x": 16, "o": 8, "b": 2}

_VERILOG_SUFFIXES = (".v", ".sv", ".vh", ".svh")

_COMMENT_OR_STRING = re.compile(r'"(?:\\.|[^"\\\n])*(?:"|(?=\n)|\\?\Z)|//[^\n]*|/\*.*?(?:\*/|\Z)', re.DOTALL)
"""A Verilog string, which stays, or a comment, which is blanked."""

_MODULE_HEADER = re.compile(r"\s*(?:macro)?module\s+(?:(?:automatic|static)\s+)?([A-Za-z_][A-Za-z0-9_$]*)")

_ENDMODULE = re.compile(r"(?:^|;)\s*endmodule\b")

_LABELLED_ASSERTION = re.compile(r"\s*([A-Za-z_][A-Za-z0-9_$]*)\s*:\s*assert\s+property\b")

_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
"""The most a project's TOML file holds to be read as a manifest, which is far smaller."""


def _blanked(text: str) -> str:
    """``text`` with its ``//`` and ``/* */`` comments blanked in place; strings stay."""
    return _COMMENT_OR_STRING.sub(lambda m: m[0] if m[0].startswith('"') else re.sub(r"[^\n]", " ", m[0]), text)


def _without_attributes(line: str) -> str:
    """``line`` less each ``(*`` up to the nearest ``*)`` after it, in linear time; a ``(*`` with none after it stays."""
    kept = []
    start = 0
    while (opening := line.find("(*", start)) != -1 and (closing := line.find("*)", opening + 2)) != -1:
        kept.append(line[start:opening])
        start = closing + 2
    kept.append(line[start:])
    return "".join(kept)


def _code(lines: tuple[str, ...]) -> list[str]:
    """``lines`` with comments blanked in place, and attributes and a byte-order mark removed."""
    return [_without_attributes(line) for line in _blanked("\n".join(lines).lstrip("\ufeff")).split("\n")]


def _module(declaration: Declaration, root: Path) -> tuple[str | None, str | None]:
    """The Verilog module around the declaration's line in its file under ``root``, or the file's only module when
    the line is unknown, and that line with comments blanked; Nones for any other file."""
    path = declaration.source_file
    if not path or not path.lower().endswith(_VERILOG_SUFFIXES):
        return None, None
    lines = location.lines_in_checkout(path, root)
    if lines is None:
        return None, None
    code = _code(lines)
    line = location.line_in_checkout(declaration, root)
    if line is None:
        modules = {header.group(1) for text in code if (header := _MODULE_HEADER.match(text))}
        return (modules.pop() if len(modules) == 1 else None), None
    module = None
    for number, text in enumerate(code[:line], start=1):
        if header := _MODULE_HEADER.match(text):
            module = header.group(1)
        # The property's own line can't close its module, even a one-line one.
        if number < line and _ENDMODULE.search(text):
            module = None
    return module, code[line - 1] if line <= len(code) else None


def _assertion(
    declaration: Declaration, module: str | None, description: str, code_line: str | None = None
) -> str | None:
    """The manifest identifier of the labelled SystemVerilog assertion the declaration is anchored on, read from
    ``code_line`` when known, when its name ends with the label or its description opens by saying the assertion,
    perhaps "in module m", holds; else None."""
    if not (declaration.source_file or "").lower().endswith(_VERILOG_SUFFIXES):
        return None
    labelled = _LABELLED_ASSERTION.match(code_line if code_line is not None else declaration.source_anchor or "")
    if labelled is None:
        return None
    label = labelled.group(1)
    holds = (
        rf"(?i:(?:the\s+)?(?:systemverilog\s+)?(?:assertion\s+)?)`?(?:[A-Za-z_][A-Za-z0-9_$]*\.)*{re.escape(label)}`?"
        r"(?:\s+(?i:in|of)\s+(?i:module\s+)?`?[A-Za-z0-9_$./]+`?){0,2}\s+(?i:holds)\s*(?:[.:]|$)"
    )
    if declaration.name.rsplit(".", 1)[-1] != label and not re.match(holds, description, re.MULTILINE):
        return None
    return f"{module}.{label}" if module else label


def _mentions(statement: str, name: str, inside_paths: bool = False) -> bool:
    """Whether ``statement`` has ``name`` as a whole identifier or path, not as part of a longer one, and with
    ``inside_paths`` also as a path's last part."""
    before = r"A-Za-z0-9_$.-" if inside_paths else r"A-Za-z0-9_$./\\-"
    after = r"A-Za-z0-9_$" if inside_paths else r"A-Za-z0-9_$/\\"
    return re.search(rf"(?<![{before}]){re.escape(name)}(?![{after}]|\.[A-Za-z0-9_])", statement) is not None


def _located(statement: str, path: str | None, module: str | None) -> str:
    """``statement``, ending with the module and file it is about where it doesn't name them."""
    if not path:
        return statement
    names_file = _mentions(statement, path, inside_paths=True) or _mentions(
        statement, PurePosixPath(path).name, inside_paths=True
    )
    names_module = module is None or _mentions(statement, module)
    if names_file and names_module:
        return statement
    if names_module:
        return f"{statement} (In `{path}`.)"
    if names_file:
        return f"{statement} (Module `{module}`.)"
    return f"{statement} (Module `{module}` in `{path}`.)"


def _endings(description: str) -> tuple[str, str | None, str | None, str | None]:
    """``description`` without the sentences SETUP_PROMPT has it end with, then what they say the property assumes,
    why Aristotle expects it to fail and what its deliberate counterexample shows, in any order: each runs from the
    first start of its kind to the start of the next, and is None where there is none."""
    starts: dict[str, re.Match[str]] = {}
    for match in _ENDING.finditer(description):
        starts.setdefault(match[1].lower(), match)
    ordered = sorted(starts.values(), key=lambda match: match.start())
    ends = {
        match[1].lower(): description[match.end() : following.start() if following else None].strip()
        for match, following in zip(ordered, [*ordered[1:], None])
    }
    head = description[: ordered[0].start()] if ordered else description
    return head.strip(), ends.get("assumes"), ends.get("expected to fail"), ends.get("deliberate counterexample")


def _proposed_by_setup(declaration: Declaration, tasks: Sequence[AgentTask]) -> bool:
    """Whether the task of the project's ``tasks``, newest first, that was running when ``declaration`` was created is
    a setup run, by its description."""
    created = as_utc(declaration.created_at)
    proposer = next((task for task in tasks if as_utc(task.created_at) <= created), None)
    return proposer is not None and (proposer.description or "").startswith(_SETUP_OPENING)


def _first_sentence(text: str) -> tuple[str, str | None]:
    """``text`` up to its first _SENTENCE_BREAK, and the rest. Where it has none, or a quote, backtick or bracket comes
    before it, which it may then fall inside: all of ``text``, and None if it may still hold more than one sentence,
    by _POSSIBLE_BREAK, or "" if not."""
    end = _SENTENCE_BREAK.search(text)
    if end is not None and not _ENCLOSING.search(text, 0, end.start()):
        return text[: end.start()], text[end.end() :]
    return text, None if _POSSIBLE_BREAK.search(text) else ""


def _integer(text: str) -> int | None:
    """The whole number ``text`` is, as _INTEGER reads one; None for anything else, such as an expression."""
    match = _INTEGER.fullmatch(text.strip())
    if match is None:
        return None
    try:
        return int(match["digits"].replace("_", ""), _BASES[(match["base"] or match["prefix"] or "d").lower()])
    except ValueError:
        return None


def _source_text(path: Path) -> str:
    """The text of the regular file at ``path``, undecodable bytes replaced; empty for a symlink, any other kind of
    file, one over location.MAX_SEARCHED_FILE_BYTES, or one that can't be read."""
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > location.MAX_SEARCHED_FILE_BYTES:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _code_values(root: Path) -> dict[str, dict[int | None, str]]:
    """The values the tracked source files under ``root`` set upper-case names to, outside comments, each with the
    first file that sets it; None for one that isn't a whole number. Each file is read alone, as _source_text reads
    it."""
    values: dict[str, dict[int | None, str]] = {}
    try:
        files = scope.tracked_source_files(root)
    except scope.ScopeError:
        return values
    for path in files:
        for match in _SETTING.finditer(_blanked(_source_text(root / path))):
            name = next(group for group in ("macro", "override", "typed", "assigned") if match[group])
            values.setdefault(match[name], {}).setdefault(_integer(match[f"{name}_value"]), path.as_posix())
    return values


def _run_tied(
    requested: manifest.RequestedProperty,
    code_values: Callable[[], dict[str, dict[int | None, str]]],
    phrasing: bool = True,
) -> str | None:
    """Why ``requested`` may depend on the run it was copied from: with ``phrasing``, wording in its statement or
    assumptions that may come from that run's conversation, or a whole number they give a name, quoted, where the code,
    as ``code_values`` reads it, sets that name only to others, which it names with where; None when neither shows."""
    fields = ((requested.statement, "it says"), (requested.assumptions or "", "its assumptions say"))
    for text, says in fields if phrasing else ():
        if wording := _RUN_TIED.search(text):
            return f'{says} "{wording.group()}", which may refer to the conversation of the run it was copied from'
    for text, says in fields:
        for match in _FIXED_VALUE.finditer(text):
            name, value = match.groups()
            given = code_values().get(name, {})
            numbers = sorted(number for number in given if number is not None)
            # A value that isn't a whole number could be any.
            if numbers and len(numbers) == len(given) and int(value) not in numbers:
                where = " or ".join(f"{number} in {given[number]}" for number in numbers)
                return f'{says} "{match.group()}", and the code sets {name} only to {where}'
    return None


def _repository_files(root: Path) -> dict[str, set[str]] | None:
    """The paths of the files git tracks in the repository ``root`` is in, from its top level, under each file name;
    None outside one, or when git fails."""
    top = scope.top_level(root)
    if top is None:
        return None
    try:
        paths = scope.tracked_paths(top)
    except scope.ScopeError:
        return None
    by_name: dict[str, set[str]] = {}
    for path in paths:
        by_name.setdefault(posixpath.basename(path), set()).add(path)
    return by_name


def _untracked(path: str, tracked: dict[str, set[str]]) -> bool:
    """Whether the repository lacks ``path``, a property's file in its project, from its root with or without a leading
    slash: no file ``tracked`` lists has it as its path or as the end of one, since the project may hold a folder of the
    repository. A file from outside that folder, under _ext/, may be anywhere."""
    relative = posixpath.normpath(path).lstrip("/")
    if relative.split("/", 1)[0] == EXTERNAL_FOLDER:
        return False
    named = tracked.get(posixpath.basename(relative), set())
    return not any(file == relative or file.endswith(f"/{relative}") for file in named)


@dataclasses.dataclass
class _Proposals:
    """The manifest entries for a run's properties, in the order proposed, a note on each, and the ids of those to
    warn about."""

    properties: list[manifest.RequestedProperty] = dataclasses.field(default_factory=list)
    notes: dict[str, str] = dataclasses.field(default_factory=dict)
    already_refuted: list[str] = dataclasses.field(default_factory=list)
    """Refuted, and not deliberately."""
    expected_to_fail: list[str] = dataclasses.field(default_factory=list)
    deliberate: list[str] = dataclasses.field(default_factory=list)
    """Written with expect = "refuted": deliberate counterexamples, by Aristotle's account, that no checked proof
    settles."""
    expect_proved: list[str] = dataclasses.field(default_factory=list)
    """Proved by the copied `aristotle ci` run, though its manifest expects them to be refuted."""
    unbuilt: list[str] = dataclasses.field(default_factory=list)
    """Lean entries of the copied `aristotle ci` run's manifest whose statement that run reports doesn't build."""
    run_tied: list[str] = dataclasses.field(default_factory=list)
    shortened: list[str] = dataclasses.field(default_factory=list)
    """Suggestions Aristotle made on its own, each stated by the start of its description."""
    kept_whole: list[str] = dataclasses.field(default_factory=list)
    """Suggestions Aristotle made on its own, each stated by all of a description that may go on past its first
    sentence."""
    missing: dict[str, str] = dataclasses.field(default_factory=dict)
    """Written from a description, each with its file, which the repository doesn't have."""
    unregistered: list[str] = dataclasses.field(default_factory=list)
    """Of the copied `aristotle ci` run's manifest, written though the project has no property under their ids."""
    restated: list[str] = dataclasses.field(default_factory=list)
    """Of the copied `aristotle ci` run's manifest, changed by a later run, which may have restated them."""
    rooted: list[str] = dataclasses.field(default_factory=list)
    """Not lean entries, as their Lean statements import modules of a layout `aristotle ci` doesn't set up."""


def _proposals(
    declarations: list[Declaration],
    root: Path,
    tasks: Sequence[AgentTask],
    copied: bool = False,
    checked: dict[str, manifest.RequestedProperty] | None = None,
    ci_run: str | None = None,
    published: Mapping[str, str] | None = None,
    conversation: bool = False,
) -> _Proposals:
    """The registered properties as manifest entries, with a note on each and the ids to warn about. One the copied
    `aristotle ci` run ``checked`` is written as its manifest had it, under its id, and flagged when a run after that
    one, task ``ci_run``, changed it; the rest from their descriptions, under ids of their own. One ``checked`` lists
    that the project has no property under is written too, since its properties don't say whether the run never got to
    it or a run removed it. With ``copied`` from another run, statements that may depend on that run are flagged, though
    not for the wording of the manifest's own, and so are those written from a description whose file the repository
    doesn't have. A property written from its description whose Lean statement is in a file of
    ``published``, which maps a file the run published to its text, just once, is a ``lean`` entry naming it there. A
    suggestion ``copied`` from a run other than a setup run, made on its own by its lead-in beside properties
    registered as the user's, is noted as such, and a natural-language entry for one is stated by its first sentence
    where _first_sentence finds it; one ``checked`` lists is never taken for one. A ``conversation`` registers one
    ``checked`` lists under runner.property_uuid()'s id, which is checked as statements.registered() reads it, and any
    other under a UUID, so that its id comes from its label, where it has one, instead."""
    published = published or {}
    proposed = sorted(
        (
            d
            for d in declarations
            if d.declaration_type == DeclarationType.PROPERTY and d.status != DeclarationStatus.REMOVED
        ),
        key=lambda d: (d.created_at, d.declaration_id),
    )
    # A run asked to check properties registers them as the user's, and any it suggests besides as its own.
    asked = copied and any(d.source == DeclarationSource.USER for d in proposed)
    found = _Proposals()
    remaining = dict(checked or {})
    manifest_ids = {runner.property_uuid(i) if conversation else i: i for i in remaining}
    # Each read once, when first needed.
    code_values = functools.cache(lambda: _code_values(root))
    tracked = functools.cache(lambda: _repository_files(root))

    def flagged(requested: manifest.RequestedProperty, note: str, phrasing: bool) -> str:
        """``note`` with what may tie ``requested``, copied from another run, to that run, as _run_tied() reads it with
        ``phrasing``; its id goes on the list to warn about. A lean entry's statement is the file's, which comes from
        no conversation."""
        if requested.kind is not manifest.Kind.LEAN and (why := _run_tied(requested, code_values, phrasing=phrasing)):
            note = f"{note.removesuffix('.')}; check it before you commit: {why}"
            found.run_tied.append(requested.id)
        return note

    # Each manifest `sva` entry names its assertion, and each `lean` one its statement, whichever property the run
    # registered first.
    assertions = {entry.statement for entry in remaining.values() if entry.kind is manifest.Kind.SVA}
    stated = {(entry.file, entry.statement) for entry in remaining.values() if entry.kind is manifest.Kind.LEAN}
    for declaration in proposed:
        # A manifest property keeps its id, which no property written from a description takes.
        manifest_id = manifest_ids.get(declaration.declaration_id)
        if manifest_id is not None and (entry := remaining.pop(manifest_id, None)) is not None:
            property_id = entry.id
        else:
            entry = None
            # A conversation names a property by its label, where it has one, which its UUID isn't.
            labelled = conversation and declaration.name != declaration.description
            base = declaration.name if labelled else declaration.declaration_id
            if not manifest.is_valid_id(base):
                base = _NOT_ID_CHARACTERS.sub("_", base).strip("_") or "property"
            property_id, suffix = base, 2
            while property_id in found.notes or property_id in remaining:
                property_id, suffix = f"{base}_{suffix}", suffix + 1
        settled = proved(declaration) or refuted(declaration)
        by = setter(declaration, tasks)
        by_ci_run = ci_run is not None and by is not None and by.agent_task_id == ci_run
        # Written as the manifest had it, though its verdict and description are a later run's, which may restate it.
        restated = entry is not None and not by_ci_run
        if entry is not None:
            # Its description ends with none of SETUP_PROMPT's sentences, which an `aristotle ci` run isn't asked for.
            description, expectation, shows = (declaration.description or "").strip(), None, None
            # Written as the manifest has it. Of the notes on a Lean statement, only a lean entry's build report applies,
            # and only where `aristotle ci` would take it and fail the entry on it, as results.RunResults reads a run.
            assumptions, lean, missing, rooted = None, None, [], []
            unbuilt = suggested = False
            report_counts = by is not None and by.status != TaskStatus.OUT_OF_BUDGET
            if by is not None and by.status in (TaskStatus.FAILED, TaskStatus.CANCELED):
                report_counts = refuted(declaration)
            if entry.kind is manifest.Kind.LEAN and entry.file is not None and not restated and report_counts:
                text = published.get(entry.file)
                checked_as = statements.registered(entry, declaration, text) if conversation else declaration
                failure = statements.failure(entry, checked_as, text)
                unbuilt = failure is not None and failure.label == statements.STATEMENT_DOES_NOT_BUILD
            reported = statements.build_error(description) if unbuilt else None
            if reported is not None:
                # It gives the build error, not what the property says.
                description = ""
            requested = entry
        else:
            description, assumptions, expectation, shows = _endings((declaration.description or "").strip())
            if number := _PROMPT_NUMBER.match(description):
                description = description[number.end() :]
            if lead_in := _LEAD_IN.match(description):
                description = description[lead_in.end() :]
                if number := _PROMPT_NUMBER.match(description):
                    description = description[number.end() :]
            # A setup run asks for proposals, whose sentences all state the property.
            suggested = (
                asked
                and declaration.source == DeclarationSource.AGENT
                and bool(lead_in and lead_in["suggestion"])
                and not _proposed_by_setup(declaration, tasks)
            )
            remark: str | None = ""
            module, code_line = _module(declaration, root)
            identifier = _assertion(declaration, module, description, code_line)
            # A deliberate counterexample stands unless a proof settles the property, or Aristotle also expects the
            # property to fail, which may be a bug.
            expect_refuted = shows is not None and expectation is None and not proved(declaration)
            lean = _lean_statement(declaration, published)
            # `aristotle ci` refuses a statement whose file imports a file of its folder that doesn't go up with it,
            # and fails one Aristotle reports doesn't build. Nor can a run build one whose imports take its folder as
            # the root of the Lean sources.
            relied = statements.with_imports({lean[0]: published[lean[0]]}, published.get) if lean is not None else {}
            missing = statements.missing_imports(relied)
            rooted = statements.rooted_imports(relied, published)
            unbuilt = statements.does_not_build(declaration)
            reported = statements.build_error(description) if unbuilt else None
            if reported is not None:
                # It gives the build error, not what the property says.
                description = ""
            if lean is not None and not missing and not rooted and not unbuilt and lean not in stated:
                stated.add(lean)
                kind, statement = manifest.Kind.LEAN, lean[1]
            elif identifier is not None and identifier not in assertions:
                assertions.add(identifier)
                kind, statement = manifest.Kind.SVA, identifier
            else:
                kind = manifest.Kind.NATURAL_LANGUAGE
                # Aristotle follows the first sentence of such a suggestion with remarks on it, such as why it holds.
                if suggested:
                    description, remark = _first_sentence(description)
                statement = _located(description or declaration.name, declaration.source_file, module)
            # A Lean statement states its own assumptions, in the file it names.
            in_lean = kind is manifest.Kind.LEAN
            requested = manifest.RequestedProperty(
                property_id,
                kind,
                statement,
                assumptions=None if in_lean else assumptions or None,
                expect_refuted=expect_refuted,
                file=declaration.filename if in_lean else None,
            )
        found.properties.append(requested)
        note = f"{declaration.name} ({declaration.source_file})" if declaration.source_file else declaration.name
        if proved(declaration) and requested.expect_refuted and not restated:
            note += "; proved when proposed, so CI fails on it as it stands: the manifest expects it to be refuted"
            found.expect_proved.append(property_id)
        elif proved(declaration):
            note += "; proved when proposed"
        elif refuted(declaration) and requested.expect_refuted:
            note += f"; {status_label(declaration.status)} when proposed, a deliberate counterexample"
            note += f": {shows}" if shows else ""
        elif refuted(declaration):
            note += f"; {status_label(declaration.status)} when proposed, so CI fails on it as it stands"
            found.already_refuted.append(property_id)
        # The manifest's own expect is no claim of Aristotle's.
        if requested.expect_refuted and entry is None:
            found.deliberate.append(property_id)
            if not settled:
                note += "; a deliberate counterexample, Aristotle says" + (f": {shows}" if shows else "")
        # An expectation stands unless a verdict settles the property.
        elif expectation is not None and not settled:
            note += (
                f"; Aristotle expects it to be refuted: {expectation}"
                if expectation
                else "; Aristotle expects it to be refuted"
            )
            if shows:
                note = f"{note.removesuffix('.')}; Aristotle also calls it a deliberate counterexample: {shows}"
            found.expected_to_fail.append(property_id)
        if suggested:
            note = f"{note.removesuffix('.')}; Aristotle suggested it on its own"
            if remark:
                note += f", and its description went on: {remark}"
                found.shortened.append(property_id)
            elif remark is None:
                note += ", and its statement is all of its description, which may end with remarks on it"
                found.kept_whole.append(property_id)
        if restated:
            note = f"{note.removesuffix('.')}; a later run changed it after the `aristotle ci` run"
            found.restated.append(property_id)
        if (requested.kind is not manifest.Kind.NATURAL_LANGUAGE or restated) and description:
            note = f"{note.removesuffix('.')}; Aristotle describes it as: {description}"
        if requested.kind is manifest.Kind.LEAN and assumptions:
            note = f"{note.removesuffix('.')}; Aristotle says it assumes: {assumptions}"
        if missing:
            note = (
                f"{note.removesuffix('.')}; not a lean property, as its Lean statement in {declaration.filename} "
                f"imports {', '.join(missing)}, which the project doesn't hold"
            )
        elif rooted:
            imported = ", ".join(f"{module} from {path}" for module, path in rooted)
            note = (
                f"{note.removesuffix('.')}; not a lean property, as its Lean statement in {declaration.filename} "
                f"imports {imported}, which {'takes' if len(rooted) == 1 else 'take'} "
                f"{declaration.filename.split('/')[0]}/ as the root of the Lean sources, a layout `aristotle ci` "
                "doesn't set up"
            )
            found.rooted.append(property_id)
        if unbuilt and (lean is not None or reported is not None or entry is not None):
            check_failed = declaration.failure_reason == DeclarationFailureReason.STATEMENT_CHECK_FAILED
            said = ((declaration.failure_message if check_failed else None) or reported or "").splitlines()
            error = "; ".join(line.strip() for line in said if line.strip() and not _FENCE.fullmatch(line))
            named = requested.file or declaration.filename
            where = f" in {named}" if named else ""
            reports = f"Aristotle reports its Lean statement{where} doesn't build" + (f": {error}" if error else "")
            # The reason it isn't a lean property only where nothing else keeps it from being one.
            cause = "not a lean property, as " if lean is not None and not missing and not rooted else ""
            note = f"{note.removesuffix('.')}; {cause}{reports}"
            if entry is not None:
                found.unbuilt.append(property_id)
        if copied:
            note = flagged(requested, note, entry is None)
            # A statement written from a description is about the file Aristotle recorded; a manifest's is its own, and
            # so is a lean one's, which names its own file.
            file = declaration.source_file
            about_recorded = entry is None and requested.kind is not manifest.Kind.LEAN
            if about_recorded and file and (files := tracked()) is not None and _untracked(file, files):
                note = f"{note.removesuffix('.')}; its file, {file}, isn't in the repository"
                found.missing[property_id] = file
        found.notes[property_id] = note
    for entry in remaining.values():
        # What the manifest encoded, with no verdict yet: the project lists no removed property, so whether the run
        # never got to it, as when it was cut short, or a run removed it, is unknown.
        found.properties.append(entry)
        note = f"{entry.id}; the project has no property under this id, as when the `aristotle ci` run never got to it"
        found.notes[entry.id] = flagged(entry, f"{note} or a run removed it", False)
        found.unregistered.append(entry.id)
    return found


def _lean_statement(declaration: Declaration, published: Mapping[str, str]) -> tuple[str, str] | None:
    """The file and name of the Lean statement ``declaration`` registers, when ``published``, the files the run
    published by path, holds that file, and the whole declaration of that name there just once, as `aristotle ci`
    checks it; else None. A conversation's property registers the declaration at its lines of that file, under the name
    it declares there in full, with the namespace around it, unless that name is written with ``«»`` quotes, which Lean
    prints only for some names."""
    file, name, code = declaration.filename, declaration.name, declaration.lean_code
    if not file or file not in published or not manifest.is_valid_file(file):
        return None
    if not code and declaration._lean_lines is not None:
        stated = statements.cited(published[file], declaration._lean_lines)
        if stated is None or "«" in stated[1]:
            return None
        code, name = stated
    if not code or not name or any(c.isspace() for c in name):
        return None
    return (file, name) if statements.whole_declaration(published[file], code, name) else None


async def _published(project: Project, declarations: list[Declaration]) -> dict[str, str]:
    """The text of each Lean file ``project`` holds that a property it copies is stated in, as statements.normalized()
    reads it, and of each file those import, directly or not, as statements.follows() takes it, by path: the files a
    ``lean`` entry may need. With them, for each other module they import, the file where statements.rooted_in_folder()
    places it, and where the project holds that, the module's file from the top: those statements.rooted_imports()
    needs, whose own imports are read only where follows() takes the file. A file the project doesn't hold, or that
    isn't UTF-8, is left out.

    Raises:
        AristotleAPIError: a file couldn't be downloaded.
        OSError: a file couldn't be saved to read.
    """
    texts: dict[str, str] = {}
    # The files whose imports are read: those statements are stated in, and those they import that follows() takes.
    read = {
        d.filename
        for d in _copied(declarations)
        if (d.lean_code or d._lean_lines) and manifest.is_valid_file(d.filename) and file_path_error(d.filename) is None
    }
    wanted = set(read)
    fetched: set[str] = set()
    done: set[str] = set()
    # Each file where rooted_in_folder() places a module, with the module's file from the top, wanted once it is found.
    tops: dict[str, str] = {}
    with tempfile.TemporaryDirectory() as folder:
        while True:
            if pending := sorted(wanted - fetched):
                fetched.update(pending)
                async for path, saved in project.save_files(pending, folder):
                    if saved is None:
                        continue
                    try:
                        texts[path] = statements.normalized(saved.read_bytes())
                    except UnicodeDecodeError:
                        continue
            unread = sorted(read & fetched - done)
            if not pending and not unread:
                break
            for file in unread:
                done.add(file)
                for module in statements.imports(texts.get(file, "")):
                    target = statements.module_path(module)
                    if target is None or file_path_error(target) is not None:
                        continue
                    if statements.follows(file, target):
                        read.add(target)
                        wanted.add(target)
                    elif (rooted := statements.rooted_in_folder(file, target)) is not None:
                        tops.setdefault(rooted, target)
                        wanted.add(rooted)
            wanted.update(top for rooted, top in tops.items() if rooted in texts)
    return texts


def _create(path: Path, text: str) -> None:
    """Create ``path`` holding ``text``, removing it again if the write fails; FileExistsError if it exists."""
    f = open(path, "x", encoding="utf-8", newline="\n")
    try:
        with f:
            f.write(text)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class _FilesDiffer(Exception):
    """Raised when files ``aristotle ci setup`` would save already exist with other content, or as links."""


def _project_name(value: str) -> str:
    try:
        return naming.validate_length(project_name_argument(value))
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _name_fits(directory: Path, name: str) -> bool:
    """Whether ``directory``'s file system takes a file named ``name``: within the limit it reports, or 255 UTF-16 code
    units on Windows; True where no limit is known."""
    if os.name == "nt":
        return len(name.encode("utf-16-le", "surrogatepass")) // 2 <= 255
    try:
        longest = os.pathconf(directory, "PC_NAME_MAX")
    except (AttributeError, OSError, ValueError):
        return True
    # Some FUSE file systems report 0 for a limit they don't know.
    return longest <= 0 or len(os.fsencode(name)) <= longest


def _write_file(path: Path, text: str, replace: bool) -> None:
    """Write ``text`` to ``path`` whole or not at all; without ``replace``, FileExistsError if it exists."""
    if not replace:
        _create(path, text)
        return
    temporary = path.with_name(f".aristotle-{uuid.uuid4().hex[:8]}.tmp")
    _create(temporary, text)
    try:
        if sys.platform == "win32" and os.path.islink(path):
            # Windows replaces no folder, a link to one included, so such a link goes first; one to a file is replaced.
            if os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_DIRECTORY:
                os.unlink(path)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _path_arg(path: Path | str) -> str:
    """``path`` as an argument that is never an option, with forward slashes, which every shell and git take."""
    word = PurePath(path).as_posix()
    return f"./{word}" if word.startswith("-") else word


def _missing(path: Path) -> bool:
    """Whether nothing is at ``path``; False for a path that can't be looked up, such as one too long to name."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def _in_repository(directory: Path) -> bool:
    """Whether ``directory`` is in a git work tree, or, when git is missing or refuses the checkout, under a .git."""
    try:
        return scope._run_git(directory, "rev-parse", "--is-inside-work-tree").strip() == "true"
    except scope.ScopeError:
        return local_file_utils.enclosing_repository(directory) is not None


async def _run_seconds(task: AgentTask) -> float | None:
    """How long ``task`` ran, queued time included, from its creation to the newest of its last RUN_END_EVENTS events
    that Aristotle wrote; None if there is none or they can't be fetched.

    Not to its last update, which rating, renaming or opening a pull request moves later, nor to a question the user
    asked about the finished run, which the web app once recorded as an event on it."""
    try:
        events, _ = await task.get_events(limit=RUN_END_EVENTS)
    except AristotleAPIError as e:
        logger.debug(f"Could not fetch the run's events, so the time budget is the default: {e}")
        return None
    end = next((event.created_at for event in events if event.event_type != EventType.QUESTION), None)
    if end is None:
        return None
    return max((end - task.created_at).total_seconds(), 0.0)


async def _setting_run(
    declarations: list[Declaration], tasks: Sequence[AgentTask]
) -> tuple[AgentTask | None, float | None]:
    """Of the runs that last updated the properties in ``declarations``, by the project's ``tasks``, newest first, as
    setter() attributes them, the one that ran longest, and how long, as _run_seconds measures it. When it can attribute
    none, no run, and the newest task's length; None for a length unknown."""
    setters: dict[str, AgentTask] = {}
    for declaration in _copied(declarations):
        if (task := setter(declaration, tasks)) is not None:
            setters.setdefault(task.agent_task_id, task)
    if not setters:
        return None, await _run_seconds(tasks[0]) if tasks else None
    longest, took = None, None
    for task in setters.values():
        seconds = await _run_seconds(task)
        if seconds is not None and (took is None or seconds > took):
            longest, took = task, seconds
    return longest, took


_NO_MANIFEST = (
    "hold no manifest with the properties its `aristotle ci` run checked, as when it wasn't committed or a later run "
    "changed it"
)
_OTHER_EXPECTATIONS = (
    "hold the properties its `aristotle ci` run checked only with other expectations than that run recorded, as when a "
    "later run changed an `expect`"
)
_UNREAD = "couldn't be read in full, and those read don't settle which manifest its `aristotle ci` run checked"
_DIFFERING_EXPECTATIONS = (
    "hold the properties its `aristotle ci` run checked in manifests whose `expect` differ, and that run's record, from "
    "before `aristotle ci` recorded expectations, doesn't say which it checked"
)


@dataclasses.dataclass(frozen=True)
class _CiRun:
    """A project's first run, which `aristotle ci` started, and what the project's files hold of the manifest it
    checked."""

    task_id: str
    checked: dict[str, manifest.RequestedProperty] | None = None
    """That manifest's properties by id; None where no file there is surely it."""
    lost: str = _NO_MANIFEST
    """Where ``checked`` is None, what the files hold instead."""
    expect_unchecked: bool = False
    """The run's record predates recorded expectations, so a copied `expect` may not be that run's."""


async def _manifest_checked(project: Project) -> _CiRun | None:
    """``project``'s first run, when `aristotle ci` started it, with the manifest that run checked as the project's
    files hold it, found by the record the run ends its prompt with; None when `aristotle ci` didn't start it."""
    first, _ = await project.get_tasks(limit=1, newest_first=False)
    prompt = await runner.fetch_prompt(first[0]) if first else None
    if not prompt or (record := RunRecord.ending(prompt)) is None:
        return None
    task_id = first[0].agent_task_id
    with tempfile.TemporaryDirectory() as folder:
        try:
            archive = await project.get_files(Path(folder, "project.tar.gz"))
        except ProjectHasNoFilesError:
            return _CiRun(task_id)
        found = _recorded_manifest(archive, record, Path(folder, manifest.MANIFEST_NAME))
    if isinstance(found, str):
        return _CiRun(task_id, lost=found)
    return _CiRun(task_id, {p.id: p for p in found.properties}, expect_unchecked=record.expectations is None)


def _recorded_manifest(archive: Path, record: RunRecord, copy: Path) -> manifest.Manifest | str:
    """The manifest among ``archive``'s TOML files that ``record`` describes, read through a ``copy``: the first with its
    manifest_digest() and its expectations_digest(), or, in a record from before runs recorded expectations, the first
    with its manifest_digest() where every such file expects the same. Else what the files hold instead, as when the
    archive can't be read, or breaks off after a file with that manifest_digest(). Raises OSError when the copy can't
    be written."""
    matches: list[manifest.Manifest] = []
    try:
        with tarfile.open(archive, "r:gz", encoding="utf-8") as tar:
            for member in tar:
                if not member.isfile() or not member.name.lower().endswith(".toml"):
                    continue
                if member.size > _MAX_MANIFEST_BYTES or (file := tar.extractfile(member)) is None:
                    continue
                with file:
                    copy.write_bytes(file.read())
                try:
                    found = manifest.load(copy)
                except manifest.ManifestError:
                    continue
                if manifest_digest(found) != record.manifest:
                    continue
                if record.expectations is not None and expectations_digest(found) == record.expectations:
                    return found
                matches.append(found)
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error) as e:
        logger.debug(f"Could not read the project's files: {e}")
        return _UNREAD if matches else _NO_MANIFEST
    if not matches:
        return _NO_MANIFEST
    if record.expectations is not None:
        return _OTHER_EXPECTATIONS
    if len({expectations_digest(m) for m in matches}) > 1:
        return _DIFFERING_EXPECTATIONS
    return matches[0]


def _copied(declarations: list[Declaration]) -> list[Declaration]:
    """The properties a manifest takes from ``declarations``."""
    return [
        d
        for d in declarations
        if d.declaration_type == DeclarationType.PROPERTY and d.status != DeclarationStatus.REMOVED
    ]


def _minutes(seconds: float) -> int:
    """``seconds`` to the nearest minute, and at least one."""
    return max(round(seconds / 60), 1)


def _budget_seconds(took: float | None) -> int:
    """The time budget to write: BUDGET_HEADROOM times ``took``, the source run's length, in whole minutes, between
    DEFAULT_MAX_WALL_TIME_SECONDS and the manifest's maximum; the default when the length is unknown."""
    if took is None:
        return DEFAULT_MAX_WALL_TIME_SECONDS
    budget = math.ceil(took * BUDGET_HEADROOM / 60) * 60
    return min(max(budget, DEFAULT_MAX_WALL_TIME_SECONDS), manifest.MAX_WALL_TIME_SECONDS)


def _relative(path: Path, folder: Path) -> str:
    """``path`` relative to ``folder``, or whole where it can't be, as on another drive."""
    try:
        return os.path.relpath(path, folder)
    except ValueError:
        return str(path)


def _shown(path: Path) -> str:
    """``path`` relative to the working directory when it is under it."""
    try:
        return str(path.absolute().relative_to(Path.cwd()))
    except ValueError:
        return str(path)


class SetupAction(APIAction):
    """Have Aristotle propose properties for the repository, asking its questions, and write them to the manifest."""

    docs_url = CI_GUIDE_URL
    _root: Path
    _path: Path
    _target: list[str]
    """The --directory and --manifest a printed command repeats."""

    @property
    def command_name(self) -> str:
        return "setup"

    @property
    def description(self) -> str:
        return (
            f"Have Aristotle propose properties for this repository, answering its questions as it goes, and write "
            f"them to {manifest.MANIFEST_NAME} for you to review and commit."
        )

    @classmethod
    def priority(cls) -> int:
        return 0

    def add_action_arguments(self) -> None:
        # SUPPRESS: `aristotle ci --manifest x setup` keeps the value the ci parser read.
        self.parser.add_argument(
            "--manifest",
            type=Path,
            default=argparse.SUPPRESS,
            help="Where to write the manifest.",
        )
        self.parser.add_argument(
            "--directory",
            type=Path,
            default=argparse.SUPPRESS,
            help="The repository, or the subproject in it, to set up.",
        )
        self.parser.add_argument(
            "--name",
            type=_project_name,
            default=argparse.SUPPRESS,
            help="Name for the setup run's project.",
        )
        self.parser.add_argument(
            "--force",
            action="store_true",
            help="Replace an existing manifest and differing Lean files.",
        )
        self.parser.add_argument(
            "--from",
            dest="from_project",
            metavar="PROJECT",
            help="Write the manifest from a project, without a run.",
        )

    def preflight(self, args: argparse.Namespace) -> int | None:
        if args.from_project is None and (named := os.environ.get("ARISTOTLE_FROM")):
            # Said, as a variable left set would otherwise write, or with --force replace, the manifest unannounced.
            logger.info(f"Writing the manifest from the project ARISTOTLE_FROM names: {named}")
            args.from_project = named
        supplied: tuple[str, ...] = getattr(args, "given_options", ())
        if ignored := [CI_ONLY_OPTIONS[dest] for dest in supplied if dest in CI_ONLY_OPTIONS]:
            self.parser.error(
                f"{', '.join(ignored)} {'is an option' if len(ignored) == 1 else 'are options'} of `aristotle ci`, "
                "not of `aristotle ci setup`."
            )
        directory = getattr(args, "directory", None)
        given = getattr(args, "manifest", None)
        # os.path, not pathlib: before 3.14, Path.is_dir() and resolve() raise for a path too long or out of reach.
        if directory is not None and not os.path.isdir(directory):
            logger.error(f"--directory: {directory} is not a directory.")
            return EXIT_USAGE_ERROR
        if directory is not None and not os.access(directory, os.R_OK | os.X_OK):
            logger.error(f"--directory: {directory} can't be read.")
            return EXIT_USAGE_ERROR
        here = Path.cwd().resolve()
        if directory is not None:
            self._root = directory.resolve()
        elif given is not None:
            self._root = here
        else:
            # The manifest `aristotle ci` reads from here, which one written here would hide.
            nearest = scope.local_root(here, manifest.MANIFEST_NAME)
            # A file or a link there, as scope.local_root() counts one, never a folder named so.
            held = nearest / manifest.MANIFEST_NAME
            self._root = nearest if os.path.islink(held) or os.path.isfile(held) else here
        self._path = given or self._root / manifest.MANIFEST_NAME
        # `aristotle ci` finds a link there, but reads through it only to a file in the checkout.
        reads = "finds" if os.path.islink(self._path) else "reads"
        # A folder found above this one is named, so that a printed command reaches it from here alone.
        found = (
            os.path.relpath(self._root, here) if self._root != here and directory is None and given is None else None
        )
        self._target = (
            (["--directory", _path_arg(directory)] if directory else [])
            + (["--directory", _path_arg(found)] if found else [])
            + (["--manifest", _path_arg(given)] if given else [])
        )
        # A link found where `aristotle ci` looks is replaced as any manifest there is, never looked through.
        if not (given is None and os.path.islink(self._path)) and os.path.isdir(self._path):
            logger.error(
                f"{_shown(self._path)} is a directory. Name the manifest file, as {_shown(self._path / manifest.MANIFEST_NAME)}."
            )
            return EXIT_USAGE_ERROR
        if os.path.lexists(self._path) and not args.force:
            if found:
                logger.error(
                    f"{_shown(self._path)} already exists, and `aristotle ci` run here {reads} it. Pass --force to "
                    "replace it, or --directory . to set up this folder on its own."
                )
            else:
                logger.error(f"{_shown(self._path)} already exists. Pass --force to replace it.")
            return EXIT_USAGE_ERROR
        if not os.path.isdir(self._path.parent):
            why = "does not exist; make it first" if _missing(self._path.parent) else "is not a directory"
            logger.error(f"Cannot write {self._path}: {self._path.parent} {why}.")
            return EXIT_USAGE_ERROR
        # Checked before the run, which would otherwise end with a manifest it can't write.
        if not os.access(self._path.parent, os.W_OK | os.X_OK):
            logger.error(f"Cannot write {self._path}: {self._path.parent} is not writable.")
            return EXIT_USAGE_ERROR
        if not _name_fits(self._path.parent, self._path.name):
            logger.error(f"Cannot write {self._path}: its name is longer than the file system takes.")
            return EXIT_USAGE_ERROR
        if args.from_project is None and not can_prompt():
            logger.error(
                "`aristotle ci setup` asks questions as it goes, so it runs only at a terminal. "
                "To write the manifest from an existing project instead, pass --from <project>."
            )
            return EXIT_USAGE_ERROR
        # After every refusal, so that it is said only when the manifest will be replaced.
        if found:
            logger.warning(
                f"Setting up {_shown(self._root)}, whose {manifest.MANIFEST_NAME} `aristotle ci` run here {reads}, and "
                "replacing it. Pass --directory . to set up this folder on its own."
            )
        return None

    async def run_action(self, args: argparse.Namespace) -> int:
        if args.from_project is not None:
            source = await project_from_reference(args.from_project)
            tasks, _ = await source.get_tasks(limit=1)
            if tasks and tasks[0].status not in TERMINAL_STATUSES:
                logger.error(
                    f"Project {source.project_id}'s run is not known to have finished ({tasks[0].status.name}), "
                    "so its properties may still change. Run this again once it has."
                )
                return EXIT_USAGE_ERROR
            declarations = await source.get_declarations()
            try:
                ci = await _manifest_checked(source)
            except (AristotleAPIError, OSError) as e:
                # Its properties would lose what the manifest an `aristotle ci` run checked gave them.
                logger.error(
                    f"Project {source.project_id}'s first run or files couldn't be read, so the manifest its first "
                    f"run checked, if any, can't be copied, and nothing was written: {e}\n"
                    + shell_hint(
                        "Once Aristotle answers, run it again with"
                        if isinstance(e, AristotleAPIError)
                        else "Once that's fixed, run it again with",
                        self._from(source, args.force),
                    )
                )
                return exit_code_for(e) if isinstance(e, AristotleAPIError) else EXIT_INFRASTRUCTURE_ERROR
            try:
                # Back to every copied property's creation, so that each is attributed to the runs that proposed and
                # last updated it.
                history = await fetch_tasks(source.project_id, _copied(declarations), tasks[0] if tasks else None)
            except Exception as e:
                # Its properties would be attributed to runs on a guess, in a file meant to be committed.
                logger.error(
                    f"Project {source.project_id}'s tasks couldn't be listed, so its properties can't be told apart by "
                    f"the runs that proposed and last updated them, and nothing was written: {e}\n"
                    + shell_hint("Once Aristotle answers, run it again with", self._from(source, args.force))
                )
                return exit_code_for(e) if isinstance(e, AristotleAPIError) else EXIT_INFRASTRUCTURE_ERROR
            # Not the newest task's length: a short follow-up after the run that set the verdicts would cut the budget.
            run, took = await _setting_run(declarations, history)
            published = await self._download(source, declarations, args.force)
            if isinstance(published, int):
                return published
            return self._write(
                declarations,
                source,
                args.force,
                history,
                took,
                copied=True,
                run=run,
                ci=ci,
                published=published,
            )

        try:
            scope_result = scope.resolve_checkout(self._root)
        except scope.ScopeError as e:
            logger.error(str(e))
            return EXIT_USAGE_ERROR
        scope.warn_held_back(self._root, scope_result)

        name = getattr(args, "name", None) or naming.default_name(
            self._root, context.detect(), scope_result.prefix, naming.Run("ci setup")
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            tarball_path = Path(temp_dir) / "aristotle-setup.tar.gz"
            try:
                upload = runner.build_tarball(self._root, scope_result.upload_files, tarball_path, None)
            except OSError as e:
                logger.error(local_file_utils.archive_error(e))
                # As for `aristotle ci`: a file that can't be read is the checkout's to fix.
                return EXIT_USAGE_ERROR if local_file_utils.is_unreadable(e) else EXIT_INFRASTRUCTURE_ERROR
            local_file_utils.log_excluded_secrets(upload.excluded)
            if not upload.uploaded:
                logger.error("No file could be uploaded; the warnings above say why.")
                return EXIT_USAGE_ERROR
            size = tarball_path.stat().st_size
            try:
                runner.check_size(self._root, len(upload.uploaded), size)
            except runner.UnusableUploadError as e:
                logger.error(str(e))
                return EXIT_USAGE_ERROR
            with before_sending(PROJECT_NOT_CREATED):
                as_conversation = await conversation.conversations_enabled()
            logger.info(f"Uploading {runner.describe_upload(len(upload.uploaded), size)}.")
            upload_name = runner.new_upload_name(self._root)
            try:
                project = await Project.create(
                    prompt=setup_prompt(as_conversation),
                    tar_file_path=tarball_path,
                    public_file_path=f"{upload_name}.tar.gz",
                    agent_questions_setting=AgentQuestionsSetting.TIMEOUT_15_MIN,
                    _conversation=as_conversation,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                await runner.interrupted_create(upload_name, cancel=True)
                raise
        project.log_created()
        await runner.name_project(project, name)

        later = shell_hint(
            f"Once it finishes, write {_shown(self._path)} from it with", self._from(project, args.force)
        )
        try:
            tasks, _ = await project.get_tasks(limit=1)
            if not tasks:
                logger.error(f"Project {project.project_id} was created but has no task to wait on. {later}")
                return EXIT_INFRASTRUCTURE_ERROR
            task = tasks[0]
            try:
                # A follow-up wouldn't write the manifest: --from does, below.
                await task.wait_for_completion(
                    interactive=True, title=project.description, resumable=False, _incomplete_ending=False
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                # The wait's own message already says how to follow or cancel the run, or how it ended.
                if task.status in (TaskStatus.FAILED, TaskStatus.CANCELED):
                    logger.error(self._unfinished(project, args.force))
                elif task.status in TERMINAL_STATUSES:
                    logger.info(
                        "The setup run has ended, but nothing was written, since the command was interrupted. "
                        + shell_hint(f"Write {_shown(self._path)} from it with", self._from(project, args.force))
                    )
                else:
                    logger.info(later)
                raise
            if task.status not in TERMINAL_STATUSES:
                logger.error(
                    f"Stopped following the setup run before it was known to have finished ({task.status.name}), "
                    f"so nothing was written. {later}"
                )
                return EXIT_INFRASTRUCTURE_ERROR
            if task.status in (TaskStatus.FAILED, TaskStatus.CANCELED):
                logger.error(self._unfinished(project, args.force))
                return EXIT_INFRASTRUCTURE_ERROR
            declarations = await project.get_declarations()
            took = await _run_seconds(task)
        except AristotleAPIError as e:
            logger.error(f"{e}\nNothing was written. {later}")
            return exit_code_for(e)

        if task.status == TaskStatus.COMPLETE_WITH_ERRORS:
            # A run that leaves its properties unproved, as SETUP_PROMPT asks, ends COMPLETE_WITH_ERRORS.
            logger.info(
                "Aristotle proposed the properties; setup leaves proving them to `aristotle ci`."
                if _copied(declarations)
                else INCOMPLETE_ENDING
            )
        published = await self._download(project, declarations, args.force)
        if isinstance(published, int):
            return published
        return self._write(declarations, project, args.force, [task], took, published=published)

    async def _download(self, project: Project, declarations: list[Declaration], force: bool) -> dict[str, str] | int:
        """The Lean files of ``project`` that a ``lean`` entry may need, as _published() gives them, or the exit code
        after saying why they couldn't be downloaded."""
        try:
            return await _published(project, declarations)
        except (AristotleAPIError, OSError) as e:
            reason = str(e) if isinstance(e, AristotleAPIError) else (e.strerror or str(e))
            logger.error(
                f"The files of project {project.project_id}'s Lean statements couldn't be downloaded, so nothing was "
                f"written: {reason}\n" + shell_hint("Once that is fixed, run it again with", self._from(project, force))
            )
            return exit_code_for(e) if isinstance(e, AristotleAPIError) else EXIT_INFRASTRUCTURE_ERROR

    def _save(self, files: list[str], published: Mapping[str, str], force: bool) -> list[str]:
        """Save each of ``files`` under the root as ``published`` holds it, unless the file there already holds that,
        and return those saved. Nothing is saved while any of them differs from what is there, or is a link there,
        unless ``force``, which replaces the link with the file.

        Raises:
            _FilesDiffer: naming those that differ and those that are links, without ``force``.
            ValueError: saved_path() refuses one's path, as when a link leads it out of the root, or a folder on its
                path is a link, beyond which git tracks no file, ``force`` or not.
            OSError: one couldn't be read or saved.
        """
        targets = {file: saved_path(self._root, file) for file in files}
        for file, target in targets.items():
            if (linked := statements.linked_folder(self._root, file)) is not None:
                folder = Path(self._root, *linked.split("/"))
                raise ValueError(
                    f"{_shown(folder)} is a symbolic link, and git tracks no file beyond one, such as {_shown(target)}"
                )
        new: list[str] = []
        differ: list[str] = []
        links: list[str] = []
        for file, target in targets.items():
            if target.is_symlink():
                # `aristotle ci` refuses a link in a statement file's place, whatever it leads to.
                links.append(file)
                continue
            try:
                existing = target.read_bytes()
            except FileNotFoundError:
                new.append(file)
                continue
            try:
                if statements.normalized(existing) == published[file]:
                    continue
            except UnicodeDecodeError:
                pass
            differ.append(file)
        replaced = differ + links
        if replaced and not force:
            reasons = []
            if differ:
                one = len(differ) == 1
                reasons.append(
                    f"{', '.join(_shown(targets[file]) for file in differ)} already {'exists' if one else 'exist'}, "
                    f"and {'differs from the file' if one else 'differ from the files'} Aristotle published there"
                )
            if links:
                one = len(links) == 1
                reasons.append(
                    f"{', '.join(_shown(targets[file]) for file in links)} "
                    f"{'is a symbolic link' if one else 'are symbolic links'}, where `aristotle ci` needs "
                    f"{'the file' if one else 'the files'} Aristotle published"
                )
            raise _FilesDiffer(
                f"{', and '.join(reasons)}, so nothing was written. To replace {'it' if len(replaced) == 1 else 'them'}"
            )
        for file in new + replaced:
            try:
                targets[file].parent.mkdir(parents=True, exist_ok=True)
                _write_file(targets[file], published[file], replace=file in replaced)
            except OSError as e:
                # Named for the file, not the temporary one a replacement is written to first.
                raise OSError(e.errno, e.strerror or str(e), str(targets[file])) from e
        return [file for file in files if file in new or file in replaced]

    def _ci_flags(self) -> list[str]:
        """The --directory and --manifest that `aristotle ci` needs at the top level of the checkout to read the
        manifest as setup wrote it."""
        top = scope.local_root(self._path.parent.resolve())
        try:
            flags = [] if self._root == top else ["--directory", _path_arg(self._root.relative_to(top))]
            if "--manifest" in self._target:
                flags += ["--manifest", _path_arg(os.path.relpath(self._path.parent.resolve() / self._path.name, top))]
        except ValueError:
            # The folder set up is outside the manifest's checkout, or on another drive: no one command reads both.
            return []
        return flags

    def _unfinished(self, project: Project, force: bool) -> str:
        """What setup says of a setup run that failed or was cancelled, which leaves nothing written."""
        again = f"Run `aristotle ci setup` again, or write {_shown(self._path)} from what it did with"
        return "The setup run did not finish, so nothing was written. " + shell_hint(again, self._from(project, force))

    def _from(self, project: Project, force: bool) -> list[str]:
        """The command that writes this manifest from ``project``."""
        return [
            "aristotle",
            "ci",
            "setup",
            "--from",
            project.project_id,
            *self._target,
            *(["--force"] if force else []),
        ]

    def _write(
        self,
        declarations: list[Declaration],
        project: Project,
        force: bool,
        tasks: Sequence[AgentTask],
        took: float | None,
        copied: bool = False,
        run: AgentTask | None = None,
        ci: _CiRun | None = None,
        published: Mapping[str, str] | None = None,
    ) -> int:
        """Write the proposed properties to the manifest, with a time budget from ``took``, the length of the run they
        come from, ``run`` when named, and say what to do next; ``tasks`` and ``copied`` as in _proposals, which takes
        the manifest ``ci``, the `aristotle ci` run copied, checked. A property stated in a file of ``published``, as
        _proposals takes it, is a ``lean`` entry, and that file, with those of ``published`` it imports, is saved under
        the root first, replacing one that differs only with ``force``."""
        if run is None:
            ran, noted = "the run it was written from", "The run this was written from"
        else:
            ran = f"the run that set its properties, task {run.agent_task_id},"
            noted = f"The run that set these properties, task {run.agent_task_id},"
        published = published or {}
        found = _proposals(
            declarations,
            self._root,
            tasks,
            copied=copied,
            checked=ci.checked if ci is not None else None,
            ci_run=ci.task_id if ci is not None else None,
            published=published,
            conversation=project.conversation,
        )
        properties = found.properties
        if not properties:
            logger.error(f"Aristotle proposed no properties, so nothing was written. See {project.web_url()}")
            return EXIT_VERIFICATION_FAILED
        # A copied manifest's lean entry names a file its repository committed, which needn't be among those published.
        stated = {p.file: published[p.file] for p in properties if p.file is not None and p.file in published}
        files = list(statements.with_imports(stated, published.get))
        try:
            saved = self._save(files, published, force)
        except _FilesDiffer as e:
            logger.error(shell_hint(str(e), self._from(project, force=True)))
            return EXIT_USAGE_ERROR
        except (OSError, ValueError) as e:
            if isinstance(e, OSError):
                where = f"{_shown(Path(os.fsdecode(e.filename)))}: " if e.filename else ""
                reason = f"{where}{e.strerror or e}"
            else:
                reason = str(e)
            logger.error(
                f"Could not save the Lean statements' files, so the manifest was not written: {reason}\n"
                + shell_hint("Once that is fixed", self._from(project, force))
            )
            return EXIT_INFRASTRUCTURE_ERROR if isinstance(e, OSError) else EXIT_USAGE_ERROR

        text = manifest.render(
            properties,
            header=[
                "Properties `aristotle ci` checks on every run.",
                f"Written by `aristotle ci setup` from {project.web_url()}",
                "Review each one before you commit this file: CI fails on a refuted property unless it is marked "
                'expect = "refuted", and on a proved one that is.',
            ],
            notes=found.notes,
            max_wall_time_seconds=(budget := _budget_seconds(took)),
            budget_note=(
                f"{noted} took {_minutes(took)} min. The budget allows half as long again, and at least an hour."
                if took is not None
                else None
            ),
        )
        shown = _shown(self._path)
        try:
            _write_file(self._path, text, replace=force)
        except FileExistsError:
            logger.error(
                f"{shown} was created while setup ran, so it was not replaced. "
                + shell_hint("To replace it", self._from(project, force=True))
            )
            return EXIT_USAGE_ERROR
        except OSError as e:
            logger.error(
                f"Could not write {shown}: {e.strerror or e}\n"
                + shell_hint("Once that is fixed", self._from(project, force))
            )
            return EXIT_INFRASTRUCTURE_ERROR

        # git runs in the manifest's directory unless that is the working directory.
        here = self._path.parent.resolve() == Path.cwd().resolve()
        git = ["git"] if here else ["git", "-C", _path_arg(_shown(self._path.parent.resolve()))]
        count = len(properties)
        lines = [f"Wrote {shown} with {count} {'property' if count == 1 else 'properties'}:"]
        for p in properties:
            kind = "" if p.kind is manifest.Kind.NATURAL_LANGUAGE else f" ({p.kind})"
            assumes = f" Assumes: {p.assumptions}" if p.assumptions else ""
            where = f" in {p.file}" if p.file is not None else ""
            lines.append(f"  {p.id}{kind}: {p.statement}{where}{assumes}")
        if files:
            there = [file for file in files if file not in saved]
            said = [f"Saved the files of its Lean statements from the run: {', '.join(saved)}."] if saved else []
            if there:
                already = "Already" if saved else "The files of its Lean statements are already"
                said.append(f"{already} there as published: {', '.join(there)}.")
            said.append(
                "Commit them as they are: Aristotle checks a lean property only on the statement it published, "
                "unchanged."
            )
            lines.append(" ".join(said))
        if took is not None:
            longer = " Give the CI job longer than that." if budget > DEFAULT_MAX_WALL_TIME_SECONDS else ""
            lines.append(f"Its time budget is {budget // 60} minutes; {ran} took {_minutes(took)}.{longer}")
        review = f"Review the properties and edit {self._path.name}" if files else "Review them and edit the file"
        dry_run = ["aristotle", "ci", "--dry-run", *self._target]
        if in_repository := _in_repository(self._path.parent):
            # git runs in the manifest's folder, from which the statements' files are named.
            folder = self._path.parent.resolve()
            paths = [_path_arg(self._path.name), *(_path_arg(_relative(self._root / file, folder)) for file in files)]
            add = [*git, "add", "--", *paths]
            commit = [*git, "commit", "-m", f"Add {self._path.name}"]
        if in_repository and files:
            # The dry run reads a lean property's files only once git tracks them.
            stage = (
                "stage it with the files of its Lean statements, which `aristotle ci` reads only once git tracks them"
            )
            lines.append(shell_hint(f"{review} as you see fit, then {stage}", add))
            lines.append(shell_hint("check it without starting a run", dry_run))
            # Named, the files are committed as they are now, edits since staging them included.
            lines.append(shell_hint("and commit them", [*commit, "--", *paths]))
        else:
            lines.append(shell_hint(f"{review} as you see fit, then check it without starting a run", dry_run))
            if in_repository:
                lines.append(shell_hint("and commit it", add, commit))
        if in_repository:
            if (flags := self._ci_flags()) and flags != self._target:
                lines.append(
                    shell_hint(
                        "In CI, `aristotle ci` starts from the checkout's top level, so the job reads this manifest with",
                        ["aristotle", "ci", *flags],
                    )
                )
        else:
            lines.append(f"{shown} is outside any git repository, so `aristotle ci` reads it only with --manifest.")
        logger.info("\n".join(lines))
        if ci is not None and ci.checked is None:
            logger.warning(
                f"Project {project.project_id}'s files {ci.lost}, so the properties the project lists are written from "
                "Aristotle's descriptions, which may lose the kinds, `assumptions` and `expect` that manifest gave them, "
                "and one it lists nothing under is left out: compare them with that manifest before you commit."
            )
        elif ci is not None and ci.expect_unchecked:
            logger.warning(
                f"Project {project.project_id}'s `aristotle ci` run was recorded before `aristotle ci` recorded "
                'expectations, so which properties this marks expect = "refuted" is as the project\'s files have it, '
                "which may not be what that run checked: make sure it is what you mean before you commit."
            )
        if found.expect_proved:
            one = len(found.expect_proved) == 1
            logger.warning(
                f"Aristotle proved {', '.join(found.expect_proved)}, though the manifest this copies expects "
                f"{'it' if one else 'them'} to be refuted, so `aristotle ci` fails on {'it' if one else 'them'} as "
                f'{"it stands" if one else "they stand"}: remove expect = "refuted" from {"it" if one else "each"} if '
                f"{'it' if one else 'each'} should hold."
            )
        if found.unbuilt:
            one = len(found.unbuilt) == 1
            logger.warning(
                f"Aristotle reports that the committed {'statement' if one else 'statements'} of "
                f"{', '.join(found.unbuilt)} no longer {'builds' if one else 'build'} against the code, so "
                f"`aristotle ci` fails on {'it' if one else 'them'} as {'it stands' if one else 'they stand'}. Make the "
                f"code fit {'it' if one else 'them'} again, or replace {'the property' if one else 'the properties'}: "
                "in plain language, or with a statement a new run publishes for the code as it is now."
            )
        if found.rooted:
            one = len(found.rooted) == 1
            # A run `ci setup` started just now is the newest there is.
            newer = (
                f" To check {'it' if one else 'them'} as {'a lean property' if one else 'lean properties'}, set up from "
                "a new run, whose statements import modules from the top of the repository."
                if copied
                else ""
            )
            logger.warning(
                f"{', '.join(found.rooted)} {'isn' if one else 'aren'}'t written as "
                f"{'a lean property' if one else 'lean properties'}: {'its' if one else 'each'} Lean statement imports "
                "modules that Lean finds only when the statement's top folder, such as Spec/, is the root of the Lean "
                "sources. `aristotle ci` builds from the top of the repository, so "
                f"{'the statement' if one else 'the statements'} wouldn't build in a run. "
                f"{'Its' if one else 'Each'} comment names those modules and their files.{newer}"
            )
        if found.already_refuted:
            logger.warning(
                f"Aristotle already refuted {', '.join(found.already_refuted)}, so `aristotle ci` fails on "
                f"{'it' if len(found.already_refuted) == 1 else 'them'} as it stands. {REFUTED_RULE}"
            )
        if found.expected_to_fail:
            one = len(found.expected_to_fail) == 1
            logger.warning(
                f"Aristotle expects {', '.join(found.expected_to_fail)} to be refuted, though its run didn't settle "
                f"{'it' if one else 'them'}: `aristotle ci` fails on {'it' if one else 'one'} if Aristotle refutes it, "
                f"and if it gets no verdict only with --fail-on no-verdict. {REFUTED_RULE}"
            )
        if found.deliberate:
            one = len(found.deliberate) == 1
            logger.warning(
                f"Aristotle says {', '.join(found.deliberate)} "
                f"{'shows a counterexample' if one else 'show counterexamples'} on purpose, so "
                f'{"it is" if one else "they are"} written with expect = "refuted": `aristotle ci` passes a deliberate '
                "counterexample while it stays refuted, and fails it once it is proved. Make sure each one is "
                "deliberate: if not, remove that line."
            )
        if found.run_tied:
            logger.warning(
                f"Check {', '.join(found.run_tied)} before you commit: --from copies a run's properties as they are, "
                "and these may depend on that run. Each one's comment says why."
            )
        if found.shortened:
            one = len(found.shortened) == 1
            logger.warning(
                f"Check {', '.join(found.shortened)} before you commit: Aristotle suggested {'it' if one else 'them'} "
                f"on its own, and {'its statement is' if one else 'each statement is'} only the start of Aristotle's "
                f"description. {'Its' if one else 'Each'} comment has the rest, in case the statement needs it."
            )
        if found.kept_whole:
            one = len(found.kept_whole) == 1
            logger.warning(
                f"Check {', '.join(found.kept_whole)} before you commit: Aristotle suggested {'it' if one else 'them'} "
                f"on its own, and {'its statement is' if one else 'each statement is'} all of Aristotle's description, "
                "which may end with remarks, such as why the property holds. Remove any you find."
            )
        if found.missing:
            absent = list(dict.fromkeys(found.missing.values()))
            one = len(found.missing) == 1
            logger.warning(
                f"{', '.join(found.missing)} {'is' if one else 'are'} about "
                f"{'a file that isn' if len(absent) == 1 else 'files that aren'}'t in the repository: "
                f"{', '.join(absent)}. Correct {'it' if one else 'each'}, or track "
                f"{'that file' if len(absent) == 1 else 'those files'}, before you commit."
            )
        if found.unregistered:
            one = len(found.unregistered) == 1
            them = "it" if one else "them"
            logger.warning(
                f"The project this copies has no property under {', '.join(found.unregistered)}, which its "
                f"`aristotle ci` run's manifest lists, as when the run never got to {them} or a run removed {them}, so "
                f"{'it is' if one else 'they are'} written as the manifest had {them}, with no verdict yet: remove "
                f"{'it if you no longer want it' if one else 'any you no longer want'} checked."
            )
        if found.restated:
            one = len(found.restated) == 1
            logger.warning(
                f"A later run changed {', '.join(found.restated)} after the `aristotle ci` run this copies, and may have "
                f"restated {'it' if one else 'them'}, but {'its statement is' if one else 'their statements are'} the "
                f"manifest's: compare {'it' if one else 'each'} with how Aristotle describes {'it' if one else 'them'} "
                f"in {'its comment' if one else 'each comment'} before you commit."
            )
        return EXIT_SUCCESS
