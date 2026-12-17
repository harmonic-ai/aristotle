import argparse
import logging
import os
import re
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from aristotlelib.api_request import AristotleAPIError, _IntermediaryError
from aristotlelib.ci.results import FAILURE_REASON_LABELS, refuted
from aristotlelib.cli.api_action import (
    PROJECT_REFERENCE_HELP,
    APIAction,
    print_json,
    project_from_reference,
)
from aristotlelib.cli.table import (
    ELLIPSIS,
    LEAST_WIDTH,
    cell_text,
    fit_widths,
    print_rows,
    terminal_width,
    unfit_width,
)
from aristotlelib.date_utils import format_relative_time
from aristotlelib.declaration import (
    Declaration,
    DeclarationFailureReason,
    DeclarationSource,
    DeclarationStatus,
    DeclarationType,
)
from aristotlelib.exit_codes import EXIT_NOT_FOUND
from aristotlelib.printable import escape_controls
from aristotlelib.results import DeclarationPage, DeclarationRecord

#: The outcome words --status takes, as the table shows them, and the statuses each covers; PROVED and IN_PROGRESS
#: are words and status names both. NOT_VERIFIED is the old name for UNRESOLVED, still taken but no longer listed.
OUTCOME_STATUSES = {
    "UNRESOLVED": {DeclarationStatus.FAILED},
    "NOT_VERIFIED": {DeclarationStatus.FAILED},
}
LISTED_STATUS_CHOICES = [
    "PROVED",
    "REFUTED",
    "IN_PROGRESS",
    "UNRESOLVED",
    "FAILED",
    "ALL",
]
STATUS_CHOICES = [*LISTED_STATUS_CHOICES, "NOT_VERIFIED"]
KINDS = {"property": DeclarationType.PROPERTY, "definition": DeclarationType.DEFINITION}
CREATED_BY = {"you": DeclarationSource.USER, "aristotle": DeclarationSource.AGENT, "all": None}
#: Each priority Aristotle rates, highest first, as the web app words it.
PRIORITY_LABELS = {"high": "High", "medium": "Medium", "low": "Low"}
#: Within a priority, --sort priority lists the refuted first, then the proved, unresolved and in progress, as the web
#: app does.
PRIORITY_OUTCOMES = [
    DeclarationStatus.REFUTED,
    DeclarationStatus.PROVED,
    DeclarationStatus.FAILED,
    DeclarationStatus.IN_PROGRESS,
]


def priority_rank(declaration: Declaration) -> tuple[int, int, str]:
    """Where --sort priority lists ``declaration``: high to low, then a priority this version doesn't know, then the
    unrated, each by outcome, then by name."""
    levels = list(PRIORITY_LABELS)
    if declaration.priority is None:
        level = len(levels) + 1
    else:
        level = levels.index(declaration.priority) if declaration.priority in levels else len(levels)
    status = declaration.status
    outcome = PRIORITY_OUTCOMES.index(status) if status in PRIORITY_OUTCOMES else len(PRIORITY_OUTCOMES)
    return level, outcome, declaration.name.casefold()


# (sort key, reverse): priorities highest first, timestamps newest first, names A to Z.
SORT_KEYS: dict[str, tuple[Callable[[Declaration], Any], bool]] = {
    "priority": (priority_rank, False),
    "updated": (lambda d: d.last_updated, True),
    "created": (lambda d: d.created_at, True),
    "name": (lambda d: d.name.casefold(), False),
}

DEFAULT_LIMIT = 30


def project_not_found(error: AristotleAPIError) -> bool:
    """The server answers an unknown project id with 403, so 403 and 404 are both reported as not found."""
    return error.status_code in (403, 404) and not isinstance(error, _IntermediaryError)


def created_by_label(declaration: Declaration) -> str:
    """The author as shown in the table: "you", "Aristotle" or "-"."""
    if declaration.source == DeclarationSource.USER:
        return "you"
    if declaration.source == DeclarationSource.AGENT:
        return "Aristotle"
    return "-"


#: A failure reason short enough for the table where its label isn't; `aristotle property` gives the label.
SHORT_FAILURE_REASONS = {DeclarationFailureReason.PROOF_CHECK_FAILED: "proof broken"}


#: The outcome each status comes to, as every command words it; any other status shows its name.
OUTCOME_LABELS = {
    DeclarationStatus.PROVED: "PROVED",
    DeclarationStatus.REFUTED: "REFUTED",
    DeclarationStatus.IN_PROGRESS: "IN PROGRESS",
    DeclarationStatus.FAILED: "UNRESOLVED",
}


