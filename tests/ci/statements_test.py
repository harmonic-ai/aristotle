"""Tests for aristotlelib.ci.statements."""

import dataclasses
import errno
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from aristotlelib.ci import manifest, statements
from aristotlelib.ci.manifest import Kind, RequestedProperty
from aristotlelib.ci.statements import Failure, StatementFileError
from aristotlelib.declaration import DeclarationEvidence, DeclarationFailureReason, DeclarationStatus
from tests.ci.conftest import make_declaration

PROPERTY = """module

public import AristotleHWOut.Public.Fifo
public import Spec.Setup

/-- The FIFO never accepts a write while it is full. -/
@[expose] public def fifo_no_overflow : Prop :=
  ∀ T : Execution, ClockAssumptions T → NoOverflow T
"""

STATEMENT = """/-- The FIFO never accepts a write while it is full. -/
@[expose] public def fifo_no_overflow : Prop :=
  ∀ T : Execution, ClockAssumptions T → NoOverflow T"""


def _lean(identifier: str = "Fifo.fifo_no_overflow", file: str = "Spec/Property.lean") -> RequestedProperty:
    return RequestedProperty("fifo_no_overflow", Kind.LEAN, identifier, file=file)


def _manifest(*properties: RequestedProperty) -> manifest.Manifest:
    return manifest.Manifest(path=Path("aristotle.toml"), properties=list(properties))


def test_a_lean_file_reads_as_utf8_with_crlf_line_endings_as_lf():
    assert (
        statements.normalized("def p : Prop :=\r\n  True\r\n\t-- ∀\r".encode()) == "def p : Prop :=\n  True\n\t-- ∀\r"
    )


def test_a_lean_file_that_is_not_utf8_does_not_read():
    with pytest.raises(UnicodeDecodeError):
        statements.normalized(b"def p\xff")


@pytest.mark.parametrize(
    "snippet, count",
    [
        (STATEMENT, 1),
        ("\n\n" + STATEMENT.replace("\n", "\n    ") + "\n\n", 1),
        ("@[expose] public def fifo_no_overflow : Prop :=", 1),
        (STATEMENT.replace("NoOverflow", "NoUnderflow"), 0),
        ("@[expose] public def fifo_no_overflow : Prop := ∀ T : Execution, ClockAssumptions T → NoOverflow T", 0),
        ("\n \n", 0),
        ("", 0),
    ],
    ids=["exact", "indented-between-blank-lines", "one-line", "changed", "joined", "blank", "empty"],
)
def test_a_statement_is_found_line_by_line_with_the_whitespace_around_each_line_trimmed(snippet: str, count: int):
    assert statements.occurrences(PROPERTY, snippet) == count


def test_a_statement_written_twice_occurs_twice():
    assert statements.occurrences(PROPERTY + "\n-- A copy:\n" + STATEMENT + "\n", STATEMENT) == 2


@pytest.mark.parametrize(
    "text, modules",
    [
        (PROPERTY, ["AristotleHWOut.Public.Fifo", "Spec.Setup"]),
        ("import Spec.Setup\nimport Mathlib\n\ndef x := 1\nimport Spec.Late\n", ["Spec.Setup", "Mathlib"]),
        ("prelude\nimport Init.Core\n", ["Init.Core"]),
        ("module\npublic meta import Spec.Tactics\nimport all Spec.Private\n", ["Spec.Tactics", "Spec.Private"]),
        (
            "-- import Spec.Commented\n/- import Spec.Block /- nested -/ import Spec.Still -/\nimport Spec.Setup\n",
            ["Spec.Setup"],
        ),
        ("import «My Spec».Setup--comment\nimport Spec.Next", ["«My Spec».Setup", "Spec.Next"]),
        ("public def x := 1\nimport Spec.Setup\n", []),
        ("/- an open comment\nimport Spec.Setup\n", []),
        ("import", []),
        ("", []),
    ],
    ids=[
        "module",
        "header-ends",
        "prelude",
        "modifiers",
        "comments",
        "quoted",
        "no-header",
        "open-comment",
        "bare",
        "empty",
    ],
)
def test_the_imports_are_read_from_the_header_alone(text: str, modules: list[str]):
    assert statements.imports(text) == modules


@pytest.mark.parametrize(
    "module, path",
    [
        ("Spec.Setup", "Spec/Setup.lean"),
        ("Spec", "Spec.lean"),
        ("«My Spec».Setup", "My Spec/Setup.lean"),
        ("«a.b».c", "a.b/c.lean"),
        ("Spec..Setup", None),
        ("Spec.«»", None),
        ("«..».Setup", None),
        ("Spec/Setup", None),
        ("«Spec", None),
    ],
)
def test_a_module_is_at_its_name_as_a_path(module: str, path: str | None):
    assert statements.module_path(module) == path


def test_the_read_only_files_are_the_statements_files_and_what_they_import_from_the_upload():
    upload = {
        "Spec/Setup.lean": "import Spec.Defs\nimport Mathlib\n",
        "Spec/Defs.lean": "import Spec.Setup\n",
        "Spec/Unused.lean": "",
    }

    read_only = statements.with_imports({"Spec/Property.lean": PROPERTY}, upload.get)

    assert read_only == {
        "Spec/Defs.lean": upload["Spec/Defs.lean"],
        "Spec/Property.lean": PROPERTY,
        "Spec/Setup.lean": upload["Spec/Setup.lean"],
    }
    assert list(read_only) == sorted(read_only)


SETUP = "module\n\npublic import AristotleHWOut.Public.Fifo\n\n@[expose] public def NoOverflow : Prop := True\n"
BOTH = ["Spec/Property.lean", "Spec/Setup.lean"]


@pytest.fixture
def checkout(git_repo: Path) -> Path:
    (git_repo / "Spec").mkdir()
    (git_repo / "Spec" / "Property.lean").write_bytes(PROPERTY.replace("\n", "\r\n").encode())
    (git_repo / "Spec" / "Setup.lean").write_bytes(SETUP.encode())
    return git_repo


def test_a_committed_statement_file_and_the_spec_file_it_imports_read_as_aristotle_compares_them(checkout: Path):
    texts = statements.committed(checkout, _manifest(_lean()), [Path(p) for p in BOTH], set(BOTH), {})

    assert texts == {"Spec/Property.lean": PROPERTY, "Spec/Setup.lean": SETUP}


def test_a_manifest_without_a_lean_property_reads_no_file(checkout: Path):
    nl = RequestedProperty("p", Kind.NATURAL_LANGUAGE, "It holds.")

    assert statements.committed(checkout, _manifest(nl), [], set(), {}) == {}


def _problem(checkout: Path, *properties: RequestedProperty, upload=(), tracked=(), rules=None) -> str:
    with pytest.raises(StatementFileError) as e:
        statements.committed(checkout, _manifest(*properties), [Path(p) for p in upload], set(tracked), rules or {})
    return str(e.value)


