"""Tests for aristotlelib.cli.command.properties."""

import argparse
import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from aristotlelib.api_request import AristotleAPIError
from aristotlelib.cli.command.properties import (
    PropertiesAction,
    name_text,
    shared_namespaces,
    shorten_name,
    shown_location,
    shown_names,
    truncate_middle,
)
from aristotlelib.cli.controller import main
from aristotlelib.cli.table import display_width
from aristotlelib.declaration import (
    Declaration,
    DeclarationCoverage,
    DeclarationEvidence,
    DeclarationFailureReason,
    DeclarationSource,
    DeclarationStatus,
    DeclarationType,
)
from aristotlelib.results import DeclarationPage, DeclarationRecord
from tests.cli.conftest import UNKNOWN_EVIDENCE_NAME, mockable_project, unknown_evidence_page

LIST_ALL = "aristotlelib.cli.command.properties.Declaration.list_all_for_project"
TERMINAL_WIDTH = "aristotlelib.cli.command.properties.terminal_width"
SHORTENED = "Some names are shortened to fit the terminal"
NOW = datetime.now(timezone.utc)
"""One clock reading for every declaration, so those a test leaves at the default times keep their order."""


@pytest.fixture(autouse=True)
def project():
    """Patch the read of the project to one under the id it is asked for by."""
    with patch("aristotlelib.cli.command.properties.project_from_reference", AsyncMock(side_effect=mockable_project)):
        yield


def _action() -> PropertiesAction:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers()
    action = PropertiesAction(subparsers)
    action.add_action_arguments()
    return action


def _declaration(name: str = "Spec.Foo", **overrides) -> Declaration:
    fields = dict(
        project_id="project-123",
        declaration_id=name.lower(),
        declaration_type=DeclarationType.PROPERTY,
        source=DeclarationSource.AGENT,
        name=name,
        status=DeclarationStatus.PROVED,
        filename="Spec/Property.lean",
        created_at=NOW - timedelta(days=2),
        last_updated=NOW - timedelta(hours=1),
    )
    fields.update(overrides)
    if fields["status"] == DeclarationStatus.REFUTED:
        fields.setdefault("evidence", DeclarationEvidence.NEGATION_PROVED)
    return Declaration(**fields)


async def _run(argv: list[str], everything=()):
    """Run the command with the read of every page patched to return ``everything``."""
    action = _action()
    args = action.parser.parse_args(argv)
    with patch(LIST_ALL, return_value=list(everything)) as mock_all:
        # Preflight, then the action, as run() does.
        assert action.preflight(args) is None
        await action.run_action(args)
    return mock_all


def _rows(out: str) -> list[str]:
    """The table body: everything after the header and the rule."""
    lines = out.splitlines()
    return lines[2:] if len(lines) > 2 else []


# --- every page is read, then filtered, sorted and cut to --limit here ---


async def test_the_default_reads_every_page_and_shows_the_30_most_recently_updated(capsys, caplog):
    caplog.set_level(logging.INFO)
    # Oldest first, so only the sort here puts the newest at the top.
    everything = [_declaration(f"Spec.P{i:02}", last_updated=NOW - timedelta(minutes=i)) for i in reversed(range(45))]

    mock_all = await _run(["project-123"], everything=everything)

    mock_all.assert_called_once_with("project-123", declaration_type=DeclarationType.PROPERTY)
    out = capsys.readouterr().out
    assert out.startswith("NAME")
    assert "STATUS" in out and "EVIDENCE" in out and "CREATED BY" in out and "UPDATED" in out and "LOCATION" in out
    assert [row.split()[0] for row in _rows(out)] == [f"Spec.P{i:02}" for i in range(30)]
    assert "15 more not shown. Raise --limit to see more." in caplog.text
    assert "Pagination key" not in caplog.text


@pytest.mark.parametrize("flags", [[], ["--status", "PROVED"]], ids=["unfiltered", "filtered"])
async def test_limit_takes_any_number_since_the_rows_are_picked_here(flags, capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(f"Spec.P{i}") for i in range(150)]

    await _run(["project-123", *flags, "--limit", "5"], everything=everything)
    assert len(_rows(capsys.readouterr().out)) == 5
    assert "145 more not shown. Raise --limit to see more." in caplog.text
    caplog.clear()

    # 100 is the server's page size, not a ceiling.
    await _run(["project-123", *flags, "--limit", "150"], everything=everything)
    assert len(_rows(capsys.readouterr().out)) == 150
    assert "not shown" not in caplog.text


async def test_kind_definition_is_a_server_side_filter(caplog):
    caplog.set_level(logging.INFO)

    mock_all = await _run(["project-123", "--kind", "definition"])

    mock_all.assert_called_once_with("project-123", declaration_type=DeclarationType.DEFINITION)
    assert "No definitions found." in caplog.text


async def test_empty_table_says_so_and_prints_nothing(capsys, caplog):
    caplog.set_level(logging.INFO)

    await _run(["project-123"])

    assert capsys.readouterr().out == ""
    assert "No properties found." in caplog.text


# --- filters and sorts ---


async def test_refuted_filter_drains_every_page_and_keeps_all_evidence(capsys):
    everything = [
        _declaration("Spec.Proved", status=DeclarationStatus.PROVED),
        _declaration("Spec.Refuted", status=DeclarationStatus.REFUTED),
        _declaration("Spec.Cex", status=DeclarationStatus.REFUTED, evidence=DeclarationEvidence.COUNTEREXAMPLE),
        _declaration("Spec.Both", status=DeclarationStatus.REFUTED, evidence=DeclarationEvidence.BOTH),
        _declaration("Spec.Open", status=DeclarationStatus.IN_PROGRESS),
    ]

    mock_all = await _run(["project-123", "--status", "REFUTED"], everything=everything)

    mock_all.assert_called_once_with("project-123", declaration_type=DeclarationType.PROPERTY)
    assert {row.split()[0] for row in _rows(capsys.readouterr().out)} == {"Spec.Refuted", "Spec.Cex", "Spec.Both"}


@pytest.mark.parametrize("status", ["PROVED", "REFUTED", "IN_PROGRESS", "FAILED"])
async def test_each_status_filter_keeps_only_that_status(status: str, capsys):
    everything = [_declaration(f"Spec.{s.name}", status=s) for s in DeclarationStatus if s != DeclarationStatus.UNKNOWN]

    await _run(["project-123", "--status", status], everything=everything)

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == [f"Spec.{DeclarationStatus[status].name}"]


