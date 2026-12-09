"""Tests for aristotlelib.cli.table."""

import os
from unittest.mock import Mock, patch

import pytest

from aristotlelib.cli.table import (
    LEAST_WIDTH,
    PIPED_WIDTH,
    UNFIT_WIDTH,
    display_width,
    fit_widths,
    one_line,
    print_table,
    short_ids,
    shown_ids,
    terminal_width,
)


@pytest.mark.parametrize(
    ("text", "columns"),
    [
        ("Spec.Holds", 10),
        ("Spec.证明", 9),
        ("ＡＢ", 4),
        ("e\u0301", 1),
        ("\u0915\u0941", 1),
        ("\u302a", 0),
        ("\u302e\u302f", 4),
        ("a\u20dd", 1),
        ("a\u200b", 1),
        ("", 0),
    ],
    ids=[
        "ascii",
        "wide",
        "full-width",
        "nonspacing mark",
        "nonspacing mark of no combining class",
        "wide nonspacing mark",
        "wide spacing marks",
        "enclosing mark",
        "format character",
        "empty",
    ],
)
def test_display_width_counts_the_terminal_columns_a_text_takes(text: str, columns: int):
    assert display_width(text) == columns


def test_one_line_collapses_whitespace_and_cuts_to_the_width():
    assert one_line(" Which\n\n  reset?\t", 20) == "Which reset?"
    assert one_line("x" * 10, 10) == "x" * 10
    assert one_line("x" * 11, 10) == "x" * 7 + "..."
    assert one_line("Here is\nthe final version:\n" + "x" * 500) == "Here is the final version: " + "x" * 500


@pytest.mark.parametrize(
    ("widths", "cuttable", "columns", "expected"),
    [
        ([36, 11, 500, 7], {2}, None, [36, 11, PIPED_WIDTH, 7]),
        ([36, 11, 40, 7], {2}, None, [36, 11, 40, 7]),
        ([36, 11, 40, 7], {2}, 120, [36, 11, 40, 7]),
        ([36, 11, 1_000_000, 7], {2}, 100, [36, 11, 42, 7]),
        ([36, 11, 60, 7], {2}, 100, [36, 11, 42, 7]),
        ([36, 11, 60, 7], {2}, 74, [36, 11, LEAST_WIDTH, 7]),
        ([36, 11, 60, 7], {2}, 73, [36, 11, UNFIT_WIDTH, 7]),
        ([36, 11, 33, 7], {2}, 60, [36, 11, 33, 7]),
        ([36, 11, 13, 7], {2}, 40, [36, 11, 13, 7]),
        ([8, 10, 90, 12], {2, 3}, 80, [8, 10, 46, 12]),
        ([8, 10, 90, 60], {2, 3}, 80, [8, 10, 29, 29]),
        ([8, 10, 90, 60], {2, 3}, 81, [8, 10, 30, 29]),
        ([8, 10, 101, 30], {2, 3}, 80, [8, 10, 28, 30]),
        ([8, 10, 31, 30], {2, 3}, 80, [8, 10, 29, 29]),
    ],
    ids=[
        "piped, padded to 80 at most",
        "piped, narrower than 80",
        "room to spare",
        "a value of a million characters",
        "cut to the room",
        "no narrower than the least",
        "too narrow even so, no narrower than 30",
        "too narrow even so, a value within three characters of 30 whole",
        "narrower than the least already",
        "the widest first",
        "the widest alike",
        "an odd column to spare, to the first",
        "a value within three characters of the cap kept whole, from the widest",
        "no column cut by more than three to give from",
    ],
)
def test_fit_widths_pads_piped_columns_to_80_at_most_and_narrows_the_widest_cuttable_ones_at_a_terminal(
    widths: list[int], cuttable: set[int], columns: int | None, expected: list[int]
):
    assert fit_widths(widths, cuttable, columns) == expected


def test_a_cell_prints_on_one_line_its_control_characters_escaped_within_its_column(capsys):
    with patch("aristotlelib.cli.table.terminal_width", return_value=None):
        print_table(("ID", "NAME", "STATUS"), [("p-1", "red\x1b[31m\nalert", "IDLE"), ("p-2", " \n", "IDLE")], {1})

    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "ID  NAME              STATUS",
        "----------------------------",
        "p-1 red\\x1b[31m alert IDLE",
        "p-2 -                 IDLE",
    ]


