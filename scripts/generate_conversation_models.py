"""Regenerates src/aristotlelib/conversation_models.py from the Aristotle API's OpenAPI document.

    uv run python scripts/generate_conversation_models.py path/to/openapi.json

The models hold the fields in FIELDS.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

DATAMODEL_CODEGEN = "datamodel-code-generator==0.84.0"
OUTPUT = Path(__file__).parents[1] / "src/aristotlelib/conversation_models.py"
# The fields the SDK sends in each request and reads of each answer. A model holds no other field, and none of its
# fields that may be null is required. So a request sends only what the SDK sets, and a model reads the answer of a
# server that sends more, and of an older one that sends less: a field it leaves out reads as null where it may be.
# Each event's model is of one kind, and the SDK skips the other kinds.
FIELDS = {
    "CreateProjectRequest": "operation_id prompt upload_id enable_user_questions",
    "CreateUploadRequest": "size",
    "ProjectMessageRequest": "operation_id text upload_id",
    "ProjectAnswerRequest": "operation_id answer",
    "ProjectInterruptRequest": "operation_id",
    "Upload": "upload_id upload_url",
    "Project": "project_id title created_at archived_at status unresolved_reason blocked pause_reason "
    "out_of_credits_scope credit_check_in has_files visibility questions properties index",
    "ProjectSummary": "project_id title created_at archived_at status unresolved_reason blocked has_files visibility "
    "owner read_only can_archive",
    "APIProjectOwner": "display_name initials",
    "ProjectPage": "projects next_page_token",
    "ProjectCreditCheckIn": "credits_used",
    "ProjectQuestion": "question_id content suggestions response",
    "ProjectDatedQuestion": "question_id content suggestions response",
    "ProjectProperty": "property_id name lean_declaration_fully_qualified_name description source status "
    "unresolved_reason files refutation",
    "ProjectDatedProperty": "property_id name lean_declaration_fully_qualified_name description source status "
    "unresolved_reason files refutation finalized priority priority_reason",
    "ProjectPropertyPage": "properties next_page_token",
    "ProjectPropertyFile": "kind file anchor line_range",
    "ProjectFileLineRange": "start_line end_line",
    "ProjectFileRef": "path",
    "ProjectRefutation": "evidence message",
    "ProjectEventPage": "events next_after next_before",
    "ProjectMessageEvent": "index created_at kind role text",
    "ProjectStatusEvent": "index created_at kind status detail",
    "ProjectQuestionEvent": "index created_at kind question",
    "ProjectPropertyEvent": "index created_at kind property_id property change previous",
    "ProjectSubagentEvent": "index created_at kind status",
    "ProjectCreditCheckInEvent": "index created_at kind",
    "ProjectOutOfCreditsEvent": "index created_at kind scope",
}
# Fields of FIELDS that the API never sends as null but that a server may leave out: one it doesn't send yet, or one
# it may no longer send, such as a project's properties. Each reads as null where it is left out. The document must
# still list each one.
NOT_YET_SENT = {
    "Project": "properties visibility",
    "ProjectDatedProperty": "finalized",
    "ProjectSummary": "visibility owner read_only can_archive",
    "ProjectOutOfCreditsEvent": "scope",
}


def _without_list_bounds(node: Any) -> None:
    """Takes ``minItems`` and ``maxItems`` out of ``node``, a schema, and out of every schema in it."""
    if isinstance(node, dict):
        node.pop("minItems", None)
        node.pop("maxItems", None)
        for value in node.values():
            _without_list_bounds(value)
    elif isinstance(node, list):
        for value in node:
            _without_list_bounds(value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("openapi", type=Path, help="The API's OpenAPI document (JSON)")
    args = parser.parse_args()
    # The API adds values to its enums, and a read must not fail on one this version doesn't know, so each enum reads
    # as a plain string: its list of values is left out.
    spec: dict[str, Any] = json.loads(
        args.openapi.read_text(),
        object_hook=lambda node: {
            key: value for key, value in node.items() if key != "enum" or type(value) is not list
        },
    )
    schemas = spec["components"]["schemas"]
    for name, fields in FIELDS.items():
        schema = schemas[name]
        schema["properties"] = {field: schema["properties"][field] for field in fields.split()}
        unsent = NOT_YET_SENT.get(name, "").split()
        schema["required"] = [
            field
            for field in schema.get("required", [])
            if field in schema["properties"]
            and field not in unsent
            and {"type": "null"} not in schema["properties"][field].get("anyOf", [])
        ]
    # Each page's events stay raw, for the SDK to parse by kind.
    schemas["ProjectEventPage"]["properties"]["events"]["items"] = {"type": "object"}
    # And the schemas those refer to: each was an enum, and is now a plain string.
    names = set(FIELDS)
    referenced = json.dumps([schemas[name] for name in names])
    while new_names := set(re.findall(r"#/components/schemas/(\w+)", referenced)) - names:
        names |= new_names
        referenced = json.dumps([schemas[name] for name in new_names])
    if unlisted := sorted(name for name in names - set(FIELDS) if "properties" in schemas[name]):
        sys.exit(f"A field in FIELDS holds {', '.join(unlisted)}, and FIELDS lists no fields for it.")
    # An answer's list can come with more items, or fewer, than the document allows today, as when the API adds a kind,
    # and a read must not fail on one, so a list in what the SDK reads has no bounds. A request keeps its bounds.
    for name in names:
        if not name.endswith("Request"):
            _without_list_bounds(schemas[name])
    # The API's times are in UTC, and a project's come without a zone, which UTCDatetime reads as UTC.
    times = {}
    for name in names:
        for field_name, field in schemas[name].get("properties", {}).items():
            if '"date-time"' in json.dumps(field):
                times[f"{name}.{field_name}"] = "aristotlelib.date_utils.UTCDatetime"
            # A titled field becomes a stray RootModel.
            field.pop("title", None)
    subset_spec = {
        "openapi": spec["openapi"],
        "info": spec["info"],
        "paths": {},
        "components": {"schemas": {name: schemas[name] for name in sorted(names)}},
    }
    with tempfile.TemporaryDirectory() as directory:
        subset = Path(directory) / "openapi.json"
        subset.write_text(json.dumps(subset_spec))
        # The preset merges models with the same fields into one, and the SDK names each model. Only configuration in
        # pyproject.toml overrides the preset's model reuse.
        (Path(directory) / "pyproject.toml").write_text(
            '[tool.datamodel-codegen]\npreset = "practical-py310-20260909"\nreuse-model = false\n'
        )
        subprocess.run(
            [
                "uvx",
                "--from",
                DATAMODEL_CODEGEN,
                "datamodel-codegen",
                "--input",
                subset,
                "--input-file-type",
                "openapi",
                "--output",
                OUTPUT,
                "--output-model-type",
                "pydantic_v2.BaseModel",
                "--collapse-root-models",
                "--disable-future-imports",
                "--disable-timestamp",
                "--use-one-literal-as-default",
                "--type-overrides",
                json.dumps(times),
                "--custom-file-header",
                f'"""Generated by scripts/generate_conversation_models.py with {DATAMODEL_CODEGEN}. Do not edit."""',
            ],
            check=True,
            cwd=directory,
        )
    subprocess.run([sys.executable, "-m", "ruff", "format", OUTPUT], check=True)
    subprocess.run([sys.executable, "-m", "ruff", "check", "--fix", OUTPUT], check=True)


if __name__ == "__main__":
    main()