@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["table", "--json"])
async def test_status_repeated_keeps_properties_with_any_of_them(json_flag, capsys):
    everything = [_declaration(f"Spec.{s.name}", status=s) for s in DeclarationStatus if s != DeclarationStatus.UNKNOWN]

    await _run(
        ["project-123", "--status", "REFUTED", "--status", "PROVED", "--sort", "name", *json_flag],
        everything=everything,
    )

    out = capsys.readouterr().out
    names = (
        [d["name"] for d in json.loads(out)["declarations"]] if json_flag else [row.split()[0] for row in _rows(out)]
    )
    assert names == ["Spec.PROVED", "Spec.REFUTED"]


async def test_refutation_rows_show_evidence_separately_without_printing_the_message(capsys):
    message = "Refuted by a counterexample. See the VCD trace in Artifacts."
    declarations = [
        _declaration(f"Spec.{name}", status=DeclarationStatus.REFUTED, evidence=evidence, evidence_message=message)
        for name, evidence in [
            ("Cex", DeclarationEvidence.COUNTEREXAMPLE),
            ("Formal", DeclarationEvidence.NEGATION_PROVED),
            ("Both", DeclarationEvidence.BOTH),
        ]
    ]
    declarations.append(_declaration("Spec.Proved", evidence=DeclarationEvidence.COUNTEREXAMPLE))

    await _run(["project-123"], everything=declarations)

    out = capsys.readouterr().out
    assert message not in out
    header = out.splitlines()[0]
    labels = [row[header.index("STATUS") : header.index("EVIDENCE")].strip() for row in _rows(out)]
    assert labels == ["REFUTED", "REFUTED", "REFUTED", "PROVED"]
    evidence = [row[header.index("EVIDENCE") : header.index("CREATED BY")].strip() for row in _rows(out)]
    assert evidence == ["COUNTEREXAMPLE", "NEGATION_PROVED", "BOTH", "-"]


EXACT = DeclarationCoverage(percentage=100, possibly_lower=False)
UPPER = DeclarationCoverage(percentage=85.4, possibly_lower=True, uncovered="The `rd_ptr` wrap in fifo.v.")
LEFT_OUT = "The terminal is too narrow for the COVERAGE column"


async def test_a_coverage_column_beside_the_status_shows_each_figure_and_a_dash_without_one(capsys):
    everything = [
        _declaration("Spec.Exact", coverage=EXACT),
        _declaration("Spec.Upper", coverage=UPPER),
        _declaration("Spec.Zero", coverage=DeclarationCoverage(percentage=0, possibly_lower=False)),
        _declaration("Spec.Unmeasured"),
        _declaration("Spec.Refuted", status=DeclarationStatus.REFUTED),
    ]

    with patch(TERMINAL_WIDTH, return_value=None):
        await _run(["project-123", "--sort", "name"], everything=everything)

    out = capsys.readouterr().out
    header = out.splitlines()[0]
    assert header.split() == ["NAME", "STATUS", "COVERAGE", "EVIDENCE", "CREATED", "BY", "UPDATED", "LOCATION"]
    figures = {row.split()[0]: row[header.index("COVERAGE") : header.index("EVIDENCE")].strip() for row in _rows(out)}
    assert figures == {
        "Spec.Exact": "100%",
        "Spec.Refuted": "-",
        "Spec.Unmeasured": "-",
        "Spec.Upper": "at most 85.4%",
        # A measured 0% is a figure, unlike no figure at all.
        "Spec.Zero": "0%",
    }
    # The description of what isn't covered is for `aristotle property`.
    assert "rd_ptr" not in out


@pytest.mark.parametrize("argv", [[], ["--status", "REFUTED"]], ids=["none measured", "the measured one filtered out"])
async def test_the_table_has_no_coverage_column_when_no_listed_property_has_a_figure(argv, capsys):
    everything = [_declaration("Spec.Refuted", status=DeclarationStatus.REFUTED), _declaration("Spec.Unmeasured")]
    if argv:
        everything.append(_declaration("Spec.Exact", coverage=EXACT))

    await _run(["project-123", *argv], everything=everything)

    out = capsys.readouterr().out
    assert out.splitlines()[0].split()[:3] == ["NAME", "STATUS", "EVIDENCE"]
    assert "COVERAGE" not in out and "%" not in out


LONG_NAME = "Spec.Arbiter.Fairness." + "VeryLongIdentifier" * 3
ROUND_ROBIN = {"source_file": "rtl/arbiter/fairness/round_robin_arbiter.sv", "source_line": 117}
FIFO = {"source_file": "rtl/fifo/async_fifo_controller.sv", "source_line": 100}
FIFO_NAMES = ["FifoSpec.never_overflows_when_full", "FifoSpec.read_pointer_is_gray_coded"]


@pytest.mark.parametrize(("columns", "shown"), [(130, True), (116, False)], ids=["room for it", "no room for it"])
async def test_the_coverage_column_takes_only_room_the_names_and_locations_dont_need(columns, shown, capsys, caplog):
    caplog.set_level(logging.INFO)
    measured = [_declaration(name, coverage=EXACT, **FIFO) for name in FIFO_NAMES]
    unmeasured = [_declaration(name, **FIFO) for name in FIFO_NAMES]

    with patch(TERMINAL_WIDTH, return_value=columns):
        await _run(["project-123", "--sort", "name"], everything=unmeasured)
        without = capsys.readouterr().out
        await _run(["project-123", "--sort", "name"], everything=measured)
    out = capsys.readouterr().out

    # Each name and location shows whole, as without the column.
    assert [row.split()[0] for row in _rows(out)] == [row.split()[0] for row in _rows(without)] == FIFO_NAMES
    assert all(row.endswith(" rtl/fifo/async_fifo_controller.sv:100") for row in _rows(out))
    assert max(map(len, out.splitlines())) < columns
    if shown:
        assert "COVERAGE" in out and LEFT_OUT not in caplog.text
    else:
        assert out == without and LEFT_OUT in caplog.text
    assert "Some names are shortened" not in caplog.text