def test_an_untracked_statement_file_is_named_with_each_property_that_names_it(checkout: Path):
    second = RequestedProperty("fifo_no_underflow", Kind.LEAN, "Fifo.fifo_no_underflow", file="Spec/Property.lean")

    assert _problem(checkout, _lean(), second, upload=["Spec/Setup.lean"], tracked=["Spec/Setup.lean"]) == (
        "Each lean property's file, and the files of its folder it imports, must go up as committed, and this one "
        "can't:\n"
        "  Spec/Property.lean, which requested_properties.fifo_no_overflow and "
        "requested_properties.fifo_no_underflow name, isn't tracked by git, so it doesn't go up. Add it with "
        "`git add`, and if an ignore rule matches it, let it through the rule first."
    )


def test_a_statement_file_names_a_hundred_of_the_properties_that_name_it_then_counts_the_rest(checkout: Path):
    properties = [
        RequestedProperty(f"p{i:03}", Kind.LEAN, "Fifo.fifo_no_overflow", file="Spec/Property.lean") for i in range(150)
    ]

    message = _problem(checkout, *properties, upload=["Spec/Setup.lean"], tracked=["Spec/Setup.lean"])

    named = " and ".join(f"requested_properties.p{i:03}" for i in range(100))
    assert (
        f"  Spec/Property.lean, which {named} and 50 more name, isn't tracked by git, so it doesn't go up." in message
    )


def test_the_statement_files_past_a_hundred_properties_are_counted_last(checkout: Path):
    """After the files they import, which are named with a listed file that imports them."""
    properties = []
    for i in range(150):
        (checkout / "Spec" / f"P{i:03}.lean").write_text(
            f"module\n\npublic import Spec.Setup\n\ndef p{i:03} : Prop := True\n"
        )
        properties.append(RequestedProperty(f"p{i:03}", Kind.LEAN, f"p{i:03}", file=f"Spec/P{i:03}.lean"))

    lines = _problem(checkout, *properties).splitlines()

    assert len(lines) == 103
    assert lines[100].startswith("  Spec/P099.lean, which requested_properties.p099 names, isn't tracked by git,")
    assert lines[101].startswith("  Spec/Setup.lean, which Spec/P000.lean imports, isn't tracked by git,")
    assert lines[102] == "  ... and 50 more files that lean properties name"