def status_label(declaration: Declaration, short: bool = False) -> str:
    """The outcome the status comes to, with why a property is unresolved (``short`` to fit the table); "-" for a
    definition, as on the web."""
    if declaration.declaration_type != DeclarationType.PROPERTY:
        # The API reports every definition as IN_PROGRESS forever; status is proof progress.
        return "-"
    label = OUTCOME_LABELS.get(declaration.status, declaration.status.name)
    if declaration.status == DeclarationStatus.FAILED and (reason := declaration.failure_reason) is not None:
        reason_label = SHORT_FAILURE_REASONS.get(reason) if short else None
        detail = reason_label or FAILURE_REASON_LABELS.get(reason) or reason.name.lower().replace("_", " ")
        return f"{label} ({detail})"
    return label


def priority_label(declaration: Declaration) -> str:
    """The priority Aristotle rated, as the web app words it; "-" where it rated none."""
    if declaration.priority is None:
        return "-"
    return PRIORITY_LABELS.get(declaration.priority) or cell_text(declaration.priority)


def evidence_label(declaration: Declaration) -> str:
    """The reported evidence kind for a refuted property; a dash otherwise."""
    if (
        declaration.declaration_type == DeclarationType.PROPERTY
        and refuted(declaration)
        and declaration.evidence is not None
    ):
        return declaration.evidence.name
    return "-"


def location_label(declaration: Declaration) -> str:
    """``source_file:source_line``, or "-" when no location is recorded."""
    if declaration.source_file is None:
        return "-"
    if declaration.source_line is None:
        return declaration.source_file
    return f"{declaration.source_file}:{declaration.source_line}"


def shown_location(location: str, width: int) -> str:
    """``location`` cut at its start to fit ``width``, which keeps its line and as much of its path's end as fits."""
    if len(location) <= width:
        return location
    return ELLIPSIS + location[len(location) - width + len(ELLIPSIS) :]


def _shown(character: str) -> str:
    """``character`` as it is if Python counts it printable, as it does a space; else escaped, but for a lone surrogate,
    which is left to escape_controls()."""
    if character.isprintable() or "\ud800" <= character <= "\udfff":
        return character
    return character.encode("unicode_escape").decode("ascii")


def name_text(name: str) -> str:
    """``name`` as the table shows it before any cut, and as `aristotle property` takes it: on one line, with every
    character Python doesn't count printable escaped, such as a tab, a no-break space or a zero-width space, and a space
    at either end as ``\\x20``, so that names apart only in such characters show apart; "-" if empty."""
    body = name.strip(" ")
    lead = len(name) - len(name.lstrip(" "))
    trail = len(name) - lead - len(body)
    return "\\x20" * lead + escape_controls("".join(map(_shown, body))) + "\\x20" * trail or "-"


def truncate_middle(text: str, width: int) -> str:
    """Elide the middle of ``text`` to fit ``width``, keeping both ends of a dotted name."""
    if len(text) <= width:
        return text
    head = (width - len(ELLIPSIS)) // 2
    tail = width - len(ELLIPSIS) - head
    return f"{text[:head]}{ELLIPSIS}{text[-tail:]}"


def shared_namespaces(names: list[str]) -> dict[str, str]:
    """Each name's longest run of leading dotted components, final dot included, that another name starts with too."""
    unique = sorted(set(names))
    shared = {}
    for i, name in enumerate(unique):
        # In sorted order, the longest prefix a name shares with any other is the one it shares with a neighbor.
        neighbors = unique[max(i - 1, 0) : i] + unique[i + 1 : i + 2]
        prefix = max((os.path.commonprefix([name, other]) for other in neighbors), key=len, default="")
        shared[name] = prefix[: prefix.rfind(".") + 1]
    return shared


def shorten_name(name: str, width: int, namespace: str) -> str:
    """``name`` if it fits ``width``; else with ``namespace`` cut to an ellipsis, then elided in the middle to fit."""
    if len(name) <= width:
        return name
    if len(namespace) > len(ELLIPSIS) and name.startswith(namespace):
        name = ELLIPSIS + name[len(namespace) :]
    return truncate_middle(name, width)


CUT = re.compile(r"\.{3,}")
"""An ellipsis where a name was cut, with any dot of the name beside it."""


def shortened_name_pattern(name: str) -> re.Pattern[str]:
    """The casefolded names ``name`` can stand for: each cut is any text, and a leading one a whole namespace."""
    first, *rest = CUT.split(name.casefold())
    if not first and rest:
        return re.compile(r".*\." + ".*".join(map(re.escape, rest)))
    return re.compile(".*".join(map(re.escape, [first, *rest])))


