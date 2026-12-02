"""Copy in src/, README.md, action.yml and docs/ lists no languages, so a language launch needs no change to it."""

import ast
import functools
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DOCS_LANGUAGES = "https://aristotle.harmonic.fun/docs/faq#which-languages-can-aristotle-verify"
# A language Aristotle verifies, or C++; SystemVerilog is Verilog, and Ctrl-C, C#, C_KIND, C:\x, .C or C-style is none.
NAME = re.compile(r"(?<![^\W_]|[+#.^-])(?:(?:System)?Verilog|C\+\+|C(?!-|:[\\/\w.`])|Rust)(?!_*[^\W_]|[+#])")
# What comes before a name that leads its line: a heading's hashes, the cells before it in a row, or an item's mark,
# then up to two openers such as "For a".
LEAD_MARK = re.compile(
    r"[ \t]*(?:(?P<heading>#{1,6})|(?P<cells>\|(?:[^|\n]*\|)*)|[>*+_-]|\d+[.)])[ \t*_`\[]*"
    r"(?:(?:[Aa]n?|[Tt]he|[Ff]or|[Ii]n)[ \t]+[*_`\[]*){0,2}"
)
HEADING = re.compile(r"^[ \t]*(#{1,6})[ \t]", re.MULTILINE)
FENCE = re.compile(r"^ *```.*?^ *```", re.MULTILINE | re.DOTALL)
# An aside in parentheses, which puts no words between two names unless it names a language itself.
ASIDE = re.compile(r"\([^()]*\)")
# The end of a sentence or a paragraph, which "e.g." and "i.e." don't make.
SENTENCE_END = re.compile(r"(?<!\be\.g)(?<!\bi\.e)[.!?]\s|\n\s*\n")
# The most words between two names in a list; "Verilog designs as well as C programs" has four.
WORDS_BETWEEN = 5
# Places that must name languages, as (file, words around a whole list, or around the later of two names leading lines).
ALLOWED = {
    # Suffixes of each language's files.
    ("src/aristotlelib/project.py", "Suffixes of a C or Rust file"),
    ("docs/aristotle-in-ci.md", "SystemVerilog (`.v`, `.sv`, `.svh`, `.vh`), C (`.c`, `.h`), and Rust (`.rs`)"),
    # The syntax `ci setup` reads in each language.
    ("src/aristotlelib/cli/ci_setup.py", "such as a Verilog parameter or a C macro"),
    ("src/aristotlelib/cli/ci_setup.py", "a C or Verilog macro"),
    ("src/aristotlelib/cli/ci_setup.py", "with a C or Rust type suffix"),
    # A property that names an assertion or a function, each in one language.
    ("docs/aristotle-in-ci.md", "name a SystemVerilog assertion or a C function"),
}


def _texts(path: str, source: str) -> Iterator[tuple[int, str]]:
    """Each (line, text) of the file ``path`` that a reader sees: in Python, each string as Python joins it."""
    if not path.endswith(".py"):
        yield 1, source
        return
    f_string_parts: set[int] = set()
    for node in ast.walk(ast.parse(source.removeprefix("\ufeff"))):
        if isinstance(node, ast.JoinedStr):
            f_string_parts.update(map(id, node.values))
            yield node.lineno, "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in f_string_parts:
            yield node.lineno, node.value


def _language(name: re.Match[str]) -> str:
    return name[0].removeprefix("System")


def _line_start(text: str, at: int) -> int:
    return text.rfind("\n", 0, at) + 1


def _lead(text: str, name: re.Match[str]) -> str | None:
    """The kind of line ``name`` leads, if any: a heading's hashes, a pipe per cell up to it, or "" for others."""
    start = _line_start(text, name.start())
    lead = LEAD_MARK.fullmatch(text, start, name.start())
    if lead is not None:
        return lead["heading"] or "|" * (lead["cells"] or "").count("|")
    return "" if not text[start : name.start()].strip() and text.startswith(":", name.end()) else None