async def test_a_name_that_shows_whole_without_the_coverage_column_isnt_cut_to_make_room_for_it(capsys, caplog):
    caplog.set_level(logging.INFO)
    names = ["Spec.Arbiter.Fairness.EveryRequesterIsEventuallyGrantedTheBus", "Spec.Holds"]
    everything = [_declaration(name, coverage=EXACT, source_file="c.v", source_line=5) for name in names]

    with patch(TERMINAL_WIDTH, return_value=110):
        await _run(
            ["project-123", "--sort", "name"], everything=[d.model_copy(update={"coverage": None}) for d in everything]
        )
        without = capsys.readouterr().out
        await _run(["project-123", "--sort", "name"], everything=everything)
    out = capsys.readouterr().out

    # The locations read alike with the column or without it, and only cutting the long name would make room for it.
    assert out == without and [row.split()[0] for row in _rows(out)] == names
    assert LEFT_OUT in caplog.text


async def test_a_table_that_fits_only_by_cutting_names_leaves_the_coverage_column_out_rather_than_cut_more(
    capsys, caplog
):
    caplog.set_level(logging.INFO)
    everything = [_declaration(LONG_NAME, coverage=UPPER, **ROUND_ROBIN), _declaration("Spec.Holds", **ROUND_ROBIN)]

    with patch(TERMINAL_WIDTH, return_value=100):
        await _run(["project-123"], everything=[d.model_copy(update={"coverage": None}) for d in everything])
        without = capsys.readouterr().out
        await _run(["project-123"], everything=everything)
    out = capsys.readouterr().out

    assert out == without and "%" not in out
    assert _rows(out)[0].split()[0].startswith("...Arbiter.")
    assert LEFT_OUT in caplog.text


async def test_a_terminal_too_narrow_for_the_coverage_column_leaves_it_out_rather_than_wrap_and_says_so(capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(LONG_NAME, coverage=EXACT, **ROUND_ROBIN), _declaration("Spec.Holds", **ROUND_ROBIN)]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=everything)
    out = capsys.readouterr().out

    # The table without the column, which fits.
    assert max(map(len, out.splitlines())) == 79
    assert out.splitlines()[0].split()[:3] == ["NAME", "STATUS", "EVIDENCE"] and "%" not in out
    assert (
        "\nThe terminal is too narrow for the COVERAGE column. A wider one shows it, as do `aristotle property`, "
        in caplog.text
    )


async def test_names_that_show_whole_either_way_still_lose_the_coverage_column_where_it_would_wrap_the_rows(
    capsys, caplog
):
    caplog.set_level(logging.INFO)
    counter = {"source_file": "rtl/counter.sv"}
    refuted = {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.COUNTEREXAMPLE}
    everything = [
        _declaration("Spec.Saturates", coverage=EXACT, **counter),
        _declaration("Spec.ResetClears", coverage=UPPER, **counter),
        _declaration("Spec.HoldsWhenIdle", **counter),
        _declaration("Spec.WrapsToZero", **refuted, **counter),
    ]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[d.model_copy(update={"coverage": None}) for d in everything])
        without = capsys.readouterr().out
        await _run(["project-123"], everything=everything)
    out = capsys.readouterr().out

    assert out == without and max(map(len, out.splitlines())) < 80
    assert LEFT_OUT in caplog.text


async def test_rows_that_fit_without_the_coverage_column_keep_fitting_beside_a_row_that_wraps_either_way(
    capsys, caplog
):
    caplog.set_level(logging.INFO)
    cancelled = {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.CANCELED}
    everything = [
        _declaration("Spec.A", coverage=UPPER, source_file="rtl/a.sv", source_line=3),
        _declaration("Spec.B", **cancelled, source_file="rtl/some/deeply/nested/module_file.sv", source_line=120),
        _declaration("Spec.C", source_file="rtl/a.sv", source_line=9),
    ]

    with patch(TERMINAL_WIDTH, return_value=76):
        await _run(
            ["project-123", "--sort", "name"], everything=[d.model_copy(update={"coverage": None}) for d in everything]
        )
        without = capsys.readouterr().out
        await _run(["project-123", "--sort", "name"], everything=everything)
    out = capsys.readouterr().out

    # Spec.B's row wraps either way; Spec.A's and Spec.C's fit, and keep fitting.
    assert out == without
    assert [len(row) < 76 for row in _rows(out)] == [True, False, True]
    assert LEFT_OUT in caplog.text


@pytest.mark.parametrize(
    ("name", "columns", "shown"),
    [
        ("Spec.证明证明证明", 77, True),
        ("Spec.证明证明证明", 76, False),
        ("Spec.\u302e\u302e\u302e", 71, True),
        ("Spec.\u302e\u302e\u302e", 68, False),
    ],
    ids=[
        "wide, room for it",
        "wide, a row as wide as the terminal",
        "spacing marks, room for it",
        "spacing marks, no room",
    ],
)
async def test_characters_count_as_the_terminal_columns_they_take(name, columns, shown, capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(name, coverage=EXACT, source_file="rtl/a.sv", source_line=12)]

    with patch(TERMINAL_WIDTH, return_value=columns):
        await _run(["project-123"], everything=[d.model_copy(update={"coverage": None}) for d in everything])
        without = capsys.readouterr().out
        await _run(["project-123"], everything=everything)
    out = capsys.readouterr().out

    # Each wide character, the spacing marks too, takes two columns; counted in characters, the column would seem to fit.
    assert max(map(display_width, out.splitlines())) < columns
    if shown:
        assert "COVERAGE" in out and LEFT_OUT not in caplog.text
    else:
        assert out == without and LEFT_OUT in caplog.text


async def test_a_table_too_wide_for_the_terminal_anyway_leaves_the_coverage_column_out_too(capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(LONG_NAME, coverage=EXACT, **ROUND_ROBIN)]

    with patch(TERMINAL_WIDTH, return_value=40):
        await _run(["project-123"], everything=[d.model_copy(update={"coverage": None}) for d in everything])
        without = capsys.readouterr().out
        await _run(["project-123"], everything=everything)
    out = capsys.readouterr().out

    assert out == without and "%" not in out
    assert _rows(out)[0].split()[0] == "Spec.Arbiter....LongIdentifier"
    assert LEFT_OUT in caplog.text


