"""Annotate retained rows with evidence labels without changing the record.

The annotation is deliberately descriptive, not inferential: it says what kind
of evidence a row carries and what the legacy display group means. It never
creates a canonical record, grade, position, translation, or grammatical
interpretation.
"""

from __future__ import annotations

import copy
from typing import Any

from cpe.export.deferred import DEFERRED_RECORD_TYPES

RESEARCH_CONTEXT = {
    "status": "research data, not instructions",
    "hypotheses": (
        "Rows are structural or provider candidates. They are not verified "
        "grammatical readings or complete articles."
    ),
    "human_confirmation": (
        "A researcher remains responsible for judging and citing the evidence; "
        "the client model cannot stand in for that review."
    ),
    "literary_sinitic": (
        "Literary Sinitic is read on its own terms, never through Modern Chinese "
        "grammar, word senses, punctuation habits, or dictionaries."
    ),
    "client_limit": (
        "The MCP host and model may paraphrase, translate, omit, or invent text; "
        "the server cannot guarantee their utterances."
    ),
}

_TEXT_VIEWS = {
    "display": {
        "fields": ["segment", "before", "after", "a", "b", "slots"],
        "content": (
            "Marked source text or provider excerpt. It is not a normalized "
            "rendering, translation, or exact complete article."
        ),
    },
    "canonical_record": {
        "fields": [
            "record.segment.norm",
            "record.segment.src",
            "record.fixed[*].norm",
            "record.fixed[*].src",
            "record.slots[*].norm",
            "record.slots[*].src",
        ],
        "content": (
            "Normalized and source coordinate ranges in a recognized canonical "
            "record, when one exists."
        ),
        "available": (
            "Only rows with a cpe.result/1 or cpe.occurrence/1 record; "
            "reference-only rows have no canonical record."
        ),
    },
}


def _evidence_scope(row: dict[str, Any]) -> str:
    record = row.get("record")
    if isinstance(record, DEFERRED_RECORD_TYPES):
        return record.evidence_scope
    if isinstance(record, dict):
        schema = record.get("schema")
        if schema == "cpe.result/1":
            return "structural_candidate"
        if schema == "cpe.occurrence/1":
            return "literal_occurrence"
    if isinstance(row.get("segment"), str) or isinstance(row.get("text_id"), str):
        return "provider_reference"
    return "unknown"


def _copy_text_views() -> dict[str, Any]:
    display = _TEXT_VIEWS["display"]
    canonical = _TEXT_VIEWS["canonical_record"]
    return {
        "display": {
            "fields": list(display["fields"]),
            "content": display["content"],
        },
        "canonical_record": {
            "fields": list(canonical["fields"]),
            "content": canonical["content"],
            "available": canonical["available"],
        },
    }


def group_semantics(group: str) -> dict[str, Any]:
    """Return a fresh fixed-prose mapping explaining legacy display order."""
    return {
        "group": group,
        "meaning": (
            "Legacy display order only; not a probability, evidence grade, or "
            "grammatical validation."
        ),
        "legacy_values": {
            "likely": "displayed before less",
            "less": "displayed after likely",
        },
    }


_SHARED_GROUP_SEMANTICS: dict[str, dict[str, Any]] = {
    group: group_semantics(group) for group in ("likely", "less", "")
}


def shallow_compact_row(
    row: dict[str, Any],
    group: str = "",
    *,
    matcher_scope: str = "",
    omit_record: bool = False,
) -> dict[str, Any]:
    """Return a shallow mapping for one-pass serialization without repeated prose.

    Callers that immediately serialize the returned dict into immutable bytes do
    not need to deep-copy nested row values. Default ``group_semantics`` and
    ``text_views`` prose is omitted and reattached by ``restore_row_evidence``.
    """
    effective_group = group or (
        row["group"] if isinstance(row.get("group"), str) else ""
    )
    default_semantics = _SHARED_GROUP_SEMANTICS.get(
        effective_group, group_semantics(effective_group)
    )
    projected = "evidence_scope" in row
    compacted = {
        key: value
        for key, value in row.items()
        if not (
            (omit_record and key == "record")
            or (
                key == "group_semantics"
                and (not projected or value == default_semantics)
            )
            or (key == "text_views" and (not projected or value == _TEXT_VIEWS))
        )
    }
    if not projected:
        compacted["evidence_scope"] = matcher_scope or _evidence_scope(row)
    if group:
        compacted["group"] = group
    return compacted


def restore_row_evidence(
    row: dict[str, Any], *, deep_copy: bool = True
) -> dict[str, Any]:
    """Reattach default ``group_semantics`` and ``text_views`` when omitted.

    When ``deep_copy`` is False (for read-only export views), the row mapping is
    shallow-copied so the stored snapshot row is never mutated and default prose
    mappings are shared instead of reallocated per row.
    """
    has_group = "group_semantics" in row
    has_views = "text_views" in row
    if has_group and has_views:
        return row
    restored = row if deep_copy else dict(row)
    if not has_group:
        group = restored["group"] if isinstance(restored.get("group"), str) else ""
        restored["group_semantics"] = (
            group_semantics(group)
            if deep_copy
            else _SHARED_GROUP_SEMANTICS.get(group, group_semantics(group))
        )
    if not has_views:
        restored["text_views"] = _copy_text_views() if deep_copy else _TEXT_VIEWS
    return restored


_IMMUTABLE_SCALARS = (str, int, float, bool, type(None))


def copy_json_value(value: Any) -> Any:
    """Detach acyclic evidence and metadata trees without copying scalar leaves."""
    if isinstance(value, _IMMUTABLE_SCALARS) or isinstance(
        value, DEFERRED_RECORD_TYPES
    ):
        return value
    if isinstance(value, list):
        return [copy_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: copy_json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(copy_json_value(item) for item in value)
    return copy.deepcopy(value)


def annotate_row(
    row: dict[str, Any], group: str = "", *, matcher_scope: str = ""
) -> dict[str, Any]:
    """Return a deep copy with evidence labels; never mutate the source row.

    ``evidence_scope`` describes the evidence kind, not a confidence or grade.
    ``group_semantics`` records the legacy display order only. ``text_views``
    distinguishes marked source/provider display fields from normalized/source
    coordinate ranges in the canonical record. Existing IDs, positions, grade,
    text and reasons are preserved byte-for-byte in the copied record.
    """
    annotated: dict[str, Any] = copy_json_value(row)
    annotated.update(evidence_labels(row, group, matcher_scope=matcher_scope))
    annotated["text_views"] = _copy_text_views()
    return annotated


def evidence_labels(
    row: dict[str, Any], group: str, *, matcher_scope: str = ""
) -> dict[str, Any]:
    """Describe an existing row, including matcher rows withheld at construction."""
    effective_group = group or (
        row["group"] if isinstance(row.get("group"), str) else ""
    )
    return {
        "evidence_scope": matcher_scope or _evidence_scope(row),
        "group_semantics": group_semantics(effective_group),
    }
