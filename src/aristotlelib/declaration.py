"""Declarations (properties and definitions) registered against a project."""

import asyncio
import html
import html.entities
import logging
import re
import time
import uuid
from typing import Any, Literal

import httpx
import pydantic

from aristotlelib import api_request
from aristotlelib.aristotle_object import SafeIntEnum
from aristotlelib.date_utils import UTCDatetime

logger = logging.getLogger("aristotle")

MAX_PAGE_SIZE = 100

_PAGE_INTERVAL = 0.5
"""Seconds from the start of one page to the start of the next when reading every page: at most two a second."""

_API_RESPONSE: dict[str, Any] = {"api_response": True}
"""Validation context of a declaration read from the API, the only one whose evidence may be ``UNKNOWN``."""

# Only complete `;`-terminated entities are decoded, as on the web (decodeHTMLStrict); html.unescape alone
# also applies HTML's legacy prefix rules, turning `&not_ready` and `&notready;` into `¬_ready` and `¬ready;`.
_HTML_ENTITY = re.compile(r"&(#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def _decode_entity(match: re.Match[str]) -> str:
    entity = match.group(1)
    if entity.startswith("#"):
        hexadecimal = entity[1] in "xX"
        digits = entity[2 if hexadecimal else 1 :].lstrip("0") or "0"
        # U+FFFD past U+10FFFF, as html.unescape gives, without its int() of a number past the digit limit.
        if len(digits) > (6 if hexadecimal else 7):
            return "\ufffd"
        return html.unescape(f"&#{'x' if hexadecimal else ''}{digits};")
    return html.entities.html5.get(f"{entity};", match.group(0))


def decode_html_entities(text: str) -> str:
    return _HTML_ENTITY.sub(_decode_entity, text)


class DeclarationType(SafeIntEnum):
    UNKNOWN = 0
    PROPERTY = 1
    DEFINITION = 2


class DeclarationSource(SafeIntEnum):
    UNKNOWN = 0
    AGENT = 1
    USER = 2


class DeclarationStatus(SafeIntEnum):
    UNKNOWN = 0
    IN_PROGRESS = 1
    REFUTED = 2
    PROVED = 3
    REMOVED = 4
    FAILED = 6


class DeclarationEvidence(SafeIntEnum):
    """How a refuted property was shown not to hold."""

    UNKNOWN = 0
    COUNTEREXAMPLE = 1
    NEGATION_PROVED = 2
    BOTH = 3


class DeclarationFailureReason(SafeIntEnum):
    """Why a property is ``FAILED``: the run stopped first, or the proof it had no longer checks."""

    UNKNOWN = 0
    OUT_OF_BUDGET = 1
    SYSTEM_ERROR = 2
    PROOF_CHECK_FAILED = 3  # Marked proved, but at the run's end its proof was missing, didn't build or used `sorry`.
    INCOMPLETE = 4  # Still in progress when its run ended COMPLETE_WITH_ERRORS.
    CANCELED = 5  # Still in progress when its run was cancelled.
    STATEMENT_CHECK_FAILED = 7  # Its Lean statement didn't build when its run ended; failure_message has the error.


class DeclarationCoverage(pydantic.BaseModel):
    """How much of the design a proved property's proofs use, as Aristotle last measured them."""

    percentage: float
    """The share of the design's source the proofs use, from 0 to 100, to a tenth: an upper estimate."""
    possibly_lower: bool
    """Whether the actual share may be lower than :attr:`percentage`, as when the measurement couldn't trace part of
    what it counts to a part of the design."""
    uncovered: str | None = None
    """Aristotle's own description of the main parts of the design the property doesn't cover, which nothing checks, as
    Markdown whose links are relative to the project's root; null when not described."""


class Declaration(pydantic.BaseModel):
    """A property or definition registered against a project."""

    project_id: str
    declaration_id: str
    declaration_type: DeclarationType
    source: DeclarationSource
    name: str
    status: DeclarationStatus
    failure_reason: DeclarationFailureReason | None = None
    """Set only when :attr:`status` is ``FAILED``; null otherwise."""
    failure_message: str | None = None
    """The error that comes with :attr:`failure_reason`, such as Lean's for a statement that doesn't build; null when
    there is none, and from a server that doesn't send one."""
    evidence: DeclarationEvidence | None = None
    """Required for REFUTED; nullable for other statuses."""
    evidence_message: str | None = None
    """The agent's explanation, preserved as received; it may contain inline Markdown."""
    filename: str
    """Path of the artifact Aristotle generated, usually a Lean file."""
    source_file: str | None = None
    """Path in the caller's own tree that the declaration is about; null when there is no single input file."""
    source_line: int | None = None
    """1-based line within :attr:`source_file` as of the uploaded tree; prefer :attr:`source_anchor`."""
    source_anchor: str | None = None
    """Verbatim text of the line at :attr:`source_line`; null when no location was recorded."""
    lean_code: str | None = None
    description: str | None = None
    """Plain text; the server's HTML escaping is undone on validation."""
    artifact_paths: list[str] = []
    """Paths in the project of the files Aristotle linked to it, such as a counterexample's trace; a null reads as []."""
    disproof_paths: list[str] = []
    """Paths in the project of the Lean proofs of a conversation's property's negation, which the web app shows as its
    proof of negation; empty for any other declaration."""
    coverage: DeclarationCoverage | None = None
    """The proof coverage of a proved property, as Aristotle last measured its proofs; null for any other, when it
    wasn't measured, and from a server that doesn't send it."""
    priority: str | None = None
    """How bad it is for the people who ship or run the code if the property doesn't hold, whatever its status, as
    Aristotle rated it: ``high``, ``medium`` or ``low``. Null for a definition, a property recorded before Aristotle
    rated priority, an account that isn't shown priority, and a priority that isn't text. A value this version doesn't
    know is kept as sent, and lists after ``low`` and before the unrated."""
    priority_reason: str | None = None
    """Aristotle's one sentence on what goes wrong if the property doesn't hold; null whenever :attr:`priority` is."""
    created_at: UTCDatetime
    last_updated: UTCDatetime
    # The first and last line, 1-based, of the declaration in ``filename`` that states a conversation's property in Lean,
    # which the project gives instead of ``lean_code``; None for any other.
    _lean_lines: tuple[int, int] | None = pydantic.PrivateAttr(default=None)
    # How a conversation's run stood as its properties were read, while the files it published can lag them: going or
    # paused; None once it ended, and for any other project's. The project's own record says neither.
    _run: Literal["running", "paused"] | None = pydantic.PrivateAttr(default=None)

    @pydantic.model_validator(mode="before")
    @classmethod
    def _legacy_refutation(cls, data: Any, info: pydantic.ValidationInfo) -> Any:
        """Read an older API node's status 2 for a negation proof and 5 for a counterexample, without evidence, as
        REFUTED with that evidence."""
        if info.context is not _API_RESPONSE or not isinstance(data, dict) or data.get("status") not in (2, 5):
            return data
        evidence = data.get("evidence")
        if evidence is None:
            legacy = data["status"] == 2
            evidence = DeclarationEvidence.NEGATION_PROVED if legacy else DeclarationEvidence.COUNTEREXAMPLE
        return {**data, "status": DeclarationStatus.REFUTED, "evidence": evidence}

    @pydantic.model_validator(mode="before")
    @classmethod
    def _unreadable_priority_as_none(cls, data: Any) -> Any:
        """A priority or reason this version can't read, such as a number, as no priority, so that the declaration, and
        every listing of it, still reads."""
        if not isinstance(data, dict):
            return data
        priority, reason = data.get("priority"), data.get("priority_reason")
        if isinstance(priority, str | None) and isinstance(reason, str | None):
            return data
        logger.debug(f"Reading an unreadable priority as none: {type(priority).__name__}, {type(reason).__name__}")
        return {**data, "priority": None, "priority_reason": None}

    @pydantic.model_validator(mode="after")
    def _refutation_has_evidence(self) -> "Declaration":
        if self.status == DeclarationStatus.REFUTED and self.evidence is None:
            raise ValueError("A refuted declaration requires evidence")
        return self

    @pydantic.field_validator("evidence")
    @classmethod
    def _known_evidence(
        cls, evidence: DeclarationEvidence | None, info: pydantic.ValidationInfo
    ) -> DeclarationEvidence | None:
        if evidence == DeclarationEvidence.UNKNOWN and info.context is not _API_RESPONSE:
            raise ValueError("Evidence must be COUNTEREXAMPLE, NEGATION_PROVED or BOTH")
        return evidence

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def declaration_type_name(self) -> str:
        """``declaration_type``'s name: ``PROPERTY``, ``DEFINITION`` or ``UNKNOWN``."""
        return self.declaration_type.name

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def source_name(self) -> str:
        """``source``'s name: ``AGENT`` for one Aristotle proposed, ``USER`` for one you asked for, or ``UNKNOWN``."""
        return self.source.name

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def status_name(self) -> str:
        """``status``'s name, such as ``PROVED``; ``UNKNOWN`` for one this version doesn't know."""
        return self.status.name

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def failure_reason_name(self) -> str | None:
        """``failure_reason``'s name, such as ``OUT_OF_BUDGET``; null when it is."""
        return None if self.failure_reason is None else self.failure_reason.name

    @pydantic.field_validator("description")
    @classmethod
    def _decode_description(cls, description: str | None) -> str | None:
        """Decode HTML entities in the description; ``lean_code`` is left as it arrived."""
        return None if description is None else decode_html_entities(description)

    @pydantic.field_validator("artifact_paths", mode="before")
    @classmethod
    def _no_artifacts_for_null(cls, value: Any) -> Any:
        """A null list of artifacts as an empty one."""
        return [] if value is None else value

    @pydantic.field_validator("coverage", mode="wrap")
    @classmethod
    def _unreadable_coverage_as_none(
        cls, value: Any, handler: pydantic.ValidatorFunctionWrapHandler
    ) -> DeclarationCoverage | None:
        """A coverage this version can't read as none, so that the declaration, and every listing of it, still reads."""
        try:
            return handler(value)
        except pydantic.ValidationError as e:
            logger.debug(f"Reading an unreadable coverage as none: {e}")
            return None

    @classmethod
    async def list_for_project(
        cls,
        project_id: str,
        declaration_type: DeclarationType | None = None,
        limit: int = 30,
        pagination_key: str | None = None,
    ) -> tuple[list["Declaration"], str | None]:
        """List a project's declarations, most recently updated first.

        Args:
            project_id: The project to list declarations for.
            declaration_type: If given, only return declarations of this type.
            limit: Maximum number of declarations to return. Must be between 1 and 100.
            pagination_key: Key to start from when paginating.

        Returns:
            Tuple of the declarations and the new pagination key.
        """
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError(f"Limit must be between 1 and {MAX_PAGE_SIZE}")
        project_uuid = _project_uuid(project_id)
        async with api_request.AristotleRequestClient() as client:
            return await cls._list_page(client, project_uuid, declaration_type, limit, pagination_key)

    @classmethod
    async def list_all_for_project(
        cls,
        project_id: str,
        declaration_type: DeclarationType | None = None,
    ) -> list["Declaration"]:
        """Page through and return every declaration for a project, over one connection, a page at most every 0.5 s."""
        project_uuid = _project_uuid(project_id)
        all_declarations: list[Declaration] = []
        pagination_key: str | None = None
        async with api_request.AristotleRequestClient() as client:
            started: float | None = None
            while True:
                if started is not None:
                    await asyncio.sleep(max(0.0, started + _PAGE_INTERVAL - time.monotonic()))
                started = time.monotonic()
                page, pagination_key = await cls._list_page(
                    client, project_uuid, declaration_type, MAX_PAGE_SIZE, pagination_key
                )
                all_declarations.extend(page)
                if pagination_key is None:
                    return all_declarations

    @classmethod
    async def _list_page(
        cls,
        client: api_request.AristotleRequestClient,
        project_uuid: uuid.UUID,
        declaration_type: DeclarationType | None,
        limit: int,
        pagination_key: str | None,
    ) -> tuple[list["Declaration"], str | None]:
        """One page of the project's declarations, and the key of the next, over an open client."""
        params: dict[str, Any] = {"limit": limit, "pagination_key": pagination_key}
        if declaration_type is not None:
            params["declaration_type"] = declaration_type.value

        def read(response: httpx.Response) -> tuple[list["Declaration"], str | None]:
            page = _DeclarationPage.model_validate(response.json())
            declarations: list[Declaration] = [
                cls.model_validate(data, context=_API_RESPONSE) for data in page.declarations
            ]
            return declarations, page.pagination_key

        return await client.get(f"/project/{project_uuid}/declarations", params=params, read=read)


class _DeclarationPage(pydantic.BaseModel):
    declarations: list[dict[str, Any]]
    pagination_key: str | None = None


def _project_uuid(project_id: str) -> uuid.UUID:
    """The project id as a UUID; anything else is reported as not found, without a request."""
    try:
        return uuid.UUID(project_id)
    except ValueError:
        raise api_request.AristotleAPIError(f"Project {project_id!r} not found", status_code=404) from None
