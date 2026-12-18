"""The Lean statements a manifest's ``lean`` properties name: the committed files that hold them, which `aristotle ci`
checks before the upload, and what a run registered for each, which it checks against those files after the run."""

import dataclasses
import functools
import os
import re
import stat
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from pathlib import Path

from aristotlelib import local_file_utils
from aristotlelib.ci.manifest import LEAN_SUFFIX, MAX_LISTED_PROPERTIES, Kind, Manifest, RequestedProperty, generated
from aristotlelib.declaration import Declaration, DeclarationFailureReason, DeclarationStatus

DOES_NOT_BUILD = "Doesn't build:"
"""Starts the description of a ``lean`` property whose committed statement no longer builds against the code, as a
run's prompt asks Aristotle to write it."""

NOT_THE_COMMITTED_STATEMENT = "not the committed statement"
"""The result label of a ``lean`` property for which a run registered a statement other than the one its committed
file holds, whatever its verdict."""

STATEMENT_DOES_NOT_BUILD = "statement doesn't build"
"""The result label of a ``lean`` property whose committed statement, Aristotle reports, no longer builds against the
code."""

_TRIMMED = " \t\r\n\v\f"
"""Trimmed from both ends of each line when a statement is looked for in its file, as Aristotle trims them."""

_HEADER_MODIFIERS = ("public", "meta")
"""Words that may come before ``import`` in a Lean file's header."""

_MODULE_PART = re.compile(r"«[^»]*»|[^.«»]+")
"""One dot-separated part of a Lean module's name, ``«»``-quoted or not."""

_LIBRARIES = (
    "Aesop",
    "Batteries",
    "Cli",
    "ImportGraph",
    "Init",
    "Iris",
    "Lake",
    "Lean",
    "LeanSearchClient",
    "Mathlib",
    "Plausible",
    "ProofWidgets",
    "Qq",
    "SepLogic",
    "Std",
)
"""The packages whose modules Lean's toolchain, Mathlib and the libraries Aristotle's translators use provide, by the
first part of their names."""

_DECLARING = ("def", "theorem", "lemma", "abbrev", "structure", "inductive", "class", "instance", "opaque", "axiom")
"""Keywords that declare a name in Lean."""

_DECLARES = re.compile(rf"(?:^|\s)(?:{'|'.join(_DECLARING)})\s+(?P<name>(?:«[^»]*»|[^\s:({{\[⦃«])+)")
"""A declaring keyword, and the name it declares."""

_ATTRIBUTE = re.compile(r"\s*(?:@\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)+")
"""A line that holds only attributes, such as ``@[simp]``."""

_COMMAND_IN = re.compile(r"\s*(?:open|set_option|omit|include|variable|attribute)\b.*\sin\s*")
"""A line that holds only a command scoped to the declaration below it, such as ``open Classical in``."""

_CONTINUING = re.compile(r"\||(?:where|termination_by|decreasing_by|deriving)\b")
"""Starts a line that goes on with the declaration above it, even at the declaration's own indent."""

_SCOPE = re.compile(
    r"\s*(?:@\[(?:[^\[\]]|\[[^\[\]]*\])*\]\s*)*(?:(?:noncomputable|public|meta)\s+)*"
    r"(?P<command>namespace|section|mutual|end)(?!\S)[ \t]*(?P<name>(?:«[^»]*»|[^\s«])*)(?P<rest>.*)"
)
"""A line that opens a scope, a ``namespace`` or a ``section``, perhaps named, and the section perhaps ``noncomputable``,
``public`` or ``meta`` past attributes, or a ``mutual`` block, or that closes one with ``end``, perhaps named, and what
follows the name."""

_ESCAPE = re.compile(r"\\.")
"""A backslash and the character it escapes, as in a string's ``\\"``."""

_SCOPE_WORD = re.compile(r"\b(?:namespace|section|mutual|end)\b")
"""A word that opens or closes a scope, wherever it stands in a line."""

_RAW_STRING = re.compile(r'(?<![\w.])r#*"')
"""Opens a raw string, as ``r"`` or ``r#"`` does, in which a backslash escapes nothing."""