ENDING = 8
"""How many final characters shown_names indexes names by; a match ends with the last uncut part of the shown text."""


def shown_names(names: list[str], width: int) -> list[str]:
    """``names`` as a column ``width`` wide shows them: each cut by the namespace it shares with another name and
    then in the middle, else in the middle alone, so that shortened_name_pattern matches no other name; else whole."""
    if all(len(name) <= width for name in names):
        return list(names)
    namespaces = shared_namespaces(names)
    folded = {name: name.casefold() for name in names}
    by_ending: dict[str, list[str]] = {}
    for name, fold in folded.items():
        by_ending.setdefault(fold[-ENDING:], []).append(name)

    def stands_for_only(text: str, name: str) -> bool:
        last = CUT.split(text.casefold())[-1]
        candidates = by_ending.get(last[-ENDING:], []) if len(last) >= ENDING else folded
        others = [other for other in candidates if other != name]
        if not others:
            return True
        pattern = shortened_name_pattern(text)
        return not any(pattern.fullmatch(folded[other]) for other in others)

    def show(name: str) -> str:
        if len(name) <= width:
            return name
        for text in (shorten_name(name, width, namespaces[name]), truncate_middle(name, width)):
            if stands_for_only(text, name):
                return text
        return name

    return [show(name) for name in names]


def fitted_names(names: list[str], width: int) -> list[str]:
    """``names`` as shown_names() shows them at the narrowest width from ``width`` up at which each fits it."""
    shown = shown_names(names, width)
    while max(map(len, shown)) > width:
        width += 1
        shown = shown_names(names, width)
    return shown


class Layout(NamedTuple):
    """A table as print_rows() prints it: its names and locations as shown, and its columns' widths."""

    names: list[str]
    locations: list[str]
    widths: list[int]


def table_layout(headers: Sequence[str], values: Sequence[list[str]], columns: int | None) -> Layout:
    """The table of ``values`` under ``headers``, names first and locations last, at a terminal ``columns`` wide;
    piped, with ``columns`` None, every value whole."""
    names, locations = values[0], values[-1]
    last = len(headers) - 1
    natural = [max(len(header), *map(len, column)) for header, column in zip(headers, values)]
    widths = fit_widths(natural, cuttable={0, last}, columns=columns)
    if columns is None:
        return Layout(names, locations, widths)
    # The name column takes what the names need once each is told apart, and the locations fit what's left. A table
    # that can't fit with names in full first tries them at the floor, where a namespace cut may need less.
    unfit = sum(widths) + len(widths) > columns
    shown = fitted_names(names, min(widths[0], LEAST_WIDTH) if unfit else widths[0])
    widths = fit_widths([max(len(headers[0]), *map(len, shown)), *natural[1:]], cuttable={last}, columns=columns)
    if sum(widths) + len(widths) > columns:
        # Rows that wrap anyway keep as much of each name as of each location.
        shown = fitted_names(names, max(widths[0], unfit_width(natural[0])))
        widths[0] = max(len(headers[0]), *map(len, shown))
    return Layout(shown, [shown_location(location, widths[last]) for location in locations], widths)


def _statuses(args: argparse.Namespace) -> set[DeclarationStatus]:
    """The --status filters; empty for ALL, the default."""
    if not args.status or "ALL" in args.status:
        return set()
    return {s for name in args.status for s in OUTCOME_STATUSES.get(name) or {DeclarationStatus[name]}}