@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["table", "--json"])
def test_an_evidence_kind_this_version_does_not_know_reads_as_unknown(json_flag, api_server, capsys, caplog):
    project_id = "5f2b8c1e-3d4a-4b6c-8e9f-0a1b2c3d4e5f"
    api_server(unknown_evidence_page(project_id))

    with patch("sys.argv", ["aristotle", "properties", project_id, *json_flag]):
        assert main() == 0

    out, err = capsys.readouterr()
    assert "Traceback" not in err
    if json_flag:
        [record] = json.loads(out)["declarations"]
        assert (record["name"], record["status_name"], record["evidence"]) == (UNKNOWN_EVIDENCE_NAME, "REFUTED", 0)
        assert DeclarationPage.model_validate_json(out).declarations[0].evidence is DeclarationEvidence.UNKNOWN
    else:
        header, _, row = out.splitlines()
        assert row[header.index("STATUS") : header.index("CREATED BY")].split() == ["REFUTED", "UNKNOWN"]
    assert caplog.messages == ["Unknown DeclarationEvidence value '4'; treating as UNKNOWN"]


def test_status_before_the_project_id_still_parses():
    args = _action().parser.parse_args(["--status", "REFUTED", "project-123"])

    assert (args.project_id, args.status) == ("project-123", ["REFUTED"])


@pytest.mark.parametrize(
    "argv", [["--status", "ALL", "--status", "REFUTED"], ["--status", "PROVED", "--status", "ALL"]]
)
async def test_status_all_with_another_status_is_refused(argv, capsys):
    action = _action()
    args = action.parser.parse_args(["project-123", *argv])

    with patch(LIST_ALL) as mock_all:
        with pytest.raises(SystemExit) as exit_info:
            action.preflight(args)

    assert exit_info.value.code == 2
    assert "--status ALL can't be combined with another status." in capsys.readouterr().err
    mock_all.assert_not_called()


@pytest.mark.parametrize("who,expected", [("you", "Spec.Mine"), ("aristotle", "Spec.Theirs")])
async def test_created_by_filters_on_source(who: str, expected: str, capsys):
    everything = [
        _declaration("Spec.Mine", source=DeclarationSource.USER),
        _declaration("Spec.Theirs", source=DeclarationSource.AGENT),
    ]

    mock_all = await _run(["project-123", "--created-by", who], everything=everything)

    mock_all.assert_called_once()
    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == [expected]


async def test_sort_by_name_is_alphabetical_and_ignores_case(capsys):
    everything = [_declaration("Spec.beta"), _declaration("Spec.Gamma"), _declaration("Spec.alpha")]

    await _run(["project-123", "--sort", "name"], everything=everything)

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == ["Spec.alpha", "Spec.beta", "Spec.Gamma"]


async def test_sort_by_created_is_newest_first(capsys):
    now = datetime.now(timezone.utc)
    # last_updated order is the reverse of created_at order.
    everything = [
        _declaration("Spec.Oldest", created_at=now - timedelta(days=3), last_updated=now - timedelta(hours=1)),
        _declaration("Spec.Middle", created_at=now - timedelta(days=2), last_updated=now - timedelta(hours=2)),
        _declaration("Spec.Newest", created_at=now - timedelta(days=1), last_updated=now - timedelta(hours=3)),
    ]

    await _run(["project-123", "--sort", "created"], everything=everything)

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == ["Spec.Newest", "Spec.Middle", "Spec.Oldest"]


async def test_filtered_rows_keep_newest_updated_first(capsys):
    now = datetime.now(timezone.utc)
    everything = [
        _declaration("Spec.Stale", last_updated=now - timedelta(days=5)),
        _declaration("Spec.Fresh", last_updated=now - timedelta(minutes=5)),
    ]

    await _run(["project-123", "--status", "PROVED"], everything=everything)

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == ["Spec.Fresh", "Spec.Stale"]


async def test_a_filter_shows_the_first_limit_rows_and_counts_the_rest(capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(f"Spec.P{i}") for i in range(5)]

    await _run(["project-123", "--status", "PROVED", "--limit", "2"], everything=everything)

    assert len(_rows(capsys.readouterr().out)) == 2
    assert "3 more not shown. Raise --limit to see more." in caplog.text


async def test_limit_is_applied_after_the_sort(capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration("Spec.zulu"), _declaration("Spec.alpha")]

    await _run(["project-123", "--sort", "name", "--limit", "1"], everything=everything)

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == ["Spec.alpha"]
    assert "1 more not shown" in caplog.text


@pytest.mark.parametrize("limit", ["0", "-1"])
async def test_a_limit_below_one_is_refused_before_any_request(limit: str, capsys, resolve_project):
    action = _action()
    args = action.parser.parse_args(["project-123", "--limit", limit])

    with patch(LIST_ALL) as mock_all:
        with pytest.raises(SystemExit) as exit_info:
            action.preflight(args)

    assert exit_info.value.code == 2
    assert "--limit must be at least 1" in capsys.readouterr().err
    mock_all.assert_not_called()
    resolve_project.assert_not_awaited()


async def test_a_definition_shows_no_status(capsys):
    definition = _declaration("Spec.Width", status=DeclarationStatus.IN_PROGRESS)
    definition.declaration_type = DeclarationType.DEFINITION

    await _run(["project-123", "--kind", "definition"], everything=[definition])

    assert _rows(capsys.readouterr().out)[0].split()[:2] == ["Spec.Width", "-"]


async def test_status_is_refused_for_definitions(capsys, resolve_project):
    action = _action()
    args = action.parser.parse_args(["project-123", "--kind", "definition", "--status", "IN_PROGRESS"])

    with patch(LIST_ALL) as mock_all:
        with pytest.raises(SystemExit) as exit_info:
            action.preflight(args)

    assert exit_info.value.code == 2
    assert "definitions are never proved or refuted" in capsys.readouterr().err
    mock_all.assert_not_called()
    resolve_project.assert_not_awaited()


@pytest.mark.parametrize("argv", [["--pagination-key", "k1"], ["--pagination-key=k1", "--sort", "name"]])
def test_pagination_key_is_an_unknown_option(argv, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["aristotle", "properties", "project-123", *argv])

    with patch(LIST_ALL) as listed_all, pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    listed_all.assert_not_called()
    assert capsys.readouterr().err.endswith("aristotle properties: error: unknown option --pagination-key\n")


# --- output formats ---