_SAYS_IT_DOES_NOT_BUILD = re.compile(
    r"[\s>#]*(?P<marks>[*_`]*)(?:doesn['\u2019]t|does\s+not)\s+build(?P=marks)?"
    r"(?:[ \t]*[:.,;\-\u2013\u2014]|[ \t]*(?=\()|[ \t]*(?:\n|$)"
    r"|[ \t]+(?:any[ \t]?more|now|(?:against|with|on)\b[^:\n]{0,60}?)(?P=marks)?[ \t]*:)(?P=marks)?",
    re.IGNORECASE,
)
"""How a description starts that says its statement no longer builds, past a heading's or a quote's marks: the words,
in emphasis or not, then a colon, comma, semicolon, dash, full stop, line break, opening parenthesis or the end, or a
phrase such as "against the code" or "anymore" and a colon."""


class StatementFileError(Exception):
    """Raised when a ``lean`` property's file can't go up as committed; the message names each such file and why."""


@dataclasses.dataclass(frozen=True)
class Failure:
    """Why a ``lean`` property fails whatever its verdict: the label it is reported under, and a sentence saying why."""

    label: str
    reason: str


def normalized(content: bytes) -> str:
    """``content``, a Lean file, as Aristotle compares one: UTF-8, with each CRLF line ending read as LF.

    Raises:
        UnicodeDecodeError: it isn't UTF-8.
    """
    return content.replace(b"\r\n", b"\n").decode("utf-8")


def _found(text: str, snippet: str) -> tuple[list[int], list[str]]:
    """The 0-based lines of ``text`` where ``snippet``'s lines start to occur one after another, each line compared
    with the whitespace around it trimmed, as Aristotle finds a property's statement in its file, and those lines,
    trimmed, without the blank ones around them; no line for a snippet with no other line."""
    wanted = [line.strip(_TRIMMED) for line in snippet.split("\n")]
    while wanted and not wanted[0]:
        wanted.pop(0)
    while wanted and not wanted[-1]:
        wanted.pop()
    if not wanted:
        return [], wanted
    lines = [line.strip(_TRIMMED) for line in text.split("\n")]
    starts = [
        start
        for start in range(len(lines) - len(wanted) + 1)
        if lines[start] == wanted[0] and lines[start : start + len(wanted)] == wanted
    ]
    return starts, wanted


def occurrences(text: str, snippet: str) -> int:
    """How many times ``snippet`` occurs in ``text``, as _found() finds it."""
    return len(_found(text, snippet)[0])


def declared_name(snippet: str) -> str | None:
    """The name that the first line of code of ``snippet``, Lean, declares, past comments, docstrings, attribute lines
    and lines such as ``open Classical in``, as written; None where that line declares none."""
    stripped = _without_comments(snippet).split("\n")
    code = [
        line for line in stripped if line.strip() and not (_ATTRIBUTE.fullmatch(line) or _COMMAND_IN.fullmatch(line))
    ]
    declared = _DECLARES.search(code[0]) if code else None
    if declared is None:
        return None
    # A universe list, as in ``f.{u}``, leaves its dot on the name.
    return declared["name"].rstrip(".")


def declared_at(text: str, first: int, last: int) -> str | None:
    """The name that lines ``first`` to ``last``, 1-based, of ``text``, Lean, declare, as declared_name() reads them alone
    and with the file's comments taken out, which tells a line inside a comment that opens above them from code; None
    where the two readings differ."""
    alone = declared_name("\n".join(text.split("\n")[first - 1 : last]))
    in_file = declared_name("\n".join(_without_comments(text).split("\n")[first - 1 : last]))
    return alone if alone == in_file else None


