"""The CLI's tables: a row per line, values in full when piped, and cut with "..." to fit a terminal."""

import os
import shutil
import sys
import unicodedata
from collections.abc import Collection, Iterable, Sequence

from aristotlelib.printable import escape_controls, print_line

ELLIPSIS = "..."
LEAST_WIDTH = 16
"""The narrowest a table cuts a column to, "..." included, to fit the terminal."""
UNFIT_WIDTH = 30
"""The narrowest a table that can't fit the terminal anyway cuts a column to, its rows wrapping."""
PIPED_WIDTH = 80
"""The most a piped table pads a column it would cut at a terminal; a longer value pushes the rest of its row along."""


def terminal_width() -> int | None:
    """The width in columns of the terminal stdout writes to, 80 where it reports none, as Python 3.10 passes on from
    such a pty; None when stdout isn't a terminal."""
    isatty = getattr(sys.stdout, "isatty", None)
    if isatty is None or not isatty():
        return None
    return shutil.get_terminal_size().columns or 80


def one_line(text: str, width: int | None = None) -> str:
    """``text`` with its whitespace collapsed to single spaces, cut to ``width`` characters with "..." if longer."""
    text = " ".join(text.split())
    if width is not None and len(text) > width:
        return text[: width - len(ELLIPSIS)] + ELLIPSIS
    return text


def cell_text(text: str) -> str:
    """``text`` as a table shows it: on one line with its control characters escaped, so that its length is the width
    it prints at; "-" if that leaves nothing."""
    return escape_controls(one_line(text)) or "-"


def short_ids(ids: Sequence[str], length: int) -> list[str]:
    """Each of ``ids`` cut to its first ``length`` characters, or to as many more as tell it from the others."""
    unique = sorted(set(ids))
    lengths = {}
    for i, id_ in enumerate(unique):
        # In sorted order, the longest prefix an id shares with any other is the one it shares with a neighbor.
        neighbors = unique[max(i - 1, 0) : i] + unique[i + 1 : i + 2]
        shared = max((len(os.path.commonprefix([id_, other])) for other in neighbors), default=0)
        lengths[id_] = max(length, shared + 1)
    return [id_[: lengths[id_]] for id_ in ids]


def shown_ids(ids: Sequence[str], length: int, full: bool) -> list[str]:
    """``ids`` as a table shows them: at a terminal, unless ``full``, as short_ids() cuts them; piped, in full."""
    return short_ids(ids, length) if not full and terminal_width() is not None else list(ids)


def unfit_width(width: int) -> int:
    """The width a table that can't fit gives a column ``width`` wide it may cut: UNFIT_WIDTH, or ``width`` if that
    is no more than "..." longer."""
    return width if width <= UNFIT_WIDTH + len(ELLIPSIS) else UNFIT_WIDTH


def fit_widths(widths: Sequence[int], cuttable: Collection[int], columns: int | None) -> list[int]:
    """The columns' ``widths`` as a table prints them: piped, each ``cuttable`` one padded to PIPED_WIDTH at most; at a
    terminal ``columns`` wide, the widest cuttable one narrowed first, none below LEAST_WIDTH, until a row stops short
    of the terminal's last column, and none below UNFIT_WIDTH if no row can."""
    if columns is None:
        return [min(width, PIPED_WIDTH) if i in cuttable else width for i, width in enumerate(widths)]
    # A space between columns, and the last column left empty, after which some consoles wrap.
    room = columns - len(widths)

    def capped(cap: int) -> list[int]:
        return [min(width, max(cap, LEAST_WIDTH)) if i in cuttable else width for i, width in enumerate(widths)]

    # A cap above the room can't fit, so the search starts at it.
    cap = min(max(widths), room)
    while cap > LEAST_WIDTH and sum(capped(cap)) > room:
        cap -= 1
    fitted = capped(cap)
    if sum(fitted) > room:
        return [unfit_width(width) if i in cuttable else width for i, width in enumerate(widths)]
    # The room a cap one higher couldn't share among the cut columns goes to the first of them.
    spare = room - sum(fitted)
    for i in sorted(cuttable):
        if spare and fitted[i] < widths[i]:
            fitted[i] += 1
            spare -= 1
    # A column whose widest value a cut would shorten by no more than "..." is long keeps its width, as the cut would
    # hide more than it saves, where the widest column cut further can give up the difference and keep LEAST_WIDTH.
    for i in sorted(cuttable):
        over = widths[i] - fitted[i]
        donors = [j for j in cuttable if widths[j] - fitted[j] > len(ELLIPSIS) and fitted[j] - over >= LEAST_WIDTH]
        if 0 < over <= len(ELLIPSIS) and donors:
            widest = max(donors, key=lambda j: fitted[j])
            fitted[i], fitted[widest] = widths[i], fitted[widest] - over
    return fitted


def display_width(text: str) -> int:
    """The terminal columns ``text`` takes: none for a nonspacing, enclosing or format character, two for a wide or
    full-width one, else one."""
    return sum(
        0 if unicodedata.category(c) in ("Mn", "Me", "Cf") else 2 if unicodedata.east_asian_width(c) in "WF" else 1
        for c in text
    )


def row_text(cells: Sequence[str], widths: Sequence[int]) -> str:
    """``cells`` as print_rows() prints them, in columns ``widths`` characters wide."""
    return " ".join(f"{cell:<{width}}" for cell, width in zip(cells, widths)).rstrip()


def print_rows(headers: Sequence[str], rows: Iterable[Sequence[str]], widths: Sequence[int]) -> None:
    """Print ``rows`` under ``headers`` and a rule, in columns ``widths`` wide; a longer value runs on."""
    print(row_text(headers, widths))
    print("-" * (sum(widths) + len(widths) - 1))
    for row in rows:
        print_line(row_text(row, widths))


def print_table(headers: Sequence[str], rows: Sequence[Sequence[str]], cuttable: Collection[int]) -> None:
    """Print ``rows`` under ``headers`` in columns as fit_widths() sizes them: piped, with every value whole; at a
    terminal, with the values of ``cuttable`` columns cut to fit."""
    cells = [list(map(cell_text, row)) for row in rows]
    columns = terminal_width()
    widths = fit_widths([max(map(len, column)) for column in zip(headers, *cells)], cuttable, columns)
    if columns is not None:
        cells = [list(map(one_line, row, widths)) for row in cells]
    print_rows(headers, cells, widths)