async def test_json_is_the_whole_listing_and_nothing_else(capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration("Spec.A"), _declaration("Spec.B", source_file="rtl/top.sv", source_line=7)]

    await _run(["project-123", "--json"], everything=everything)

    out = capsys.readouterr().out
    printed = json.loads(out)  # would fail if anything else had been printed
    assert list(printed) == ["project_id", "declarations", "pagination_key"]
    assert printed["pagination_key"] is None
    records = printed["declarations"]
    assert [r["name"] for r in records] == ["Spec.A", "Spec.B"]
    assert set(records[0]) == set(DeclarationRecord.model_json_schema(mode="serialization")["properties"])
    assert records[0]["status"] == DeclarationStatus.PROVED.value
    assert records[0]["status_name"] == "PROVED"
    assert records[1]["source_file"] == "rtl/top.sv" and records[1]["source_line"] == 7
    assert caplog.text == ""


async def test_json_carries_each_declarations_artifact_paths(capsys):
    everything = [_declaration("Spec.A"), _declaration("Spec.B", artifact_paths=["sim/cex.vcd", "sim/cex_tb.sv"])]

    await _run(["project-123", "--json"], everything=everything)

    records = json.loads(capsys.readouterr().out)["declarations"]
    assert [r["artifact_paths"] for r in records] == [[], ["sim/cex.vcd", "sim/cex_tb.sv"]]


async def test_json_carries_each_declarations_coverage_and_null_without_one(capsys):
    everything = [_declaration("Spec.A", coverage=UPPER), _declaration("Spec.B")]

    await _run(["project-123", "--json"], everything=everything)

    records = json.loads(capsys.readouterr().out)["declarations"]
    assert [r["coverage"] for r in records] == [
        {"percentage": 85.4, "possibly_lower": True, "uncovered": "The `rd_ptr` wrap in fifo.v."},
        None,
    ]


async def test_json_with_a_filter_is_the_filtered_set(capsys):
    everything = [
        _declaration("Spec.Proved", status=DeclarationStatus.PROVED),
        _declaration("Spec.Refuted", status=DeclarationStatus.REFUTED),
    ]

    await _run(["project-123", "--status", "REFUTED", "--json"], everything=everything)

    page = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in page["declarations"]] == ["Spec.Refuted"]
    assert page["pagination_key"] is None


@pytest.mark.parametrize("flags", [[], ["--status", "PROVED"]], ids=["unfiltered", "filtered"])
async def test_json_is_every_match_unless_a_limit_is_given(flags, capsys, caplog):
    caplog.set_level(logging.INFO)
    everything = [_declaration(f"Spec.P{i}") for i in range(150)]

    # No --limit: every match, and no key, though the server's pages hold 100.
    await _run(["project-123", *flags, "--json"], everything=everything)
    printed = json.loads(capsys.readouterr().out)
    assert (len(printed["declarations"]), printed["pagination_key"]) == (150, None)
    assert "not shown" not in caplog.text

    # Explicit --limit: the slice and the "more not shown" note apply.
    await _run(["project-123", *flags, "--json", "--limit", "5"], everything=everything)
    printed = json.loads(capsys.readouterr().out)
    assert [r["name"] for r in printed["declarations"]] == [f"Spec.P{i}" for i in range(5)]
    assert printed["pagination_key"] is None
    assert "145 more not shown" in caplog.text


async def test_json_with_nothing_found_is_an_empty_page(capsys, caplog):
    caplog.set_level(logging.INFO)

    await _run(["project-123", "--json"])

    assert json.loads(capsys.readouterr().out) == {
        "project_id": "project-123",
        "declarations": [],
        "pagination_key": None,
    }
    assert "No properties found." not in caplog.text


async def test_failed_rows_carry_the_reason(capsys):
    everything = [
        _declaration(
            "Spec.Budget", status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.OUT_OF_BUDGET
        ),
        _declaration(
            "Spec.Crash", status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.SYSTEM_ERROR
        ),
        _declaration(
            "Spec.Unfinished", status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.INCOMPLETE
        ),
        _declaration(
            "Spec.Cancelled", status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.CANCELED
        ),
        _declaration("Spec.NoReason", status=DeclarationStatus.FAILED),
    ]

    await _run(["project-123"], everything=everything)

    rows = _rows(capsys.readouterr().out)
    assert "UNRESOLVED (out of budget)" in rows[0]
    assert "UNRESOLVED (system error)" in rows[1]
    assert "UNRESOLVED (incomplete)" in rows[2]
    assert "UNRESOLVED (cancelled)" in rows[3]
    assert "UNRESOLVED " in rows[4] and "(" not in rows[4]


async def test_a_row_whose_proof_no_longer_checks_says_so_within_the_status_column(capsys):
    broken = _declaration(
        "Spec.Broken", status=DeclarationStatus.FAILED, failure_reason=DeclarationFailureReason.PROOF_CHECK_FAILED
    )

    await _run(["project-123"], everything=[broken, _declaration("Spec.Holds")])

    out = capsys.readouterr().out
    rows = _rows(out)
    # The column widens to the longest status, so the next one stays aligned.
    status, evidence = out.splitlines()[0].index("STATUS"), out.splitlines()[0].index("EVIDENCE")
    created_by = rows[0].index("Aristotle")
    assert rows[0][status:evidence].rstrip() == "UNRESOLVED (proof broken)"
    assert rows[1].index("Aristotle") == created_by


@pytest.mark.parametrize(("code", "name"), [(3, "PROOF_CHECK_FAILED"), (4, "INCOMPLETE"), (5, "CANCELED")])
async def test_json_keeps_the_code_and_name_of_the_failure_reason(code: int, name: str, capsys):
    failed = _declaration("Spec.Failed", status=DeclarationStatus.FAILED, failure_reason=code)

    await _run(["project-123", "--json"], everything=[failed])

    record = json.loads(capsys.readouterr().out)["declarations"][0]
    assert (record["failure_reason"], record["failure_reason_name"]) == (code, name)


async def test_created_by_and_location_columns(capsys):
    everything = [
        _declaration("Spec.A", source=DeclarationSource.USER, source_file="rtl/top.sv", source_line=12),
        _declaration("Spec.B", source=DeclarationSource.AGENT, source_file="rtl/top.sv"),
        _declaration("Spec.C", source=DeclarationSource.UNKNOWN),
    ]

    await _run(["project-123"], everything=everything)

    rows = _rows(capsys.readouterr().out)
    assert rows[0].split()[3:] == ["you", "1", "hour", "ago", "rtl/top.sv:12"]
    assert rows[1].split()[3:] == ["Aristotle", "1", "hour", "ago", "rtl/top.sv"]
    assert rows[2].split()[3:] == ["-", "1", "hour", "ago", "-"]


CREDITS = [f"CreditCounterSpec.Credits{n}.credit_counter_never_exceeds_max_zero_unconstrained" for n in (2, 3)]