def _apart(text: str, first: re.Match[str], second: re.Match[str], kind: str) -> bool:
    """Whether a heading at ``kind``'s level or above, any for a cell or an item, sits between the two names' lines."""
    level = len(kind) if kind.startswith("#") else 6
    headings = HEADING.finditer(text, text.index("\n", first.end()), _line_start(text, second.start()))
    return any(len(heading[1]) <= level for heading in headings)


def _line_of(text: str, at: int) -> str:
    end = text.find("\n", at)
    return " ".join(text[_line_start(text, at) : len(text) if end == -1 else end].split())


def _close(blanked: str, names: list[re.Match[str]]) -> list[tuple[int, int]]:
    """Each (start, end) of names of two or more languages in ``blanked``, each close to the next in one sentence."""
    merged: list[tuple[int, int]] = []
    for first, second in zip(names, names[1:]):
        between = blanked[first.end() : second.start()]
        if _language(first) == _language(second) or SENTENCE_END.search(between):
            continue
        if len(re.findall(r"[^\W_]+", between)) > WORDS_BETWEEN:
            continue
        if merged and merged[-1][1] == first.end():
            merged[-1] = (merged[-1][0], second.end())
        else:
            merged.append((first.start(), second.end()))
    return merged


def _lead_pairs(unfenced: str, names: list[re.Match[str]]) -> list[tuple[re.Match[str], re.Match[str]]]:
    """Each (first, second) of names of two languages leading lines of one kind in one section of ``unfenced``."""
    leads: dict[str, list[re.Match[str]]] = {}
    for name in names:
        kind = _lead(unfenced, name)
        if kind is not None:
            leads.setdefault(kind, []).append(name)
    pairs = []
    for kind, alike in leads.items():
        pairs += [
            (first, second)
            for first, second in zip(alike, alike[1:])
            if _language(first) != _language(second) and not _apart(unfenced, first, second, kind)
        ]
    return pairs


def _line_number(path: str, line: int, text: str, at: int) -> int:
    return line if path.endswith(".py") else line + text.count("\n", 0, at)


def _phrase_around(path: str, text: str, start: int, end: int) -> str | None:
    """The phrase in ALLOWED for the file ``path`` that holds ``text[start:end]`` where it stands, if any."""
    for allowed_path, phrase in sorted(ALLOWED):
        if allowed_path != path:
            continue
        for match in re.finditer(r"\s+".join(map(re.escape, phrase.split())), text):
            if match.start() <= start and end <= match.end():
                return phrase
    return None


def _lists(path: str, source: str) -> list[tuple[int, str, str | None]]:
    """Each (line, words, phrase) for a list in the file ``path``, the phrase in ALLOWED around it or its later lead."""
    found = []
    for line, text in _texts(path, source):
        blanked = ASIDE.sub(lambda aside: aside[0] if NAME.search(aside[0]) else " " * len(aside[0]), text)
        unfenced = FENCE.sub(lambda fence: re.sub(r"[^\n]", " ", fence[0]), blanked)
        names = list(NAME.finditer(blanked))
        close = _close(blanked, names)
        for start, end in close:
            words = " ".join(text[start:end].split())
            found.append((_line_number(path, line, text, start), words, _phrase_around(path, text, start, end)))
        for first, second in _lead_pairs(unfenced, names):
            if any(start <= second.start() < end for start, end in close):
                continue
            words = f"{_line_of(text, first.start())} … {_line_of(text, second.start())}"
            phrase = _phrase_around(path, text, second.start(), second.end())
            found.append((_line_number(path, line, text, second.start()), words, phrase))
    return sorted(found, key=lambda listed: listed[:2])


@functools.cache
def _found() -> list[tuple[str, int, str, str | None]]:
    """Each (file, line, words, phrase) for a list of languages in the copy, as _lists() gives it."""
    files = [*sorted((REPO / "src").rglob("*.py")), REPO / "README.md", REPO / "action.yml"]
    files += sorted((REPO / "docs").rglob("*.md"))
    found = []
    for file in files:
        path = file.relative_to(REPO).as_posix()
        found += [(path, *listed) for listed in _lists(path, file.read_text(encoding="utf-8"))]
    return found