def namespace_at(text: str, line: int) -> str | None:
    """The namespace that ``text``, Lean, has open at the start of its 1-based ``line``, as ``A.B``, each part as
    written, by the scopes that the lines above it open and close, outside comments, one for each part of a name: ""
    where none is, and None where it is unsure: where an ``end`` closes more than are open, a scope's line holds more
    than its name, a ``namespace`` has none on its line, a word that opens or closes a scope stands anywhere but at the
    start of its line, or a line above holds a string it doesn't close, which may hold what reads as a comment or a
    scope, a raw string, or a character literal of a quote."""
    # Each open scope's part of the namespace: "" for a section's or a mutual block's.
    scopes: list[str] = []
    for code in _without_comments(text).split("\n")[: line - 1]:
        unescaped = _ESCAPE.sub("", code)
        # A character literal of a quote or a raw string throws the count of a line's strings off.
        if unescaped.count('"') % 2 or "'\"'" in unescaped or _RAW_STRING.search(code):
            return None
        if (scope := _SCOPE.match(code)) is None:
            if _SCOPE_WORD.search(code):
                return None
            continue
        if scope["rest"].strip() or (scope["command"] == "namespace" and not scope["name"]):
            return None
        parts = _MODULE_PART.findall(scope["name"]) or [""]
        if scope["command"] == "end":
            if len(parts) > len(scopes):
                return None
            del scopes[len(scopes) - len(parts) :]
        else:
            scopes += parts if scope["command"] == "namespace" else [""] * len(parts)
    return ".".join(part for part in scopes if part)


def cited_lines(text: str, lines: tuple[int, int]) -> str | None:
    """The text of ``lines``, the first and last, 1-based, of ``text``, as a conversation's property cites its
    statement; None where ``text`` has no such lines, as another version of the file has."""
    first, last = lines
    held = text.removesuffix("\n").split("\n")
    if not 1 <= first <= last <= len(held):
        return None
    return "\n".join(held[first - 1 : last])


def cited(text: str, lines: tuple[int, int]) -> tuple[str, str] | None:
    """The Lean text of ``lines`` in ``text``, as cited_lines() gives it, and the name the declaration there gives in
    full, with the namespace around it; None where cited_lines() gives none, or declared_at() or namespace_at() is
    unsure of the name."""
    code = cited_lines(text, lines)
    if code is None:
        return None
    declared = declared_at(text, *lines)
    namespace = namespace_at(text, lines[0])
    if declared is None or namespace is None:
        return None
    rooted = declared.startswith("_root_.")
    name = declared.removeprefix("_root_.") if rooted or not namespace else f"{namespace}.{declared}"
    return code, name


def whole_declaration(text: str, snippet: str, identifier: str) -> bool:
    """Whether ``snippet``, which occurs once in ``text``, is the whole declaration of ``identifier`` there: its first
    line of code, past comments, docstrings, attribute lines and lines such as ``open Classical in``, declares a name
    that ``identifier`` ends with, and it runs to the end of that declaration, where the next line that isn't blank is
    indented no deeper than the snippet's first line and doesn't go on with the declaration, as a match arm or a
    ``where`` clause does. Where the declared name has no namespace of its own, the one around it isn't checked, as a
    registered name needn't be Lean's."""
    starts, wanted = _found(text, snippet)
    if len(starts) != 1:
        return False
    declared = declared_name(snippet)
    if declared is None:
        return False
    name = declared.replace("«", "").replace("»", "").removeprefix("_root_.")
    whole = identifier.replace("«", "").replace("»", "")
    if whole != name and not whole.endswith(f".{name}"):
        return False
    lines = text.split("\n")
    first = lines[starts[0]]
    depth = len(first) - len(first.lstrip(" \t"))
    after = next((line for line in lines[starts[0] + len(wanted) :] if line.strip(_TRIMMED)), None)
    if after is None:
        return True
    return len(after) - len(after.lstrip(" \t")) <= depth and not _CONTINUING.match(after.lstrip(" \t"))