async def test_piped_output_prints_every_name_in_full_in_one_column(capsys, caplog):
    caplog.set_level(logging.INFO)
    names = [*CREDITS, "Spec.Short"]

    with patch(TERMINAL_WIDTH, return_value=None):
        await _run(["project-123"], everything=[_declaration(name) for name in names])

    rows = _rows(capsys.readouterr().out)
    assert [row.split()[0] for row in rows] == names
    status = max(map(len, names)) + 1
    assert all(row[status:].startswith("PROVED") for row in rows)
    assert SHORTENED not in caplog.text


async def test_a_wide_terminal_prints_every_name_in_full(capsys, caplog):
    caplog.set_level(logging.INFO)

    with patch(TERMINAL_WIDTH, return_value=200):
        await _run(["project-123"], everything=[_declaration(name) for name in CREDITS])

    assert [row.split()[0] for row in _rows(capsys.readouterr().out)] == CREDITS
    assert SHORTENED not in caplog.text


async def test_a_narrow_terminal_cuts_the_shared_namespace_before_the_middle(capsys, caplog):
    caplog.set_level(logging.INFO)

    with patch(TERMINAL_WIDTH, return_value=100):
        await _run(["project-123"], everything=[_declaration(name) for name in CREDITS])

    out = capsys.readouterr().out
    shown = [row.split()[0] for row in _rows(out)]
    # Names take what the other columns leave of the 99 a line may fill.
    assert all(len(name) == out.index("STATUS") - 1 for name in shown)
    assert shown[0].startswith("...Credits2.") and shown[1].startswith("...Credits3.")
    assert max(map(len, out.splitlines())) == 99
    assert SHORTENED in caplog.text


async def test_an_80_column_terminal_fits_the_table_by_cutting_names(capsys):
    name = "Spec.Arbiter.Fairness." + "VeryLongIdentifier" * 3

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[_declaration(name), _declaration("Spec.Holds")])

    out = capsys.readouterr().out
    assert max(map(len, out.splitlines())) == 79
    shown = _rows(out)[0].split()[0]
    assert shown.startswith("...Arbiter.") and shown.endswith("LongIdentifier")


async def test_a_table_too_wide_for_the_terminal_anyway_keeps_30_characters_of_a_name(capsys):
    name = "Spec.Arbiter.Fairness." + "VeryLongIdentifier" * 3

    with patch(TERMINAL_WIDTH, return_value=40):
        await _run(["project-123"], everything=[_declaration(name)])

    shown = _rows(capsys.readouterr().out)[0].split()[0]
    assert shown == "Spec.Arbiter....LongIdentifier"


ALIKE = ["CreditCounterSpec.reset_clears_credit_counter", "CreditCounterSpec.reset_clears_grant_counter"]
"""Two names whose shortened forms look alike below 22 characters."""


async def test_names_too_alike_to_fit_once_told_apart_keep_30_characters_as_the_locations_do(capsys):
    round_robin = {"source_file": "rtl/arbiter/fairness/round_robin_arbiter.sv", "source_line": 117}
    refuted = {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.COUNTEREXAMPLE}
    everything = [
        *[_declaration(name, **round_robin) for name in ALIKE],
        _declaration("ArbiterSpec.no_request_is_starved_for_long", **refuted, **round_robin),
    ]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=everything)

    lines = capsys.readouterr().out.splitlines()
    status = lines[0].index("STATUS")
    assert [row[:status].rstrip() for row in lines[2:]] == [
        "...reset_clears_credit_counter",
        "...reset_clears_grant_counter",
        "ArbiterSpec.n...arved_for_long",
    ]
    assert all(row.endswith(" .../round_robin_arbiter.sv:117") for row in lines[2:])


async def test_the_name_column_takes_only_what_the_shown_names_need_so_locations_fit(capsys):
    fifo = {"source_file": "rtl/fifo/fifo_ctrl.sv"}
    refuted = {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.NEGATION_PROVED}
    everything = [
        _declaration("Aristotle.Spec.Fifo.Properties.no_overflow", **refuted, **fifo, source_line=117),
        _declaration("Aristotle.Spec.Fifo.Properties.no_underflow", **fifo, source_line=142),
    ]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=everything)

    out = capsys.readouterr().out
    assert max(map(len, out.splitlines())) == 79
    assert out.index("STATUS") == len("...no_underflow ")
    assert [row.split()[0] for row in _rows(out)] == ["...no_overflow", "...no_underflow"]


async def test_names_too_alike_to_shorten_take_their_room_from_locations_so_the_table_still_fits(capsys):
    names = [*ALIKE, "CreditCounterSpec.credit_counter_never_exceeds_max", "FifoSpec.never_overflows"]
    located = [{"source_file": "rtl/credit_counter.sv", "source_line": line} for line in (10, 11, 12, 13)]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[_declaration(n, **at) for n, at in zip(names, located)])

    out = capsys.readouterr().out
    assert max(map(len, out.splitlines())) == 79
    rows = _rows(out)
    assert [row.split()[0] for row in rows[:2]] == ["...reset_...it_counter", "...reset_...nt_counter"]
    assert rows[0].endswith(" ...t_counter.sv:10")


async def test_names_alike_until_nearly_whole_keep_the_rows_in_line(capsys):
    alike = [f"Spec.{'x' * 30}{n}{'y' * 30}" for n in (1, 2)]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[_declaration(name) for name in [*alike, "Spec.Holds"]])

    lines = capsys.readouterr().out.splitlines()
    status = lines[0].index("STATUS")
    shown = [row[:status].rstrip() for row in lines[2:]]
    assert shown[0] != shown[1] and shown[2] == "Spec.Holds"
    assert all(row[status:].startswith("PROVED") for row in lines[2:])


async def test_a_table_that_cant_fit_names_in_full_tries_them_shortened_before_wrapping(capsys):
    names = ["CreditCounterSpec.resets", "CreditCounterSpec.saturates"]
    counter = {"source_file": "rtl/credit_counter.sv"}

    with patch(TERMINAL_WIDTH, return_value=70):
        await _run(
            ["project-123"], everything=[_declaration(n, **counter, source_line=41 + n.count("s")) for n in names]
        )

    out = capsys.readouterr().out
    assert max(map(len, out.splitlines())) == 69
    assert [row.split()[0] for row in _rows(out)] == ["...resets", "...saturates"]