def test_no_copy_lists_languages():
    listed = [f"{path}:{line}: {words}" for path, line, words, phrase in _found() if phrase is None]

    assert not listed, (
        f"Name no language: link {DOCS_LANGUAGES}, which stays current. A place that must name languages goes in "
        "ALLOWED.\n" + "\n".join(listed)
    )


def test_every_allowed_phrase_still_holds_a_list():
    stale = sorted(ALLOWED - {(path, phrase) for path, _, _, phrase in _found()})

    assert not stale, "\n".join(f"{path}: {phrase}" for path, phrase in stale)


@pytest.mark.parametrize(
    ("path", "source", "found"),
    [
        ("README.md", "It verifies Verilog, C, and Rust.", [(1, "Verilog, C, and Rust")]),
        ("README.md", "Send Rust or C code.", [(1, "Rust or C")]),
        ("README.md", "Aristotle verifies C and Verilog", [(1, "C and Verilog")]),
        ("README.md", "**Verilog**, `C` & *Rust*", [(1, "Verilog**, `C` & *Rust")]),
        ("README.md", "It verifies _Verilog_, _C_, and __Rust__.", [(1, "Verilog_, _C_, and __Rust")]),
        ("README.md", "Verilog/C/C++ sources", [(1, "Verilog/C/C++")]),
        ("README.md", "SystemVerilog as well as Rust", [(1, "SystemVerilog as well as Rust")]),
        ("README.md", "Verilog designs as well as C programs", [(1, "Verilog designs as well as C")]),
        ("README.md", "hardware, e.g. Verilog, and software, e.g. C", [(1, "Verilog, and software, e.g. C")]),
        ("README.md", "Send code.\nIt verifies Verilog and,\nfrom today, C.", [(2, "Verilog and, from today, C")]),
        ("README.md", "Verilog (`.v`, `.sv`, `.svh`) and C (`.c`)", [(1, "Verilog (`.v`, `.sv`, `.svh`) and C")]),
        ("README.md", "a design (Verilog) or a C program", [(1, "Verilog) or a C")]),
        (
            "README.md",
            "| Language | Proves |\n|---|---|\n| **Verilog** | Liveness over every trace of each design |\n"
            "| **C** | No undefined behavior |",
            [(4, "| **Verilog** | Liveness over every trace of each design | … | **C** | No undefined behavior |")],
        ),
        (
            "docs/x.md",
            "- Verilog: liveness over every trace of the design.\n- C: no undefined behavior.",
            [(2, "- Verilog: liveness over every trace of the design. … - C: no undefined behavior.")],
        ),
        (
            "docs/x.md",
            "- Verilog: the design.\n\n- C: the program.",
            [(3, "- Verilog: the design. … - C: the program.")],
        ),
        (
            "docs/x.md",
            "- For a Verilog design, name its top module.\n- For a C program, name its headers.",
            [(2, "- For a Verilog design, name its top module. … - For a C program, name its headers.")],
        ),
        (
            "docs/x.md",
            "| [Verilog](verilog.md) | Liveness over every trace. |\n| [C](c.md) | Memory safety. |",
            [(2, "| [Verilog](verilog.md) | Liveness over every trace. | … | [C](c.md) | Memory safety. |")],
        ),
        (
            "docs/x.md",
            "| Domain | Language |\n|---|---|\n| Hardware. | Verilog |\n| Software. | C |",
            [(4, "| Hardware. | Verilog | … | Software. | C |")],
        ),
        (
            "docs/x.md",
            "## What gets verified\n\n### Verilog\n\nLiveness over every trace.\n\n### C\n\nMemory safety.",
            [(7, "### Verilog … ### C")],
        ),
        (
            "docs/x.md",
            "### Verilog\n\n#### Filelist\n\n```bash\n# the filelist\n```\n\n### C\n\nMemory safety.",
            [(9, "### Verilog … ### C")],
        ),
        (
            "docs/x.md",
            "## Verilog\n\n- C models go up too.\n\n## Rust\n\nNo undefined behavior.",
            [(5, "## Verilog … ## Rust")],
        ),
        (
            "docs/x.md",
            "**Verilog.** Liveness over every trace\nof the design.\n\n**C.** Memory safety.",
            [(4, "**Verilog.** Liveness over every trace … **C.** Memory safety.")],
        ),
        ("action.yml", 'description: "Prove properties of your C and Rust code."', [(1, "C and Rust")]),
        ("src/aristotlelib/x.py", 'X = (\n    "Verilog, "\n    "C and Rust"\n)\n', [(2, "Verilog, C and Rust")]),
        ("src/aristotlelib/x.py", 'X = f"It verifies {first}, Verilog and {last}, C."', [(1, "Verilog and {}, C")]),
        ("src/aristotlelib/x.py", 'def f():\n    """Verify a\n    Verilog or C project."""\n', [(2, "Verilog or C")]),
        ("src/aristotlelib/x.py", '\ufeffX = "It verifies Verilog and C."\n', [(1, "Verilog and C")]),
        (
            "src/aristotlelib/x.py",
            'X = "Languages:\\n  Verilog: name the filelist.\\n  C: name the headers too.\\n"',
            [(1, "Verilog: name the filelist. … C: name the headers too.")],
        ),
    ],
)
def test_finds(path: str, source: str, found: list[tuple[int, str]]):
    assert [(line, words) for line, words, _ in _lists(path, source)] == found


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("README.md", "Press Ctrl-C, Ctrl+C or ^C to stop a Verilog run."),
        ("docs/x.md", "A drive-relative path in a Verilog filelist, such as `C:x.v`, stops the command."),
        ("docs/x.md", "A Verilog filelist on the `C:` drive works."),
        ("docs/x.md", "A filelist line such as `C:\\rtl\\top.v` names a Verilog file on another drive."),
        ("README.md", "Verilog is done. C is next."),
        ("README.md", "Verilog and SystemVerilog"),
        ("README.md", "A C# codebase or a Verilog design"),
        ("README.md", "a .C file, and C-style comments in Verilog"),
        ("README.md", "a C_KIND or Verilog property"),
        ("README.md", "A Verilog block\n\nC files"),
        ("README.md", "The Verilog filelist names each source file it uploads, then a C one."),
        ("README.md", "a SystemVerilog assertion that must hold, or the C function"),
        ("docs/x.md", "### Verilog\n\nLiveness.\n\n## Other\n\n### C\n\nMemory safety."),
        ("docs/x.md", "## Verilog\n\n- C files go up too."),
        ("docs/x.md", "| Verilog | Liveness. |\n| Memory safety. | C |"),
        ("docs/x.md", "- The design names a Verilog top.\n- The program names a C header."),
        ("src/aristotlelib/x.py", 'SUFFIXES = {".v": "Verilog", ".c": "C", ".rs": "Rust"}'),
        ("src/aristotlelib/x.py", "# Verilog, C and Rust\nX = 1\n"),
    ],
)
def test_lets_through(path: str, source: str):
    assert _lists(path, source) == []


@pytest.mark.parametrize("between", ["\n", "; "])
def test_an_allowed_phrase_lets_through_only_the_list_it_holds(between: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys.modules[__name__], "ALLOWED", {("src/aristotlelib/x.py", "Suffixes of a C or Rust file")})
    source = f'X = "Suffixes of a C or Rust file."{between}Y = "It verifies C or Rust code."\n'
    line = 1 + between.count("\n")

    assert _lists("src/aristotlelib/x.py", source) == [
        (1, "C or Rust", "Suffixes of a C or Rust file"),
        (line, "C or Rust", None),
    ]


def test_a_phrase_around_a_later_lead_lets_through_only_that_pair(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys.modules[__name__], "ALLOWED", {("README.md", "## C++ builds")})
    source = "## Verilog designs\n\nA filelist.\n\n## C++ builds\n\nFlags.\n\n## Rust crates\n\nCargo.\n"

    assert _lists("README.md", source) == [
        (5, "## Verilog designs … ## C++ builds", "## C++ builds"),
        (9, "## C++ builds … ## Rust crates", None),
    ]