def test_a_terminal_cuts_the_cuttable_column_and_no_line_reaches_its_last_column(capsys):
    rows = [("p-1", "acme-hw/fifo-controller: ci @ fix/overflow-guard 9be41d0", "IDLE"), ("p-2", "short", "RUNNING")]

    with patch("aristotlelib.cli.table.terminal_width", return_value=40):
        print_table(("ID", "NAME", "STATUS"), rows, {1})

    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        "ID  NAME                        STATUS",
        "---------------------------------------",
        "p-1 acme-hw/fifo-controller:... IDLE",
        "p-2 short                       RUNNING",
    ]


def test_piped_a_long_value_prints_whole_and_pushes_its_row_along_rather_than_pad_every_row(capsys):
    rows = [("p-1", "x" * 200, "IDLE"), ("p-2", "short", "IDLE")]

    with patch("aristotlelib.cli.table.terminal_width", return_value=None):
        print_table(("ID", "NAME", "STATUS"), rows, {1})

    lines = capsys.readouterr().out.splitlines()
    status = lines[0].index("STATUS")
    assert status == len("p-1 ") + PIPED_WIDTH + 1
    assert lines[2] == "p-1 " + "x" * 200 + " IDLE"
    assert lines[3][status:] == "IDLE"


@pytest.mark.parametrize(("reported", "expected"), [(os.terminal_size((132, 40)), 132), (os.terminal_size((0, 0)), 80)])
def test_terminal_width_reads_a_terminal_that_reports_no_size_as_80_columns(reported, expected):
    with (
        patch("aristotlelib.cli.table.sys.stdout", Mock(isatty=Mock(return_value=True))),
        patch("aristotlelib.cli.table.shutil.get_terminal_size", return_value=reported),
    ):
        assert terminal_width() == expected


def test_terminal_width_is_none_when_stdout_is_not_a_terminal():
    with patch("aristotlelib.cli.table.sys.stdout", Mock(isatty=Mock(return_value=False))):
        assert terminal_width() is None


FULL = ["5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e20", "5f0c1d2e-3a4b-4c5d-8e6f-7a8b9c0d1e21"]
FULL_IDS = ["9be41d07-6c2a-4f3e-b5d6-1a8c7e9f2b40", "2fa30605-6b1e-4c9d-8a7f-3e5d1c0b9a82"]


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        ([], []),
        (["9be41d07-6c2a-4f3e", "2fa30605-6b1e-4c9d"], ["9be41d07", "2fa30605"]),
        (
            ["2fa30605-6b1e-4c9d", "9be41d07-6c2a-4f3e", "2fa30605-6b2f-4d0e"],
            ["2fa30605-6b1", "9be41d07", "2fa30605-6b2"],
        ),
        (
            ["2fa30605-6b1e", "2fa30605-7000", "2fa30605-6b1f"],
            ["2fa30605-6b1e", "2fa30605-7", "2fa30605-6b1f"],
        ),
        (FULL, FULL),
        (["2fa30605-6b1e-4c9d", "2fa30605-6b1e-4c9d"], ["2fa30605", "2fa30605"]),
        (["p-1", "p-10"], ["p-1", "p-10"]),
    ],
    ids=[
        "none",
        "apart in their first 8",
        "two alike in their first 8, in their order",
        "each as long as its nearest needs",
        "alike but for the last",
        "the same id twice",
        "shorter than 8",
    ],
)
def test_short_ids_cuts_each_id_to_8_characters_or_as_many_more_as_tell_it_from_the_others(
    ids: list[str], expected: list[str]
):
    assert short_ids(ids, 8) == expected


@pytest.mark.parametrize(
    ("columns", "full", "expected"),
    [(80, False, ["9be41d07", "2fa30605"]), (None, False, FULL_IDS), (80, True, FULL_IDS), (None, True, FULL_IDS)],
    ids=["terminal", "piped", "terminal, full", "piped, full"],
)
def test_shown_ids_are_short_only_at_a_terminal_and_unless_asked_for_in_full(
    columns: int | None, full: bool, expected: list[str]
):
    with patch("aristotlelib.cli.table.terminal_width", return_value=columns):
        assert shown_ids(FULL_IDS, 8, full) == expected