LOCATED = {"source_file": "rtl/arbiter/fairness/round_robin_arbiter.sv", "source_line": 117}


async def test_an_80_column_terminal_cuts_a_long_location_at_its_start(capsys):
    everything = [_declaration("Spec.Fair", **LOCATED), _declaration("Spec.Holds")]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=everything)

    out = capsys.readouterr().out
    assert max(map(len, out.splitlines())) == 79
    rows = _rows(out)
    assert rows[0].split()[0] == "Spec.Fair" and rows[0].endswith(" .../round_robin_arbiter.sv:117")
    assert rows[1].endswith(" -")


async def test_a_name_or_location_with_whitespace_or_a_control_character_stays_on_its_row_and_in_line(capsys):
    odd = _declaration("Spec.a\tb\nc\x1b", source_file="rtl/a\nb.sv", source_line=3)

    with patch(TERMINAL_WIDTH, return_value=None):
        await _run(["project-123"], everything=[odd, _declaration("Spec.Holds")])

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 4
    status = lines[0].index("STATUS")
    assert lines[2][:status] == "Spec.a\\tb\\nc\\x1b " and lines[2].endswith(" rtl/a b.sv:3")
    assert lines[3][status:].startswith("PROVED")


async def test_names_apart_only_in_whitespace_show_apart_for_aristotle_property_to_take_as_shown(capsys):
    names = ["Spec.a b", "Spec.a\tb", "Spec.a  b", "Spec.a\nb", " Spec.a b", "Spec.a b ", "Spec.a\xa0b"]

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[_declaration(name) for name in names])

    lines = capsys.readouterr().out.splitlines()
    status = lines[0].index("STATUS")
    assert [line[:status].rstrip() for line in lines[2:]] == [
        "Spec.a b",
        "Spec.a\\tb",
        "Spec.a  b",
        "Spec.a\\nb",
        "\\x20Spec.a b",
        "Spec.a b\\x20",
        "Spec.a\\xa0b",
    ]


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("Spec.a\tb", "Spec.a\\tb"),
        ("Spec.a\nb", "Spec.a\\nb"),
        ("Spec.a\r\nb", "Spec.a\\r\\nb"),
        ("Spec.a b ", "Spec.a b\\x20"),
        ("Spec.a\xa0b", "Spec.a\\xa0b"),
        ("Spec.a\u3000b", "Spec.a\\u3000b"),
        ("Spec.a\x1bb", "Spec.a\\x1bb"),
        ("Spec.a\u200bb", "Spec.a\\u200bb"),
        ("Spec.a\u202eb", "Spec.a\\u202eb"),
        ("Spec.a\xadb", "Spec.a\\xadb"),
        ("Spec.\udc80", "Spec.\\x80"),
        ("Spec.é_数", "Spec.é_数"),
        (" Spec.a  b", "\\x20Spec.a  b"),
        (" a ", "\\x20a\\x20"),
        ("  ", "\\x20\\x20"),
        ("", "-"),
    ],
)
def test_name_text_escapes_what_python_does_not_count_printable_and_a_space_at_either_end(name: str, shown: str):
    assert name_text(name) == shown


async def test_piped_a_name_longer_than_80_characters_pushes_its_row_along_rather_than_pad_every_row(capsys):
    long_name = "Spec." + "very_long_property_name_" * 4

    with patch(TERMINAL_WIDTH, return_value=None):
        await _run(["project-123"], everything=[_declaration(long_name), _declaration("Spec.Holds")])

    lines = capsys.readouterr().out.splitlines()
    status = lines[0].index("STATUS")
    assert status == 81
    assert lines[2].startswith(long_name + " PROVED")
    assert lines[3][status:].startswith("PROVED")


async def test_a_long_status_beside_locations_keeps_30_characters_of_names_and_locations_where_it_cant_fit(capsys):
    unresolved = {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.OUT_OF_BUDGET}
    name = "CreditCounterSpec.credit_counter_never_exceeds_max"

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(["project-123"], everything=[_declaration(name, **unresolved, **LOCATED)])

    out = capsys.readouterr().out
    [row] = _rows(out)
    assert out.index("STATUS") == 31
    assert row.split()[0] == "CreditCounter...er_exceeds_max"
    assert row.endswith(" .../round_robin_arbiter.sv:117")


async def test_a_name_within_three_characters_of_30_stays_whole_where_the_table_cant_fit(capsys):
    unresolved = {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.OUT_OF_BUDGET}

    with patch(TERMINAL_WIDTH, return_value=80):
        await _run(
            ["project-123"], everything=[_declaration("CreditCounterSpec.never_overflow", **unresolved, **LOCATED)]
        )

    [row] = _rows(capsys.readouterr().out)
    assert row.split()[0] == "CreditCounterSpec.never_overflow"
    assert row.endswith(" .../round_robin_arbiter.sv:117")


async def test_piped_output_prints_every_location_in_full(capsys):
    with patch(TERMINAL_WIDTH, return_value=None):
        await _run(["project-123"], everything=[_declaration("Spec.Fair", **LOCATED)])

    assert _rows(capsys.readouterr().out)[0].endswith(" rtl/arbiter/fairness/round_robin_arbiter.sv:117")


@pytest.mark.parametrize(
    ("names", "namespaces"),
    [
        (["A.B.x", "A.B.y"], ["A.B.", "A.B."]),
        (["A.B.c", "A.Bc.d"], ["A.", "A."]),
        (["Ab.x", "Ac.y"], ["", ""]),
        (["A.x", "B.y"], ["", ""]),
        (["A.B.x"], [""]),
        (["C.Credits2.x", "C.Credits3.x", "Arbiter.y"], ["C.", "C.", ""]),
        (["S.A.x", "S.B.z", "S.A.y"], ["S.A.", "S.", "S.A."]),
    ],
)
def test_shared_namespaces_are_whole_dotted_components_another_name_shares(names: list[str], namespaces: list[str]):
    shared = shared_namespaces(names)
    assert [shared[name] for name in names] == namespaces


@pytest.mark.parametrize("columns", [80, 120])
async def test_a_narrow_terminal_keeps_names_from_several_namespaces_apart(columns: int, capsys):
    names = [*CREDITS, "ArbiterSpec.no_double_grant"]

    with patch(TERMINAL_WIDTH, return_value=columns):
        await _run(["project-123"], everything=[_declaration(name) for name in names])

    shown = [row.split()[0] for row in _rows(capsys.readouterr().out)]
    assert shown[0].startswith("...Credits2.") and shown[1].startswith("...Credits3.")
    assert shown[2] == "ArbiterSpec.no_double_grant"