# Cached: each of a specification's statements reads its whole file without comments.
@functools.lru_cache(maxsize=16)
def _without_comments(text: str) -> str:
    """``text``, Lean, with its ``--`` comments and nested ``/- -/`` comments, docstrings included, taken out; a comment
    left open runs to the end."""
    kept: list[str] = []
    i, end, depth = 0, len(text), 0
    while i < end:
        if depth == 0 and text.startswith("--", i):
            newline = text.find("\n", i)
            i = end if newline == -1 else newline
        elif text.startswith("/-", i):
            depth, i = depth + 1, i + 2
        elif depth and text.startswith("-/", i):
            depth, i = depth - 1, i + 2
        else:
            if depth == 0 or text[i] == "\n":
                kept.append(text[i])
            i += 1
    return "".join(kept)


def _tokens(text: str) -> Iterator[str]:
    """The words of ``text``, a Lean file, from its start, with its ``--`` and nested ``/- -/`` comments skipped and a
    ``«»``-quoted name read whole; a comment left open ends them."""
    i, end = 0, len(text)
    while i < end:
        if text[i].isspace():
            i += 1
        elif text.startswith("--", i):
            newline = text.find("\n", i)
            i = end if newline == -1 else newline + 1
        elif text.startswith("/-", i):
            depth, i = 1, i + 2
            while depth and i < end:
                if text.startswith("/-", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("-/", i):
                    depth, i = depth - 1, i + 2
                else:
                    i += 1
        else:
            start = i
            while i < end and not text[i].isspace() and not text.startswith(("--", "/-"), i):
                if text[i] == "«":
                    closing = text.find("»", i + 1)
                    i = end if closing == -1 else closing + 1
                else:
                    i += 1
            yield text[start:i]


def imports(text: str) -> list[str]:
    """The modules the header of ``text``, a Lean file, imports, in order: after an optional ``module`` and
    ``prelude``, each ``import`` command's, perhaps ``public``, ``meta`` or ``all``, up to the first word that is
    none of those."""
    tokens = _tokens(text)
    modules: list[str] = []
    token = next(tokens, None)
    for keyword in ("module", "prelude"):
        if token == keyword:
            token = next(tokens, None)
    while token is not None:
        while token in _HEADER_MODIFIERS:
            token = next(tokens, None)
        if token != "import":
            break
        token = next(tokens, None)
        if token == "all":
            token = next(tokens, None)
        if token is None:
            break
        modules.append(token)
        token = next(tokens, None)
    return modules


def module_path(module: str) -> str | None:
    """Where the source of the Lean module ``module`` is, ``/``-separated and relative to its package's root, as
    ``Spec/Setup.lean`` for ``Spec.Setup``; None for a name that can't be one."""
    parts = _MODULE_PART.findall(module)
    if ".".join(parts) != module:
        return None
    names = [part[1:-1] if part.startswith("«") else part for part in parts]
    if any(not name or name in (".", "..") or "/" in name or "\\" in name for name in names):
        return None
    return "/".join(names) + ".lean"


def follows(importer: str, path: str) -> bool:
    """Whether a statement relies on ``path``, a file that ``importer`` imports, as one it must be committed with: one
    in ``importer``'s own top folder, such as ``Spec/Setup.lean`` for ``Spec/Property.lean``, but no library and no
    interface Aristotle generates from the code, which each run installs or builds again."""
    folder = importer.split("/")[0] + "/" if "/" in importer else ""
    inside = path.startswith(folder) if folder else "/" not in path
    return inside and not generated(path)


def requires(importer: str, path: str) -> bool:
    """Whether the statement in ``importer``, a file in a folder, can't build without ``path``, a file it imports, as
    follows() takes it: of a file at the top, an import may be a library's, as ``import Mathlib`` is."""
    return "/" in importer and follows(importer, path)


def with_imports(texts: Mapping[str, str], read: Callable[[str], str | None]) -> dict[str, str]:
    """``texts``, which maps files to their text, with every other file they import, directly or not, as follows()
    takes it, that ``read`` gives the text of by its path, or None where there is none, sorted by path: for a lean
    property's file, the files a run must leave as they are."""
    found = dict(texts)
    pending = list(texts)
    while pending:
        importer = pending.pop()
        for module in imports(found[importer]):
            path = module_path(module)
            if path is None or path in found or not follows(importer, path):
                continue
            if (text := read(path)) is not None:
                found[path] = text
                pending.append(path)
    return dict(sorted(found.items()))


def missing_imports(texts: Mapping[str, str]) -> list[str]:
    """The files that ``texts``, which maps files to their text, import, as requires() takes them, and doesn't hold,
    sorted."""
    missing: set[str] = set()
    for importer, text in texts.items():
        for module in imports(text):
            path = module_path(module)
            if path is not None and path not in texts and requires(importer, path):
                missing.add(path)
    return sorted(missing)


def rooted_in_folder(importer: str, path: str) -> str | None:
    """Where ``path``, the source of a module that ``importer`` imports as module_path() places it, is when
    ``importer``'s top folder is the root of the Lean sources, as ``Spec/Fifo/Setup.lean`` for ``Fifo/Setup.lean``
    imported from ``Spec/Fifo/Property.lean``. None for an importer at the top, for a ``path`` that follows() takes or
    that Aristotle generates, for the root module of a folder Aristotle generates, for one in a package of _LIBRARIES
    unless the importer is in that package's folder and ``path`` isn't the package's root module, and where that is the
    importer itself, which no module imports."""
    if "/" not in importer or follows(importer, path) or generated(path):
        return None
    top, package = importer.split("/")[0], path.split("/")[0].removesuffix(LEAN_SUFFIX)
    if "/" not in path and generated(f"{package}/"):
        return None
    if package in _LIBRARIES and ("/" not in path or not importer.startswith(f"{top}/{package}/")):
        return None
    rooted = f"{top}/{path}"
    return None if rooted == importer else rooted


def rooted_imports(texts: Mapping[str, str], held: Collection[str]) -> list[tuple[str, str]]:
    """Each module that ``texts``, which maps files to their text, import, and that a file of ``held``, by path, holds
    only where rooted_in_folder() places it, with that file, in the order they import them: modules of a layout whose
    Lean sources are rooted at a folder, such as ``Spec/``, which `aristotle ci` doesn't set up."""
    found: dict[str, str] = {}
    for importer, text in texts.items():
        for module in imports(text):
            path = module_path(module)
            if path is None or path in held:
                continue
            rooted = rooted_in_folder(importer, path)
            if rooted is not None and rooted in held:
                found.setdefault(module, rooted)
    return list(found.items())


def unheld_imports(texts: Mapping[str, str], held: Collection[str]) -> list[str]:
    """The modules that ``texts``, which maps files to their text, import, in the order they import them, whose sources,
    as module_path() places them, neither ``texts`` nor ``held``, files by path, holds, there or under a folder other
    than the statements' own, as a package's source folder holds them, leaving out a module of a package of _LIBRARIES
    unless generated() names its file: the interfaces and libraries a run generates or installs in the project, and any
    other module the upload lacks."""
    folders = tuple(f"{file.split('/')[0]}/" for file in texts if "/" in file)
    # Each held file outside the statements' folders by its path below each folder on its way.
    below: set[str] = set()
    for file in held:
        if not file.startswith(folders):
            parts = file.split("/")
            below.update("/".join(parts[depth:]) for depth in range(1, len(parts)))
    modules: dict[str, None] = {}
    for text in texts.values():
        for module in imports(text):
            path = module_path(module)
            if path is None or (path.split("/")[0].removesuffix(LEAN_SUFFIX) in _LIBRARIES and not generated(path)):
                continue
            if path not in texts and path not in held and path not in below:
                modules[module] = None
    return list(modules)


def lean_properties(manifest: Manifest) -> list[RequestedProperty]:
    """The manifest's ``lean`` properties, in its order."""
    return [p for p in manifest.properties if p.kind is Kind.LEAN]


def committed(
    root: Path, manifest: Manifest, upload: Collection[Path], tracked: Collection[str], ignore_rules: Mapping[Path, str]
) -> dict[str, str]:
    """The text of each ``lean`` property's file under ``root``, and of each file of its folder that it imports,
    directly or not, as requires() takes it, by path and sorted by it, as normalized() reads it: a file of the
    ``upload`` set, which git ``tracked`` lists, by ``/``-separated path, ignore rules aside. A file at the top follows
    an import only to a file the upload holds.

    Raises:
        StatementFileError: naming each of them that won't go up as committed, with the ids that name it, up to
            MAX_LISTED_PROPERTIES ids in all, past which it counts the lean properties' files, and why: it isn't in the
            checkout, git doesn't track it, it is beyond a folder that is a link or leads out of the checkout, an ignore
            rule holds it back, by ``ignore_rules``, which holds each such file with the rule if known, else "", it is
            named like a credential, or it isn't a regular file, can't be read as its permissions stand, as
            local_file_utils.is_unreadable() tells, or isn't UTF-8.
        OSError: reading one failed otherwise, as for one another program holds open on Windows, which the upload
            would fail on too, naming it.
    """
    naming: dict[str, list[str]] = {}
    for requested in lean_properties(manifest):
        assert requested.file is not None
        naming.setdefault(requested.file, []).append(f"requested_properties.{requested.id}")
    uploaded = set(upload)
    texts: dict[str, str] = {}
    # The text of each file whose imports are followed: those that go up, and those the checkout holds that don't.
    sources: dict[str, str] = {}
    problems: list[str] = []
    # Each file that can't go up is named once, by what reached it first.
    failed: set[str] = set()
    # The ids still to name, MAX_LISTED_PROPERTIES in all, and the lean properties' files past them, counted instead.
    left = MAX_LISTED_PROPERTIES
    unlisted = 0
    for file, names in naming.items():
        try:
            texts[file] = sources[file] = _read(root, file, uploaded, tracked, ignore_rules)
        except StatementFileError as e:
            failed.add(file)
            if left:
                shown = names[:left]
                left -= len(shown)
                named = shown if len(shown) == len(names) else [*shown, f"{len(names) - len(shown):,} more"]
                problems.append(f"{file}, which {' and '.join(named)} {'names' if len(names) == 1 else 'name'}, {e}")
            else:
                unlisted += 1
            if (held := _held_back_text(root, file, uploaded)) is not None:
                sources[file] = held
    # In the order the files were reached, so an import is named with the first file that imports it.
    pending = deque(sources)
    while pending:
        importer = pending.popleft()
        for module in imports(sources[importer]):
            path = module_path(module)
            if path is None or path in sources or path in failed or not follows(importer, path):
                continue
            if not requires(importer, path) and Path(path) not in uploaded:
                continue
            try:
                texts[path] = sources[path] = _read(root, path, uploaded, tracked, ignore_rules)
            except StatementFileError as e:
                failed.add(path)
                problems.append(f"{path}, which {importer} imports, {e}")
                if (held := _held_back_text(root, path, uploaded)) is None:
                    continue
                sources[path] = held
            pending.append(path)
    if unlisted:
        problems.append(f"... and {unlisted:,} more {'file' if unlisted == 1 else 'files'} that lean properties name")
    if problems:
        raise StatementFileError(
            "Each lean property's file, and the files of its folder it imports, must go up as committed, and "
            + ("this one can't:" if len(problems) == 1 else "these can't:")
            + "".join(f"\n  {problem}" for problem in problems)
        )
    return dict(sorted(texts.items()))


def _held_back_text(root: Path, file: str, upload: Collection[Path]) -> str | None:
    """The text of ``file``, which doesn't go up, as normalized() reads it from the checkout under ``root``, so its
    imports can be followed: None where the ``upload`` holds it, as a link or a file that isn't UTF-8 does, or it is
    named like a credential, a link leads it out of the checkout, or it isn't a regular file there or can't be read."""
    path = Path(file)
    if path in upload or local_file_utils.is_secret_path(path, root):
        return None
    if _leaves(root, path):
        return None
    try:
        if not stat.S_ISREG(os.lstat(root / path).st_mode):
            return None
        return normalized((root / path).read_bytes())
    except (OSError, UnicodeDecodeError):
        return None


def _read(root: Path, file: str, upload: Collection[Path], tracked: Collection[str], rules: Mapping[Path, str]) -> str:
    """The text of ``file``, a ``lean`` property's, as committed() reads it.

    Raises:
        StatementFileError: why it won't go up as committed, to follow its name.
        OSError: reading it failed other than as local_file_utils.is_unreadable() tells, naming it.
    """
    path = Path(file)
    # Before anything under the link is looked at, even a tracked file there, as where a folder was replaced by one.
    if (linked := linked_folder(root, file)) is not None:
        raise StatementFileError(
            f"is under {linked}, which is a symbolic link, and git tracks no file beyond one, so it doesn't go up. "
            "Keep the statements' files in a folder that isn't a link."
        )
    if _leaves(root, path):
        raise StatementFileError(
            "leads out of the checkout through a folder on its path, as a Windows junction can. Keep the statements' "
            "files in a folder in the checkout."
        )
    try:
        mode: int | None = os.lstat(root / path).st_mode
    except FileNotFoundError:
        mode = None
    except OSError as e:
        raise StatementFileError(f"can't be read: {e.strerror or e}.") from e
    if path not in upload:
        if path in rules:
            rule = rules[path]
            raise StatementFileError(
                f"is tracked, but an ignore rule{f' ({rule})' if rule else ''} holds it back from the upload. "
                f"To let it through, {local_file_utils.LET_THROUGH_ADVICE}"
            )
        if file in tracked:
            raise StatementFileError("is tracked, but doesn't go up, as the warnings above say.")
        if mode is None:
            raise StatementFileError("isn't in the checkout. Commit the file `aristotle ci setup` saved there.")
        raise StatementFileError(
            "isn't tracked by git, so it doesn't go up. Add it with `git add`, and if an ignore rule matches it, "
            "let it through the rule first."
        )
    if local_file_utils.is_secret_path(path, root):
        raise StatementFileError(
            "is named like a credential, or is in a folder that holds credentials, so it never goes up."
        )
    if mode is None:
        raise StatementFileError("is tracked, but the checkout has no file there.")
    if stat.S_ISLNK(mode):
        raise StatementFileError("is a symbolic link. Commit the file Aristotle published in its place.")
    if not stat.S_ISREG(mode):
        raise StatementFileError("is not a file.")
    try:
        return normalized((root / path).read_bytes())
    except OSError as e:
        if not local_file_utils.is_unreadable(e):
            # Not the checkout's permissions, as for a file another program holds open on Windows, which the upload
            # would fail on too; named as the archive names it where a read's error names no file.
            if e.filename is None:
                e.filename = os.fspath(root / path)
            raise
        raise StatementFileError(f"can't be read: {e.strerror or e}.") from e
    except UnicodeDecodeError:
        raise StatementFileError("isn't UTF-8 text, so it isn't the file Aristotle published there.") from None


def _leaves(root: Path, path: Path) -> bool:
    """Whether the folder of ``path``, under ``root``, leads out of it once links are followed, as through a Windows
    junction, so nothing in it is read; a link at ``path`` itself is the read's to refuse."""
    return not Path(os.path.realpath(root / path.parent)).is_relative_to(os.path.realpath(root))


def linked_folder(root: Path, file: str) -> str | None:
    """The first folder on ``file``'s ``/``-separated path under ``root`` that is a symbolic link, beyond which git
    tracks no file, by its ``/``-separated path; None where there is none."""
    parts = file.split("/")[:-1]
    for depth in range(1, len(parts) + 1):
        # Not Path.is_symlink(), which raises before Python 3.14 where a folder can't be looked at: the read says why.
        if os.path.islink(Path(root, *parts[:depth])):
            return "/".join(parts[:depth])
    return None


def build_error(description: str) -> str | None:
    """The build error ``description``, a property's, gives after the words that start it, as the prompt has a run start
    one whose Lean statement no longer builds, DOES_NOT_BUILD, its spelling and punctuation aside: "" where it gives
    none, and None where it doesn't start so."""
    said = _SAYS_IT_DOES_NOT_BUILD.match(description)
    return None if said is None else description[said.end() :].strip()


def does_not_build(declaration: Declaration) -> bool:
    """Whether Aristotle reports that the Lean statement ``declaration`` registers doesn't build: by its failure reason,
    or, from a server without that reason, by the description of a property without a verdict, which starts
    DOES_NOT_BUILD as build_error() reads it."""
    if declaration.failure_reason == DeclarationFailureReason.STATEMENT_CHECK_FAILED:
        return True
    verdict = declaration.status in (DeclarationStatus.PROVED, DeclarationStatus.REFUTED)
    return not verdict and build_error(declaration.description or "") is not None


def registered(requested: RequestedProperty, declaration: Declaration, text: str | None) -> Declaration:
    """``declaration``, what a conversation registered under a ``lean`` property's id, as failure() takes what a run with
    tasks registers: with the Lean text and name of the lines its public specification cites in ``text``, the
    committed text of the file ``requested`` names, as cited() reads them. Where it cites none, as when the run didn't
    publish that file, it has no Lean text, and ``requested``'s statement as its name, since the label a conversation
    registers a property under is no Lean name."""
    lines = declaration._lean_lines
    stated = cited(text, lines) if lines is not None and text is not None else None
    code, name = stated or ("", requested.statement)
    return declaration.model_copy(update={"lean_code": code, "name": name})


def failure(
    requested: RequestedProperty, declaration: Declaration, text: str | None, changed: Collection[str] = ()
) -> Failure | None:
    """Why ``declaration``, what a run registered under a ``lean`` property's id, fails the property whatever its
    verdict, by ``text``, the committed text of the file ``requested`` names, None where it couldn't be read, and
    ``changed``, the files the statement relies on that the run published changed: it isn't the committed statement, or
    Aristotle reports that statement doesn't build. None where neither holds."""
    checked = declaration.failure_reason == DeclarationFailureReason.STATEMENT_CHECK_FAILED
    # A row with no Lean text and no other file names no other statement, so a counterexample or a build report on it,
    # its text and file perhaps taken by a reproducer, is the committed statement's.
    unnamed = not declaration.lean_code and declaration.filename in ("", requested.file)
    refuted = declaration.status == DeclarationStatus.REFUTED and not requested.expect_refuted
    if changed:
        versions = "version" if len(changed) == 1 else "versions"
        reason = f"The run changed {', '.join(changed)}, which its statement relies on, from the committed {versions}."
    elif declaration.name != requested.statement:
        reason = f"Aristotle registered it as {declaration.name}, not as {requested.statement}."
    elif refuted and unnamed:
        return None
    elif declaration.filename != requested.file and not (unnamed and does_not_build(declaration)):
        where = f"in {declaration.filename}" if declaration.filename else "with no file"
        reason = f"Aristotle registered it {where}, not in {requested.file}."
    # Aristotle places a registered statement where its file holds it, so text the committed file doesn't hold is the
    # run's own, and so is any build error with it.
    elif declaration.lean_code and text is not None and occurrences(text, declaration.lean_code) != 1:
        reason = f"The statement Aristotle registered for it isn't the one {requested.file} holds."
    elif does_not_build(declaration):
        error = (declaration.failure_message or "").strip() if checked else ""
        said = "Aristotle reports that the committed statement no longer builds against the code"
        return Failure(STATEMENT_DOES_NOT_BUILD, f"{said}:\n{error}" if error else f"{said}.")
    elif not declaration.lean_code:
        reason = "Aristotle registered no Lean statement for it."
    elif text is None:
        reason = f"{requested.file} couldn't be read to compare with the statement Aristotle registered."
    elif not whole_declaration(text, declaration.lean_code, requested.statement):
        reason = (
            f"The Lean text Aristotle registered isn't the whole declaration of {requested.statement} in "
            f"{requested.file}."
        )
    else:
        return None
    # A failed check that gets this far was of another statement, or of one built against files the run changed.
    if checked and (error := (declaration.failure_message or "").strip()):
        reason = f"{reason} Aristotle reports that the statement it registered doesn't build:\n{error}"
    return Failure(NOT_THE_COMMITTED_STATEMENT, reason)