class PropertiesAction(APIAction):
    @property
    def command_name(self) -> str:
        return "properties"

    @property
    def description(self) -> str:
        return (
            "List what a project proves: its properties, highest priority first where Aristotle rated them, else most "
            "recently updated first."
        )

    @classmethod
    def priority(cls) -> int:
        return 62

    def add_action_arguments(self) -> None:
        self.parser.add_argument(
            "project_id",
            type=str,
            help=f"The project: {PROJECT_REFERENCE_HELP}",
        )
        # Words left over, such as a property's name, are refused with a pointer at the command that shows one.
        self.parser.set_defaults(
            unrecognized_hint="properties lists a project's properties; show one property with:\n"
            "  aristotle property <project-id> <name>"
        )
        self.parser.add_argument(
            "--limit",
            type=int,
            help=f"Rows to show (default: {DEFAULT_LIMIT}, or all with --json).",
        )
        self.parser.add_argument(
            "--status",
            action="append",
            choices=STATUS_CHOICES,
            metavar="{" + ",".join(LISTED_STATUS_CHOICES) + "}",
            help="Only show properties with this status; repeatable.",
        )
        self.parser.add_argument(
            "--kind",
            choices=list(KINDS),
            default="property",
            help="List properties or definitions (default: property).",
        )
        self.parser.add_argument(
            "--sort",
            choices=list(SORT_KEYS),
            help="Order (default: priority where rated, else updated).",
        )
        self.parser.add_argument(
            "--created-by",
            choices=list(CREATED_BY),
            default="all",
            help="Show only yours, or only Aristotle's (default: all).",
        )
        self.parser.add_argument(
            "--json",
            action="store_true",
            help="Print the properties as JSON instead of a table.",
        )

    def preflight(self, args: argparse.Namespace) -> int | None:
        if args.status and "ALL" in args.status and len(set(args.status)) > 1:
            self.parser.error("--status ALL can't be combined with another status.")
        if _statuses(args) and KINDS[args.kind] != DeclarationType.PROPERTY:
            self.parser.error("--status applies to properties; definitions are never proved or refuted.")
        if args.limit is not None and args.limit < 1:
            self.parser.error("--limit must be at least 1")
        return None

    async def run_action(self, args: argparse.Namespace) -> None:
        kind = KINDS[args.kind]
        statuses = _statuses(args)
        source = CREATED_BY[args.created_by]
        limit = DEFAULT_LIMIT if args.limit is None else args.limit

        project = await project_from_reference(args.project_id)
        args.project_id = project.project_id
        try:
            # A conversation states its own, and lists none it has from its time as a project with tasks.
            everything = await project.get_declarations(kind)
        except AristotleAPIError as e:
            if not project_not_found(e):
                raise
            logging.error(f"Project {args.project_id} not found or not accessible.")
            raise SystemExit(EXIT_NOT_FOUND)
        matches = [
            d for d in everything if (not statuses or d.status in statuses) and (source is None or d.source == source)
        ]
        # As the web app orders them: by priority wherever Aristotle rated one, whatever the filters list. The
        # PRIORITY column follows, so the order explains itself even when every listed row is unrated.
        rated = any(d.priority is not None for d in everything)
        sort_key, newest_first = SORT_KEYS[args.sort or ("priority" if rated else "updated")]
        matches.sort(key=sort_key, reverse=newest_first)
        # JSON prints every match unless --limit was given; the "more not shown" note on stderr is invisible to a
        # pipeline.
        if args.limit is None and args.json:
            limit = len(matches)
        declarations = matches[:limit]
        hidden = len(matches) - len(declarations)

        if args.json:
            records = [DeclarationRecord.of(declaration) for declaration in declarations]
            print_json(DeclarationPage(project_id=args.project_id, declarations=records, pagination_key=None))
        elif not declarations:
            noun = "properties" if kind == DeclarationType.PROPERTY else "definitions"
            logging.info(f"No {noun} found.")
            return
        else:
            if self._print_table(declarations, rated):
                logging.info(
                    "\nSome names are shortened to fit the terminal. `aristotle property` takes them as shown, and "
                    "piped output and --json print them in full."
                )

        if hidden:
            logging.info(f"\n{hidden} more not shown. Raise --limit to see more.")

    @staticmethod
    def _print_table(declarations: list[Declaration], rated: bool) -> bool:
        """Print the table, with a PRIORITY column when ``rated``, as when Aristotle rated any of the project's
        properties; return whether a name was shortened to fit the terminal."""
        names = [name_text(declaration.name) for declaration in declarations]
        statuses = [status_label(declaration, short=True) for declaration in declarations]
        evidence = [evidence_label(declaration) for declaration in declarations]
        authors = [created_by_label(declaration) for declaration in declarations]
        updated = [format_relative_time(declaration.last_updated) for declaration in declarations]
        locations = [cell_text(location_label(declaration)) for declaration in declarations]
        headers = ["NAME", "STATUS", "EVIDENCE", "CREATED BY", "UPDATED", "LOCATION"]
        values = [names, statuses, evidence, authors, updated, locations]
        # Only where Aristotle rated one, so a project without priorities lists as it did.
        if rated:
            headers.insert(1, "PRIORITY")
            values.insert(1, [priority_label(declaration) for declaration in declarations])
        layout = table_layout(headers, values, terminal_width())
        print_rows(headers, zip(layout.names, *values[1:-1], layout.locations), layout.widths)
        return layout.names != names