def test_a_statement_file_beyond_a_folder_that_is_a_link_says_git_tracks_none_there(checkout: Path):
    (checkout / "Spec").rename(checkout / "Real")
    try:
        (checkout / "Spec").symlink_to("Real", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("needs the right to make symbolic links")

    message = _problem(checkout, _lean())

    assert (
        "  Spec/Property.lean, which requested_properties.fifo_no_overflow names, is under Spec, which is a symbolic "
        "link, and git tracks no file beyond one, so it doesn't go up. Keep the statements' files in a folder that "
        "isn't a link." in message
    )


def test_a_folder_link_out_of_the_checkout_reads_nothing_there(checkout: Path, tmp_path_factory):
    """Not even to follow the imports of the file it leads to, which would name modules from outside."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "x.lean").write_text("module\n\npublic import Ext.Secret\n")
    try:
        (checkout / "Ext").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("needs the right to make symbolic links")

    message = _problem(checkout, _lean(file="Ext/x.lean"))

    assert (
        "  Ext/x.lean, which requested_properties.fifo_no_overflow names, is under Ext, which is a symbolic link"
        in message
    )
    assert "Secret" not in message


def test_a_tracked_statement_file_under_a_folder_now_a_link_out_is_not_read(checkout: Path, tmp_path_factory):
    """As where the folder was replaced by a link after the file was committed."""
    outside = tmp_path_factory.mktemp("outside")
    (outside / "Property.lean").write_text("module\n\npublic import Spec.Secret\n")
    (checkout / "Spec").rename(checkout / "Moved")
    try:
        (checkout / "Spec").symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("needs the right to make symbolic links")

    message = _problem(checkout, _lean(), upload=BOTH, tracked=BOTH)

    assert (
        "  Spec/Property.lean, which requested_properties.fifo_no_overflow names, is under Spec, which is a symbolic "
        "link" in message
    )
    assert "Secret" not in message


def test_a_tracked_statement_file_whose_real_path_leaves_the_checkout_is_not_read(checkout: Path, monkeypatch):
    """As one beyond a Windows junction that leads out of it, which git reads as a folder, so the upload holds it."""
    real = os.path.realpath
    outside = os.fspath(checkout.parent / "elsewhere")

    def realpath(path, *args, **kwargs):
        resolved = real(path, *args, **kwargs)
        spec = real(checkout / "Spec")
        return outside + resolved[len(spec) :] if resolved == spec or resolved.startswith(spec + os.sep) else resolved

    monkeypatch.setattr(os.path, "realpath", realpath)
    read = Mock(side_effect=AssertionError("read"))
    monkeypatch.setattr(Path, "read_bytes", read)

    message = _problem(checkout, _lean(), upload=BOTH, tracked=BOTH)

    assert (
        "  Spec/Property.lean, which requested_properties.fifo_no_overflow names, leads out of the checkout through a "
        "folder on its path, as a Windows junction can." in message
    )
    read.assert_not_called()


def test_a_missing_statement_file_says_to_commit_the_one_setup_saved(checkout: Path):
    message = _problem(checkout, _lean(file="Spec/Gone.lean"))

    assert message.endswith(
        "  Spec/Gone.lean, which requested_properties.fifo_no_overflow names, isn't in the checkout. Commit the file "
        "`aristotle ci setup` saved there."
    )


def test_a_statement_file_an_ignore_rule_holds_back_names_the_rule(checkout: Path):
    message = _problem(
        checkout,
        _lean(),
        tracked=["Spec/Property.lean"],
        rules={Path("Spec/Property.lean"): ".gitignore:1: *.lean"},
    )

    assert (
        "Spec/Property.lean, which requested_properties.fifo_no_overflow names, is tracked, but an ignore rule "
        in message
    )
    assert (
        "(.gitignore:1: *.lean) holds it back from the upload. To let it through, add a line after its rule:" in message
    )


def test_a_statement_file_a_folder_rule_holds_back_gets_the_advice_for_a_folder(checkout: Path):
    message = _problem(
        checkout, _lean(), tracked=["Spec/Property.lean"], rules={Path("Spec/Property.lean"): ".gitignore:1: Spec/"}
    )

    assert "(.gitignore:1: Spec/) holds it back from the upload." in message
    assert (
        "If the rule matches a folder above the file, first let each folder through and ignore its contents" in message
    )


def test_a_tracked_statement_file_left_out_for_another_reason_says_only_that_it_does_not_go_up(checkout: Path):
    message = _problem(checkout, _lean(), upload=["Spec/Setup.lean"], tracked=BOTH)

    assert message.endswith(
        "Spec/Property.lean, which requested_properties.fifo_no_overflow names, is tracked, but doesn't go up, as the "
        "warnings above say."
    )


def test_a_tracked_statement_file_missing_from_the_checkout_says_so(checkout: Path):
    message = _problem(checkout, _lean(file="Spec/Gone.lean"), upload=["Spec/Gone.lean"], tracked=["Spec/Gone.lean"])

    assert message.endswith(
        "Spec/Gone.lean, which requested_properties.fifo_no_overflow names, is tracked, but the checkout has no file "
        "there."
    )


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
@pytest.mark.parametrize("outside", [False, True], ids=["to-a-file-in-the-checkout", "out-of-the-checkout"])
def test_a_statement_file_that_is_a_link_is_refused(checkout: Path, tmp_path_factory, outside: bool):
    target = tmp_path_factory.mktemp("outside") / "Property.lean" if outside else Path("Property.lean")
    if outside:
        target.write_text(PROPERTY, encoding="utf-8")
    (checkout / "Spec" / "Link.lean").symlink_to(target)

    message = _problem(checkout, _lean(file="Spec/Link.lean"), upload=["Spec/Link.lean"], tracked=["Spec/Link.lean"])

    assert message.endswith("is a symbolic link. Commit the file Aristotle published in its place.")


def test_a_statement_file_that_is_a_folder_is_refused(checkout: Path):
    (checkout / "Spec" / "Folder.lean").mkdir()

    message = _problem(
        checkout, _lean(file="Spec/Folder.lean"), upload=["Spec/Folder.lean"], tracked=["Spec/Folder.lean"]
    )

    assert message.endswith("Spec/Folder.lean, which requested_properties.fifo_no_overflow names, is not a file.")


def test_a_statement_file_that_is_not_utf8_is_refused(checkout: Path):
    (checkout / "Spec" / "Latin.lean").write_bytes(b"def caf\xe9 := 1\n")

    message = _problem(checkout, _lean(file="Spec/Latin.lean"), upload=["Spec/Latin.lean"], tracked=["Spec/Latin.lean"])

    assert message.endswith("isn't UTF-8 text, so it isn't the file Aristotle published there.")


def test_a_statement_file_named_like_a_credential_is_refused(checkout: Path):
    (checkout / ".ssh").mkdir()
    (checkout / ".ssh" / "Spec.lean").write_text(PROPERTY, encoding="utf-8")

    message = _problem(checkout, _lean(file=".ssh/Spec.lean"), upload=[".ssh/Spec.lean"], tracked=[".ssh/Spec.lean"])

    assert message.endswith(
        "is named like a credential, or is in a folder that holds credentials, so it never goes up."
    )


def test_every_statement_file_that_cannot_go_up_is_named_at_once(checkout: Path):
    message = _problem(
        checkout, _lean(), _lean(file="Spec/Gone.lean"), upload=["Spec/Setup.lean"], tracked=["Spec/Setup.lean"]
    )

    assert message.startswith(
        "Each lean property's file, and the files of its folder it imports, must go up as committed, and these can't:\n"
    )
    assert message.count("\n  ") == 2


def _registered(**kwargs) -> object:
    return make_declaration("Fifo.fifo_no_overflow", lean_code=STATEMENT, **kwargs)


def test_the_committed_statement_registered_as_named_has_no_failure():
    assert statements.failure(_lean(), _registered(), PROPERTY) is None


@pytest.mark.parametrize(
    "registered, reason",
    [
        (
            make_declaration("Fifo.fifo_no_overflow", filename="Spec/Mine.lean", lean_code=STATEMENT),
            "Aristotle registered it in Spec/Mine.lean, not in Spec/Property.lean.",
        ),
        (
            make_declaration("Fifo.fifo_no_overflow", filename="", lean_code=STATEMENT),
            "Aristotle registered it with no file, not in Spec/Property.lean.",
        ),
        (
            make_declaration("Fifo.fifo_no_overflow_v2", lean_code=STATEMENT),
            "Aristotle registered it as Fifo.fifo_no_overflow_v2, not as Fifo.fifo_no_overflow.",
        ),
        (make_declaration("Fifo.fifo_no_overflow"), "Aristotle registered no Lean statement for it."),
        (
            make_declaration("Fifo.fifo_no_overflow", lean_code=STATEMENT.replace("ClockAssumptions T → ", "")),
            "The statement Aristotle registered for it isn't the one Spec/Property.lean holds.",
        ),
    ],
    ids=["other-file", "no-file", "renamed", "no-statement", "restated"],
)
def test_a_statement_other_than_the_committed_one_fails_whatever_its_verdict(registered, reason: str):
    assert statements.failure(_lean(), registered, PROPERTY) == Failure(statements.NOT_THE_COMMITTED_STATEMENT, reason)


def test_a_statement_whose_file_could_not_be_read_fails():
    failure = statements.failure(_lean(), _registered(), None)

    assert failure == Failure(
        statements.NOT_THE_COMMITTED_STATEMENT,
        "Spec/Property.lean couldn't be read to compare with the statement Aristotle registered.",
    )


@pytest.mark.parametrize(
    "description",
    [
        "Doesn't build: unknown identifier 'full'",
        "  doesn’t BUILD: no field",
        "Does not build: unknown field",
        "**Doesn't build:** unknown field",
        "Doesn't build - unknown field",
        "Doesn't build against the code: unknown identifier 'count'",
    ],
)
@pytest.mark.parametrize("status", [DeclarationStatus.IN_PROGRESS, DeclarationStatus.FAILED])
def test_a_statement_aristotle_reports_no_longer_builds_fails_without_a_verdict(description: str, status):
    registered = _registered(status=status, description=description)

    assert statements.failure(_lean(), registered, PROPERTY) == Failure(
        statements.STATEMENT_DOES_NOT_BUILD,
        "Aristotle reports that the committed statement no longer builds against the code.",
    )


@pytest.mark.parametrize(
    "status, evidence",
    [(DeclarationStatus.PROVED, None), (DeclarationStatus.REFUTED, DeclarationEvidence.COUNTEREXAMPLE)],
)
def test_a_verdict_outweighs_a_description_that_says_the_statement_does_not_build(status, evidence):
    registered = _registered(status=status, evidence=evidence, description="Doesn't build: stale")

    assert statements.failure(_lean(), registered, PROPERTY) is None


@pytest.mark.parametrize(
    "lean_code",
    [
        "@[expose] public def fifo_no_overflow : Prop :=",
        "  ∀ T : Execution, ClockAssumptions T → NoOverflow T",
        "/-- The FIFO never accepts a write while it is full. -/",
    ],
    ids=["first-line", "body", "docstring"],
)
def test_part_of_the_committed_declaration_is_not_the_committed_statement(lean_code: str):
    failure = statements.failure(_lean(), _registered().model_copy(update={"lean_code": lean_code}), PROPERTY)

    assert failure == Failure(
        statements.NOT_THE_COMMITTED_STATEMENT,
        "The Lean text Aristotle registered isn't the whole declaration of Fifo.fifo_no_overflow in "
        "Spec/Property.lean.",
    )


def test_the_committed_declaration_without_its_docstring_is_the_committed_statement():
    without = "@[expose] public def fifo_no_overflow : Prop :=\n  ∀ T : Execution, ClockAssumptions T → NoOverflow T"

    assert statements.failure(_lean(), _registered().model_copy(update={"lean_code": without}), PROPERTY) is None


@pytest.mark.parametrize(
    ("text", "snippet", "whole"),
    [
        ("def f : Nat → Nat\n| 0 => 1\n| n+1 => n\n\ndef g := 1\n", "def f : Nat → Nat\n| 0 => 1", False),
        ("def f : Nat → Nat\n| 0 => 1\n| n+1 => n\n\ndef g := 1\n", "def f : Nat → Nat\n| 0 => 1\n| n+1 => n", True),
        ("def f : Nat → Nat\n  | n => g n\nwhere\n  g n := n\n", "def f : Nat → Nat\n  | n => g n", False),
        ("section\n  def f : Prop :=\n    True\n  def g : Prop := False\nend\n", "def f : Prop :=\n  True", True),
        ("section\n  def f : Prop :=\n    True\n  def g : Prop := False\nend\n", "def f : Prop :=", False),
        ("def «f g» : Prop := True\n", "def «f g» : Prop := True", True),
        ("theorem Fifo.f : True := by\n  trivial\n", "theorem Fifo.f : True := by\n  trivial", True),
        ("def f : Prop := True\n", "def ff : Prop := True", False),
        (
            "/-- Like def f, but weaker. -/\ndef weak : Prop := True\n\ndef f : Prop := False\n",
            "/-- Like def f, but weaker. -/\ndef weak : Prop := True",
            False,
        ),
        ("/-- The theorem f holds. -/\ndef f : Prop := True\n", "/-- The theorem f holds. -/", False),
        (
            "def helper : Prop :=\n  -- see theorem f\n  True\n\ntheorem f : True := trivial\n",
            "def helper : Prop :=\n  -- see theorem f\n  True",
            False,
        ),
        ("theorem B.f : True := trivial\n", "theorem B.f : True := trivial", False),
        (
            "/- Block\n   comment. -/\n-- Line comment.\n@[simp]\n@[aesop safe [constructors]] @[expose]\n"
            "theorem f : True := trivial\n",
            "/- Block\n   comment. -/\n-- Line comment.\n@[simp]\n@[aesop safe [constructors]] @[expose]\n"
            "theorem f : True := trivial",
            True,
        ),
        ("theorem f.{u} : True := trivial\n", "theorem f.{u} : True := trivial", True),
        ("theorem _root_.f : True := trivial\n", "theorem _root_.f : True := trivial", True),
        (
            "/-- It holds. -/\nopen Classical in\ntheorem f : True := by\n  trivial\n",
            "/-- It holds. -/\nopen Classical in\ntheorem f : True := by\n  trivial",
            True,
        ),
        (
            "set_option maxHeartbeats 400000 in\ntheorem f : True := by\n  trivial\n",
            "set_option maxHeartbeats 400000 in\ntheorem f : True := by\n  trivial",
            True,
        ),
        ("open Classical in\ntheorem f : True := trivial\n", "open Classical in", False),
    ],
    ids=[
        "arm-cut",
        "arms",
        "where-cut",
        "indented",
        "indented-cut",
        "quoted",
        "qualified",
        "other-name",
        "named-in-a-docstring",
        "docstring-alone",
        "named-in-a-comment",
        "other-namespace",
        "comments-and-attributes-first",
        "universes",
        "root",
        "open-in-first",
        "set-option-in-first",
        "open-in-alone",
    ],
)
def test_a_whole_declaration_runs_from_its_name_to_where_the_next_one_starts(text: str, snippet: str, whole: bool):
    name = "Fifo.«f g»" if "«" in snippet else "Fifo.f"

    assert statements.whole_declaration(text, snippet, name) is whole


@pytest.mark.parametrize(
    ("snippet", "name"),
    [
        ("@[expose] public def fifo_no_overflow : Prop :=\n  NoOverflow", "fifo_no_overflow"),
        ("/-- It holds. -/\n@[simp]\nopen Classical in\ntheorem Fifo.f : True := by\n  trivial", "Fifo.f"),
        ("def «f g» : Prop := True", "«f g»"),
        ("theorem f.{u} : True := trivial", "f"),
        ("theorem _root_.f : True := trivial", "_root_.f"),
        ("public import Spec.Setup", None),
        ("-- def f : Prop := True", None),
        ("", None),
    ],
    ids=["attributes", "past-comments", "quoted", "universes", "root", "no-declaration", "commented-out", "empty"],
)
def test_a_snippet_declares_the_name_its_first_line_of_code_declares(snippet: str, name: str | None):
    assert statements.declared_name(snippet) == name


@pytest.mark.parametrize(
    ("text", "namespace"),
    [
        ("def f : Prop := True\n", ""),
        ("namespace Fifo\n\ndef f : Prop := True\n\nend Fifo\n", "Fifo"),
        ("namespace A\nnamespace B.C\ndef f : Prop := True\nend B.C\nend A\n", "A.B.C"),
        ("namespace A\nsection\nnoncomputable section\nmutual\ndef f : Prop := True\n", "A"),
        ("@[expose] public section\nnamespace A\nend A\ndef f : Prop := True\n", ""),
        ("/- namespace A -/\n-- namespace B\ndef f : Prop := True\n", ""),
        ("namespaces : Nat := 1\ndef f : Prop := True\n", ""),
        ("namespace A.B\nend B\ndef f : Prop := True\n", "A"),
        ("namespace «Fifo».B\ndef f : Prop := True\n", "«Fifo».B"),
        ("namespace «my ns».B\ndef f : Prop := True\n", "«my ns».B"),
        ("namespace A\nnamespace B\nend A.B\ndef f : Prop := True\n", ""),
        ("end\ndef f : Prop := True\n", None),
        ("namespace A\nend A.B\ndef f : Prop := True\n", None),
        ('def s : String := "a /- b"\nnamespace B\ndef f : Prop := True\n', None),
        ('namespace A\ndef s : String := "a\nend\nb"\ndef f : Prop := True\n', None),
        ('def s : String := "count"\nnamespace B\ndef f : Prop := True\n', "B"),
        ('def s : String := "a\\"b"\nnamespace B\ndef f : Prop := True\n', "B"),
        ("namespace A end A\ndef f : Prop := True\n", None),
        ("namespace\n  A\ndef f : Prop := True\n", None),
        ("namespace A\nsection\nend\ndef f : Prop := True\n", "A"),
        ("namespace A\nmutual\ndef g : Nat := 1\nend\ndef f : Prop := True\n", "A"),
        ("namespace A\nsection S.T\nend S.T\ndef f : Prop := True\n", "A"),
        ("namespace A\n@[expose] public section\nend\ndef f : Prop := True\n", "A"),
        ("namespace A\npublic meta section\nend\ndef f : Prop := True\n", "A"),
        ('def c := (\'"\', "/-")\nnamespace B\ndef f : Prop := True\n', None),
        ("open Nat namespace Fifo\ndef f : Prop := True\n", None),
        ("namespace Fifo\ndef g : Nat := 1 end Fifo\ndef f : Prop := True\n", None),
        ('def sep : String := r"\\" ++ "/-"\nnamespace Fifo\ndef f : Prop := True\n', None),
    ],
    ids=[
        "none",
        "namespace",
        "nested",
        "sections",
        "closed",
        "commented-out",
        "not-a-command",
        "part-closed",
        "quoted",
        "quoted-with-a-space",
        "closed-by-one-end",
        "unopened-end",
        "end-of-more-than-open",
        "comment-opener-in-a-string",
        "end-in-a-string",
        "closed-string",
        "escaped-quote",
        "two-commands-on-a-line",
        "name-on-the-next-line",
        "section-closed",
        "mutual-closed",
        "dotted-section-closed",
        "public-section-closed",
        "meta-section-closed",
        "quote-character",
        "namespace-mid-line",
        "end-mid-line",
        "raw-string",
    ],
)
def test_the_namespace_at_a_line_is_the_one_the_lines_above_it_leave_open(text: str, namespace: str | None):
    line = text.split("\n").index("def f : Prop := True") + 1

    assert statements.namespace_at(text, line) == namespace


@pytest.mark.parametrize(
    ("first", "name"),
    [(2, "fifo_order"), (4, "fifo_order"), (3, None), (5, None)],
    ids=["from-its-docstring", "from-its-declaration", "inside-its-docstring", "inside-its-body"],
)
def test_lines_declare_a_name_only_where_they_start_outside_a_comment(first: int, name: str | None):
    text = (
        "module\n/-- The queue keeps its order,\nfor each instance of the queue. -/\ndef fifo_order : Prop :=\n  True\n"
    )

    assert statements.declared_at(text, first, 5) == name


def test_a_statement_whose_files_the_run_published_changed_fails_whatever_it_registered():
    failure = statements.failure(_lean(), _registered(), PROPERTY, ["Spec/Property.lean", "Spec/Setup.lean"])

    assert failure == Failure(
        statements.NOT_THE_COMMITTED_STATEMENT,
        "The run changed Spec/Property.lean, Spec/Setup.lean, which its statement relies on, from the committed "
        "versions.",
    )


@pytest.mark.parametrize(
    ("importer", "path", "follows"),
    [
        ("Spec/Property.lean", "Spec/Setup.lean", True),
        ("Spec/Property.lean", "Spec/Deep/Helpers.lean", True),
        ("Spec/Property.lean", "AristotleHWOut/Public/fifo.lean", False),
        ("Spec/Property.lean", "AristotleHWLib/Public/Clocks.lean", False),
        ("Spec/Property.lean", "max_int/Public.lean", False),
        ("Spec/Property.lean", "Spec/Rust.lean", False),
        ("Spec/Property.lean", "Spec/Rust/Crate.lean", False),
        ("Property.lean", "Setup.lean", True),
        ("Property.lean", "Spec/Setup.lean", False),
        ("Property.lean", "VeriLeanOut.lean", False),
        ("Property.lean", "Mir.lean", False),
        ("AristotleHWOut/Spec.lean", "AristotleHWOut/Public/fifo.lean", False),
        ("C2Lean/Spec.lean", "C2Lean/C2lean/Public/Property.lean", False),
        ("Mir/Spec.lean", "Mir/Public.lean", False),
    ],
)
def test_a_statement_is_committed_with_the_files_of_its_own_folder_it_imports(importer: str, path: str, follows: bool):
    assert statements.follows(importer, path) is follows


def test_the_read_only_files_leave_out_libraries_and_generated_interfaces():
    upload = {"Spec/Setup.lean": "import AristotleHWOut.Public.Fifo\n", "AristotleHWOut/Public/Fifo.lean": ""}

    assert list(statements.with_imports({"Spec/Property.lean": PROPERTY}, upload.get)) == [
        "Spec/Property.lean",
        "Spec/Setup.lean",
    ]


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        (
            "Spec/Property.lean:2:49: unknown identifier 'count'\nAnd more errors in Spec/Property.lean.\n"
            "Spec/Setup.lean:3:4: unknown identifier 'full'",
            "Aristotle reports that the committed statement no longer builds against the code:\n"
            "Spec/Property.lean:2:49: unknown identifier 'count'\nAnd more errors in Spec/Property.lean.\n"
            "Spec/Setup.lean:3:4: unknown identifier 'full'",
        ),
        (
            "Spec/Property.lean:3:4: Lean rejects this line",
            "Aristotle reports that the committed statement no longer builds against the code:\n"
            "Spec/Property.lean:3:4: Lean rejects this line",
        ),
        (None, "Aristotle reports that the committed statement no longer builds against the code."),
    ],
    ids=["lean-errors", "rejected-line", "without-error"],
)
def test_a_statement_the_server_finds_does_not_build_fails_with_its_error(message: str | None, reason: str):
    registered = _registered(
        status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.STATEMENT_CHECK_FAILED
    ).model_copy(update={"failure_message": message})

    assert statements.failure(_lean(), registered, PROPERTY) == Failure(statements.STATEMENT_DOES_NOT_BUILD, reason)


def _check_failed(message: str | None = "Spec/Mine.lean:3:1: unknown identifier 'full'", **kwargs) -> object:
    return make_declaration(
        "Fifo.fifo_no_overflow",
        DeclarationStatus.FAILED,
        lean_code=STATEMENT,
        failure_reason=DeclarationFailureReason.STATEMENT_CHECK_FAILED,
        **kwargs,
    ).model_copy(update={"failure_message": message})


@pytest.mark.parametrize(
    ("registered", "changed", "reason"),
    [
        (
            _check_failed(filename="Spec/Mine.lean"),
            (),
            "Aristotle registered it in Spec/Mine.lean, not in Spec/Property.lean. Aristotle reports that the "
            "statement it registered doesn't build:\nSpec/Mine.lean:3:1: unknown identifier 'full'",
        ),
        (
            _check_failed(),
            ["Spec/Setup.lean"],
            "The run changed Spec/Setup.lean, which its statement relies on, from the committed version. Aristotle "
            "reports that the statement it registered doesn't build:\nSpec/Mine.lean:3:1: unknown identifier 'full'",
        ),
        (
            _check_failed(None).model_copy(update={"name": "Fifo.other"}),
            (),
            "Aristotle registered it as Fifo.other, not as Fifo.fifo_no_overflow.",
        ),
        (
            _check_failed().model_copy(update={"lean_code": "theorem fifo_no_overflow : Weaker := by\n  sorry"}),
            (),
            "The statement Aristotle registered for it isn't the one Spec/Property.lean holds. Aristotle reports that "
            "the statement it registered doesn't build:\nSpec/Mine.lean:3:1: unknown identifier 'full'",
        ),
    ],
    ids=["other-file", "changed-files", "renamed-without-error", "text-the-file-does-not-hold"],
)
def test_a_build_failure_of_another_statement_than_the_committed_one_says_so_first(
    registered, changed: list[str], reason: str
):
    assert statements.failure(_lean(), registered, PROPERTY, changed) == Failure(
        statements.NOT_THE_COMMITTED_STATEMENT, reason
    )


@pytest.mark.parametrize(
    ("registered", "reason"),
    [
        (
            make_declaration(
                "Fifo.fifo_no_overflow",
                DeclarationStatus.IN_PROGRESS,
                filename="",
                description="Doesn't build: unknown identifier 'count'",
            ),
            "Aristotle reports that the committed statement no longer builds against the code.",
        ),
        (
            _check_failed("Spec/Property.lean:3:4: unknown identifier 'count'", filename="").model_copy(
                update={"lean_code": None}
            ),
            "Aristotle reports that the committed statement no longer builds against the code:\n"
            "Spec/Property.lean:3:4: unknown identifier 'count'",
        ),
    ],
    ids=["description", "statement-check"],
)
def test_a_build_report_on_a_row_with_no_text_and_no_file_is_the_committed_statements(registered, reason: str):
    assert statements.failure(_lean(), registered, PROPERTY) == Failure(statements.STATEMENT_DOES_NOT_BUILD, reason)


def test_a_row_with_no_text_and_no_file_and_no_build_report_is_not_the_committed_statement():
    bare = make_declaration("Fifo.fifo_no_overflow", filename="")

    assert statements.failure(_lean(), bare, PROPERTY) == Failure(
        statements.NOT_THE_COMMITTED_STATEMENT, "Aristotle registered it with no file, not in Spec/Property.lean."
    )


def test_part_of_the_committed_declaration_with_a_build_report_is_the_committed_statement_that_does_not_build():
    part = _check_failed("Spec/Property.lean:3:4: unknown identifier 'NoOverflow'").model_copy(
        update={"lean_code": "@[expose] public def fifo_no_overflow : Prop :="}
    )

    assert statements.failure(_lean(), part, PROPERTY) == Failure(
        statements.STATEMENT_DOES_NOT_BUILD,
        "Aristotle reports that the committed statement no longer builds against the code:\nSpec/Property.lean:3:4: "
        "unknown identifier 'NoOverflow'",
    )


@pytest.mark.parametrize("filename", ["", "Spec/Property.lean"], ids=["no-file", "its-file"])
def test_a_counterexample_registered_without_the_statements_text_fails_the_property_as_refuted(filename: str):
    refuted = make_declaration(
        "Fifo.fifo_no_overflow",
        DeclarationStatus.REFUTED,
        filename=filename,
        evidence=DeclarationEvidence.COUNTEREXAMPLE,
    )

    assert statements.failure(_lean(), refuted, PROPERTY) is None


@pytest.mark.parametrize(
    ("filename", "expect_refuted", "reason"),
    [
        ("repro/overflow.c", False, "Aristotle registered it in repro/overflow.c, not in Spec/Property.lean."),
        ("", True, "Aristotle registered it with no file, not in Spec/Property.lean."),
        ("Spec/Property.lean", True, "Aristotle registered no Lean statement for it."),
    ],
    ids=["other-file", "expected-without-file", "expected-without-text"],
)
def test_a_counterexample_without_the_statements_text_elsewhere_or_expected_is_not_the_committed_statements(
    filename: str, expect_refuted: bool, reason: str
):
    refuted = make_declaration(
        "Fifo.fifo_no_overflow",
        DeclarationStatus.REFUTED,
        filename=filename,
        evidence=DeclarationEvidence.COUNTEREXAMPLE,
    )
    requested = dataclasses.replace(_lean(), expect_refuted=expect_refuted)

    assert statements.failure(requested, refuted, PROPERTY) == Failure(statements.NOT_THE_COMMITTED_STATEMENT, reason)


@pytest.mark.parametrize(
    ("description", "error"),
    [
        ("Doesn't build: unknown identifier 'full'", "unknown identifier 'full'"),
        ("**Doesn't build:** unknown field", "unknown field"),
        ("Doesn't build - unknown field", "unknown field"),
        ("Does not build.", ""),
        ("Doesn't build", ""),
        ("**Doesn't build**: unknown field", "unknown field"),
        ("Doesn't build \u2013 unknown field", "unknown field"),
        ("Doesn't build\nunknown identifier 'full'", "unknown identifier 'full'"),
        ("_Doesn't build_: unknown field", "unknown field"),
        ("Doesn't build against the code: unknown identifier 'count'", "unknown identifier 'count'"),
        ("Doesn't build anymore: unknown field", "unknown field"),
        ("Doesn't build with the current RTL: unknown field", "unknown field"),
        ("Doesn't build on this commit: unknown field", "unknown field"),
        ("Doesn't build now: unknown field", "unknown field"),
        ("Doesn't build; unknown field", "unknown field"),
        ("Doesn't build, as `count` was renamed.", "as `count` was renamed."),
        ("Doesn't build (unknown identifier)", "(unknown identifier)"),
        ("Doesn't build: `Fifo.count` is no longer defined.", "`Fifo.count` is no longer defined."),
        ("Doesn't build: _root_.Fifo.count is unknown", "_root_.Fifo.count is unknown"),
        ("It doesn't build up state.", None),
        ("Doesn't build up state while reset is held.", None),
        ("Does not build up a backlog: the queue never holds more than 8 entries.", None),
    ],
)
def test_the_build_error_is_what_a_description_gives_after_saying_the_statement_does_not_build(
    description: str, error: str | None
):
    assert statements.build_error(description) == error


@pytest.mark.parametrize(
    "description",
    ["It doesn't build up state.", "Builds, but doesn't build twice.", "Doesn't build a new entry when full."],
)
def test_a_description_that_only_mentions_building_is_no_report_that_the_statement_does_not_build(description: str):
    assert (
        statements.failure(
            _lean(), _registered(status=DeclarationStatus.IN_PROGRESS, description=description), PROPERTY
        )
        is None
    )


def test_the_missing_imports_are_those_of_the_statements_folder_the_files_dont_hold():
    texts = {"Spec/Property.lean": PROPERTY, "Spec/Other.lean": "import Spec.Gone\nimport Mathlib\n"}

    assert statements.missing_imports(texts) == ["Spec/Gone.lean", "Spec/Setup.lean"]


ROOTED_STATEMENT = "module\n\npublic import Nibble.Operations\n\ndef nibble_below_16 : Prop := True\n"
"""A statement in Spec/Nibble/Statements.lean of a layout whose Lean sources are rooted at Spec/."""


@pytest.mark.parametrize(
    ("importer", "path", "rooted"),
    [
        ("Spec/Nibble/Statements.lean", "Nibble/Operations.lean", "Spec/Nibble/Operations.lean"),
        ("Spec/Clamp.lean", "clamp/Public.lean", "Spec/clamp/Public.lean"),
        ("Spec/Property.lean", "Defs/Basic.lean", "Spec/Defs/Basic.lean"),
        ("Spec/Property.lean", "Mathlib/Tactic.lean", None),
        ("Spec/Property.lean", "Mathlib.lean", None),
        ("Spec/Property.lean", "Std.lean", None),
        ("Spec/Nibble.lean", "Aeneas.lean", None),
        ("Spec/Cli/Statements/Parse.lean", "Cli/Operations.lean", "Spec/Cli/Operations.lean"),
        ("Spec/Stmt.lean", "Cli/Operations.lean", None),
        ("Spec/Foo/Basic.lean", "Foo/Basic.lean", None),
        ("Spec/Std/Lemmas.lean", "Std.lean", None),
        ("Spec/Clamp.lean", "SepLogic/Tactics.lean", None),
        ("Spec/Clamp.lean", "C2lean.lean", None),
        ("Spec/Property.lean", "AristotleHWLib/Clocks.lean", None),
        ("Spec/Property.lean", "Spec/Setup.lean", None),
        ("Spec/Property.lean", "Spec/Rust.lean", None),
        ("Spec/Property.lean", "SepLogic/Public.lean", None),
        ("Spec/Property.lean", "C2lean/Public.lean", None),
        ("Property.lean", "Helpers.lean", None),
        ("Property.lean", "Spec/Setup.lean", None),
    ],
)
def test_an_import_is_placed_under_the_importers_folder_as_the_root_of_the_lean_sources(
    importer: str, path: str, rooted: str | None
):
    assert statements.rooted_in_folder(importer, path) == rooted


@pytest.mark.parametrize(
    ("held", "rooted"),
    [
        (["Spec/Nibble/Operations.lean"], [("Nibble.Operations", "Spec/Nibble/Operations.lean")]),
        # Lean finds the module at its path from the top first.
        (["Spec/Nibble/Operations.lean", "Nibble/Operations.lean"], []),
        ([], []),
    ],
    ids=["rooted", "also-at-the-top", "nowhere"],
)
def test_a_module_only_a_file_under_the_statements_folder_holds_is_rooted_there(
    held: list[str], rooted: list[tuple[str, str]]
):
    texts = {"Spec/Nibble/Statements.lean": ROOTED_STATEMENT}

    assert statements.rooted_imports(texts, ["Spec/Nibble/Statements.lean", *held]) == rooted


def test_the_rooted_imports_are_named_once_in_the_order_they_are_imported():
    texts = {
        "Spec/Nibble/Statements.lean": "import Nibble.Rust\nimport Nibble.Operations\nimport Mathlib\n",
        "Spec/Nibble/Other.lean": "import Nibble.Operations\n",
    }
    held = [*texts, "Spec/Nibble/Operations.lean", "Spec/Nibble/Rust.lean"]

    assert statements.rooted_imports(texts, held) == [
        ("Nibble.Rust", "Spec/Nibble/Rust.lean"),
        ("Nibble.Operations", "Spec/Nibble/Operations.lean"),
    ]


def test_a_statements_imports_that_the_upload_does_not_hold_are_named_once_in_order():
    texts = {
        "Spec/Clamp.lean": "module\n\npublic import clamp.Public\npublic import Spec.Setup\n",
        "Spec/Setup.lean": "import Defs.Basic\nimport clamp.Public\nimport max3.Public\n",
    }

    assert statements.unheld_imports(texts, ["clamp.c", "max3.c", "max3/Public.lean"]) == [
        "clamp.Public",
        "Defs.Basic",
    ]


def test_a_librarys_module_is_named_only_where_aristotle_generates_its_file():
    texts = {
        "Spec/Nibble.lean": "import Mathlib\nimport Mathlib.Tactic\nimport Std.Data.HashMap\nimport Lean.Elab\n"
        "import Batteries\nimport Init.Data.List\nimport SepLogic.Tactics\nimport SepLogic.Public\nimport Spec.Rust\n",
    }

    assert statements.unheld_imports(texts, ["src/lib.rs"]) == ["SepLogic.Public", "Spec.Rust"]


def test_a_module_held_under_another_folder_than_the_statements_is_not_named_but_one_under_theirs_is():
    texts = {"Spec/Props.lean": "import Foo.Basic\nimport Nibble.Operations\nimport Foo.Basic\n"}
    held = ["src/Foo/Basic.lean", "Spec/Nibble/Operations.lean"]

    assert statements.unheld_imports(texts, held) == ["Nibble.Operations"]


def test_every_folder_counts_as_another_for_a_statement_at_the_top():
    texts = {"Property.lean": "import Foo.Basic\nimport clamp.Public\n"}

    assert statements.unheld_imports(texts, ["src/Foo/Basic.lean", "Property.lean"]) == ["clamp.Public"]


@pytest.mark.parametrize(
    "path",
    [
        "AristotleHWLib/Public/Clocks.lean",
        "AristotleHWLib.lean",
        "AristotleHWOut/Public/fifo.lean",
        "AristotleHWOut.lean",
        "VeriLean/Public/Clocks.lean",
        "VeriLean.lean",
        "VeriLeanOut/Public/fifo.lean",
        "VeriLeanOut.lean",
        "C2Lean/C2lean/Public/Vocab.lean",
        "C2lean/IList.lean",
        "C2lean/Public/Array.lean",
        "Mir/Public.lean",
        "Mir.lean",
        "Mir2Lean/Public.lean",
        "Aeneas/Primitives.lean",
        "SepLogic/Public.lean",
        "SepLogic/Pure.lean",
        "SepLogic/PublicGeneric.lean",
        "Spec/Rust.lean",
        "Spec/Rust/Crate.lean",
    ],
)
def test_the_interfaces_aristotle_generates_from_the_code_are_known_by_their_folders(path: str):
    assert statements.generated(path)


@pytest.mark.parametrize(
    "path",
    [
        "Spec/Property.lean",
        "Spec/Setup.lean",
        "Spec/RustHelpers.lean",
        "Utils/Fifo.lean",
        "IR/Fifo.lean",
        "SepLogic/Mine.lean",
    ],
)
def test_a_spec_file_or_a_folder_a_user_may_own_is_not_a_generated_interface(path: str):
    assert not statements.generated(path)


def test_a_spec_file_the_statement_imports_that_git_does_not_track_stops_the_step(checkout: Path):
    message = _problem(checkout, _lean(), upload=["Spec/Property.lean"], tracked=["Spec/Property.lean"])

    assert message.endswith(
        "  Spec/Setup.lean, which Spec/Property.lean imports, isn't tracked by git, so it doesn't go up. Add it with "
        "`git add`, and if an ignore rule matches it, let it through the rule first."
    )


def test_a_spec_file_the_statement_imports_that_an_ignore_rule_holds_back_names_the_rule(checkout: Path):
    message = _problem(
        checkout,
        _lean(),
        upload=["Spec/Property.lean"],
        tracked=BOTH,
        rules={Path("Spec/Setup.lean"): ".gitignore:1: Setup.lean"},
    )

    assert (
        "Spec/Setup.lean, which Spec/Property.lean imports, is tracked, but an ignore rule (.gitignore:1: " in message
    )


def test_a_spec_file_the_statement_imports_that_is_gone_stops_the_step(checkout: Path):
    (checkout / "Spec" / "Setup.lean").unlink()

    message = _problem(checkout, _lean(), upload=["Spec/Property.lean"], tracked=["Spec/Property.lean"])

    assert message.endswith(
        "  Spec/Setup.lean, which Spec/Property.lean imports, isn't in the checkout. Commit the file "
        "`aristotle ci setup` saved there."
    )


def test_a_file_two_statement_files_import_that_cannot_go_up_is_named_once(checkout: Path):
    property_file = PROPERTY.replace("public import Spec.Setup\n", "public import Spec.Setup\npublic import Spec.Cyc\n")
    setup = SETUP.replace(
        "public import AristotleHWOut.Public.Fifo\n",
        "public import AristotleHWOut.Public.Fifo\npublic import Spec.Cyc\n",
    )
    (checkout / "Spec" / "Property.lean").write_text(property_file, encoding="utf-8")
    (checkout / "Spec" / "Setup.lean").write_text(setup, encoding="utf-8")
    tracked = ["Spec/Property.lean", "Spec/Setup.lean", "Spec/Cyc.lean"]

    message = _problem(checkout, _lean(), upload=tracked, tracked=tracked)

    assert message == (
        "Each lean property's file, and the files of its folder it imports, must go up as committed, and this one "
        "can't:\n  Spec/Cyc.lean, which Spec/Property.lean imports, is tracked, but the checkout has no file there."
    )


def test_a_statement_file_another_one_imports_that_cannot_go_up_is_named_once_by_its_property(checkout: Path):
    (checkout / "Spec" / "Setup.lean").unlink()
    helper = RequestedProperty("no_overflow_def", Kind.LEAN, "Fifo.NoOverflow", file="Spec/Setup.lean")

    message = _problem(checkout, _lean(), helper, upload=["Spec/Property.lean"], tracked=["Spec/Property.lean"])

    assert message.count("Spec/Setup.lean, which") == 1
    assert "  Spec/Setup.lean, which requested_properties.no_overflow_def names, " in message


@pytest.mark.parametrize(
    ("tracked", "rule", "reason"),
    [
        (
            BOTH,
            ".gitignore:1: Spec/",
            "is tracked, but an ignore rule (.gitignore:1: Spec/) holds it back from the upload.",
        ),
        ((), None, "isn't tracked by git, so it doesn't go up."),
    ],
    ids=["folder-rule", "untracked"],
)
def test_every_file_of_the_folder_that_cannot_go_up_is_named_at_once(
    checkout: Path, tracked: tuple[str, ...], rule: str | None, reason: str
):
    rules = {Path(path): rule for path in BOTH} if rule else {}

    message = _problem(checkout, _lean(), tracked=tracked, rules=rules)

    assert f"  Spec/Property.lean, which requested_properties.fifo_no_overflow names, {reason}" in message
    assert f"  Spec/Setup.lean, which Spec/Property.lean imports, {reason}" in message


def test_a_c_modules_interface_a_statement_imports_is_neither_required_nor_read_only(checkout: Path):
    property_file = PROPERTY.replace("Spec.Setup", "max_int.Public")
    (checkout / "Spec" / "Property.lean").write_text(property_file, encoding="utf-8")
    (checkout / "max_int").mkdir()
    (checkout / "max_int" / "Public.lean").write_text("-- Generated from max_int.c.\n", encoding="utf-8")
    upload = ["Spec/Property.lean", "max_int/Public.lean"]

    texts = statements.committed(checkout, _manifest(_lean()), [Path(p) for p in upload], set(upload), {})

    assert list(texts) == ["Spec/Property.lean"]


def test_a_statement_at_the_top_follows_its_imports_only_to_files_the_upload_holds(checkout: Path):
    (checkout / "Property.lean").write_text(
        "import Mathlib\nimport Helpers\n\ndef p : Prop := True\n", encoding="utf-8"
    )
    (checkout / "Helpers.lean").write_text("def h := 1\n", encoding="utf-8")
    upload = ["Property.lean", "Helpers.lean"]

    texts = statements.committed(
        checkout, _manifest(_lean(file="Property.lean")), [Path(p) for p in upload], set(upload), {}
    )

    assert list(texts) == ["Helpers.lean", "Property.lean"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
def test_a_statement_file_that_cannot_be_read_says_why(checkout: Path):
    (checkout / "Spec" / "Property.lean").chmod(0o200)
    try:
        message = _problem(checkout, _lean(), upload=BOTH, tracked=BOTH)
    finally:
        (checkout / "Spec" / "Property.lean").chmod(0o644)

    assert message.endswith(
        "Spec/Property.lean, which requested_properties.fifo_no_overflow names, can't be read: Permission denied."
    )


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
def test_a_statement_file_in_a_folder_that_cannot_be_entered_says_why(checkout: Path):
    (checkout / "Spec").chmod(0o600)
    try:
        message = _problem(checkout, _lean(), upload=BOTH, tracked=BOTH)
    finally:
        (checkout / "Spec").chmod(0o755)

    assert message.endswith(
        "Spec/Property.lean, which requested_properties.fifo_no_overflow names, can't be read: Permission denied."
    )


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX permission bits, which root bypasses")
def test_a_statement_file_two_folders_into_one_that_cannot_be_entered_says_why(checkout: Path):
    """As one folder in: the folder below the locked one can't be looked at, which is no link."""
    (checkout / "Spec" / "Sub").mkdir()
    (checkout / "Spec" / "Sub" / "Property.lean").write_text(PROPERTY, encoding="utf-8")
    files = ["Spec/Sub/Property.lean"]
    (checkout / "Spec").chmod(0o600)
    try:
        message = _problem(checkout, _lean(file="Spec/Sub/Property.lean"), upload=files, tracked=files)
    finally:
        (checkout / "Spec").chmod(0o755)

    assert message.endswith(
        "Spec/Sub/Property.lean, which requested_properties.fifo_no_overflow names, can't be read: Permission denied."
    )


def test_a_statement_file_another_program_holds_open_on_windows_raises_the_read_error_naming_it(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
):
    """Not the checkout's permissions, so the caller says it as the upload's archive would, with a retry."""
    # As Windows raises it from a read of a locked file: the C library's EACCES, with no Windows error and no file.
    held = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
    held.winerror = None
    monkeypatch.setattr(Path, "read_bytes", Mock(side_effect=held))

    with pytest.raises(PermissionError) as e:
        statements.committed(checkout, _manifest(_lean()), [Path(p) for p in BOTH], set(BOTH), {})

    assert e.value is held
    assert e.value.filename == os.fspath(checkout / "Spec" / "Property.lean")