def test_nothing_is_matched_when_every_name_fits():
    names = [*CREDITS, "Spec.Short"]

    with patch("aristotlelib.cli.command.properties.shortened_name_pattern") as pattern:
        assert shown_names(names, 200) == names

    pattern.assert_not_called()


def test_names_that_would_still_look_alike_are_shown_whole():
    alike = [f"Spec.{'x' * 30}{n}{'y' * 30}" for n in (1, 2)]

    assert shown_names([*alike, "Spec.short"], 40) == [*alike, "Spec.short"]


def test_shorten_name_cuts_the_namespace_then_the_middle():
    assert shorten_name("Spec.Short", 20, "Spec.") == "Spec.Short"
    assert shorten_name("LongNamespace.property_name", 20, "LongNamespace.") == "...property_name"
    assert shorten_name("LongNamespace.a_much_longer_property_name", 20, "LongNamespace.") == "...a_muc...erty_name"
    assert shorten_name("Ns.a_much_longer_property_name", 20, "Ns.") == "Ns.a_muc...erty_name"


def test_shown_location_keeps_the_line_and_the_end_of_the_path():
    assert shown_location("rtl/counter.sv:12", 20) == "rtl/counter.sv:12"
    assert shown_location("rtl/arbiter/round_robin.sv:117", 20) == "...ound_robin.sv:117"


def test_truncate_middle_keeps_both_ends():
    assert truncate_middle("abcdefghij", 7) == "ab...ij"
    assert truncate_middle("short", 7) == "short"
    assert truncate_middle("exactly", 7) == "exactly"


# --- a project the server will not show ---


@pytest.mark.parametrize("json_flag", [[], ["--json"]], ids=["table", "--json"])
async def test_a_missing_project_is_one_line_not_a_traceback(json_flag, capsys, caplog):
    caplog.set_level(logging.ERROR)
    action = _action()
    args = action.parser.parse_args(["project-typo", *json_flag])
    # An unknown project answers 403.
    forbidden = AristotleAPIError("forbidden", status_code=403)

    with patch(LIST_ALL, side_effect=forbidden):
        with pytest.raises(SystemExit) as exited:
            await action.run_action(args)

    assert exited.value.code == 4

    assert capsys.readouterr().out == ""
    assert "Project project-typo not found or not accessible." in caplog.text


async def test_other_api_errors_still_reach_the_generic_handler():
    action = _action()
    args = action.parser.parse_args(["project-123"])

    with patch(LIST_ALL, side_effect=AristotleAPIError("down", status_code=500)):
        with pytest.raises(AristotleAPIError):
            await action.run_action(args)


@pytest.mark.parametrize(
    "status",
    [
        {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.COUNTEREXAMPLE},
        {"status": DeclarationStatus.REFUTED, "evidence": DeclarationEvidence.BOTH},
        {"status": DeclarationStatus.FAILED, "failure_reason": DeclarationFailureReason.OUT_OF_BUDGET},
    ],
    ids=["counterexample", "both", "out of budget"],
)
async def test_wider_columns_take_space_from_names_so_the_table_still_fits(status, capsys):
    long_name = "Spec.Arbiter.Fairness." + "VeryLongIdentifier" * 3
    located = {"source_file": "rtl/arbiter/round_robin.sv", "source_line": 117}
    everything = [_declaration(long_name, **status, **located), _declaration("Spec.Holds", **located)]

    with patch(TERMINAL_WIDTH, return_value=120):
        await _run(["project-123"], everything=everything)

    assert all(len(line) < 120 for line in capsys.readouterr().out.splitlines())


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--status", "REFUTED"], ["Spec.REFUTED"]),
        (["--status", "IN_PROGRESS"], ["Spec.IN_PROGRESS"]),
        (["--status", "UNRESOLVED"], ["Spec.FAILED"]),
        # NOT_VERIFIED, UNRESOLVED's old name, still works for scripts written against it.
        (["--status", "NOT_VERIFIED"], ["Spec.FAILED"]),
        (["--status", "UNRESOLVED", "--status", "PROVED"], ["Spec.FAILED", "Spec.PROVED"]),
    ],
    ids=["refuted", "in progress", "unresolved", "not verified, the old name", "unresolved or proved"],
)
async def test_status_takes_the_outcome_words_the_table_shows(argv, expected, capsys):
    everything = [_declaration(f"Spec.{s.name}", status=s) for s in DeclarationStatus if s != DeclarationStatus.UNKNOWN]

    await _run(["project-123", *argv, "--sort", "name", "--json"], everything=everything)

    assert [d["name"] for d in json.loads(capsys.readouterr().out)["declarations"]] == expected


POINTER = "properties lists a project's properties; show one property with:\n  aristotle property <project-id> <name>"


@pytest.mark.parametrize(
    ("argv", "left_over"),
    [
        (["project-123", "fifo_never_overflows"], "fifo_never_overflows"),
        (["FIFO run", "Spec.never overflows", "--json"], "Spec.never overflows"),
        (["FIFO", "overflow"], "overflow"),
        (["project-123", "--status", "PROVED", "REFUTED"], "REFUTED"),
        (["--status", "PROVED", "REFUTED", "project-123"], "project-123"),
        (["project-123", "--kind", "property", "definition"], "definition"),
        (["project-123", "--limit", "5", "10"], "10"),
        (["FIFO", "run", "--status", "PROVED", "REFUTED"], "run REFUTED"),
    ],
    ids=[
        "a name",
        "after an option",
        "an unquoted name",
        "a second status",
        "before the project",
        "a default",
        "a number",
        "on both sides of an option",
    ],
)
def test_a_word_left_over_is_unrecognized_and_points_at_the_property_command(argv, left_over, monkeypatch, capsys):
    # The CLI's own parser, which adds the command's pointer to argparse's error for words left over.
    monkeypatch.setattr("sys.argv", ["aristotle", "properties", *argv])

    with patch(LIST_ALL) as listed_all, pytest.raises(SystemExit) as exit_info:
        main()

    assert exit_info.value.code == 2
    listed_all.assert_not_called()
    assert capsys.readouterr().err.endswith(
        f"aristotle properties: error: unrecognized arguments: {left_over}. {POINTER}\n"
    )
