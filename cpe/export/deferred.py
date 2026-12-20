"""Immutable, compact handles for canonical JSONL records materialized on demand."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from cpe.export import jsonl, record_size
from cpe.match.result import Result

HitDetail = tuple[
    str,
    int,
    int,
    int,
    int,
    bool,
    bool,
    tuple[tuple[int, int], ...],
    tuple[tuple[int, int, int], ...],
    tuple[tuple[int, int, int], ...],
]


@dataclass(frozen=True, slots=True)
class DeferredResultRecord:
    """Deferred canonical ``cpe.result/1`` handle backed by an immutable Result."""

    result: Result
    result_id: str | None = None

    @property
    def schema(self) -> str:
        return jsonl.SCHEMA

    @property
    def evidence_scope(self) -> str:
        return "structural_candidate"

    def current_result_id(self) -> str:
        return self.result.result_id if self.result_id is None else self.result_id

    def with_result_id(self, new_id: str) -> DeferredResultRecord:
        return DeferredResultRecord(self.result, result_id=new_id)

    def context_record(self) -> dict[str, Any]:
        return {
            "text_id": self.result.text_id,
            "segment": {
                "src": [self.result.segment_src.start, self.result.segment_src.end]
            },
        }

    def materialize(self) -> dict[str, Any]:
        record = jsonl.to_record(self.result)
        if self.result_id is not None:
            record["result_id"] = self.result_id
        return record

    def serialized_bytes(
        self, measure: record_size.StringSize = record_size.string_bytes
    ) -> int:
        return record_size.result_size(self.result, self.current_result_id(), measure)


@dataclass(frozen=True, slots=True)
class DeferredOccurrenceRecord:
    """Deferred canonical ``cpe.occurrence/1`` handle retaining no source document."""

    query: str
    text_id: str
    mode: str
    norm_start: int
    norm_end: int
    src_start: int
    src_end: int
    src_deleted: tuple[tuple[int, int], ...]
    boundary_start: str
    boundary_end: str
    evidence: str
    context_status: str
    editorial_boundaries: bool
    long_segment_warning: bool
    hit_src_spans: tuple[tuple[int, int], ...]
    hits_norm: tuple[tuple[int, int], ...] | None = None
    hit_text: str | None = None
    hits_detail: tuple[HitDetail, ...] | None = None
    result_id: str = ""

    @property
    def schema(self) -> str:
        return "cpe.occurrence/1"

    @property
    def evidence_scope(self) -> str:
        return "literal_occurrence"

    def current_result_id(self) -> str:
        return self.result_id

    def with_result_id(self, new_id: str) -> DeferredOccurrenceRecord:
        return replace(self, result_id=new_id)

    def context_record(self) -> dict[str, Any]:
        return {
            "text_id": self.text_id,
            "segment": {"src": [self.src_start, self.src_end]},
        }

    def materialize(self) -> dict[str, Any]:
        if self.hits_detail is None:
            assert self.hits_norm is not None and self.hit_text is not None
            hits = [
                {
                    "text": self.hit_text,
                    "norm": [start, end],
                    "src": [start, end],
                    "src_exact": [True, True],
                    "src_deleted": [],
                    "joined_notes": [],
                    "joined_annotations": [],
                }
                for start, end in self.hits_norm
            ]
        else:
            hits = [
                {
                    "text": text,
                    "norm": [ns, ne],
                    "src": [ss, se],
                    "src_exact": [ex_s, ex_e],
                    "src_deleted": [list(span) for span in deleted],
                    "joined_notes": [{"norm": q, "src": [s, e]} for q, s, e in notes],
                    "joined_annotations": [
                        {"norm": q, "src": [s, e]} for q, s, e in annos
                    ],
                }
                for (
                    text,
                    ns,
                    ne,
                    ss,
                    se,
                    ex_s,
                    ex_e,
                    deleted,
                    notes,
                    annos,
                ) in self.hits_detail
            ]
        return {
            "schema": "cpe.occurrence/1",
            "result_id": self.result_id,
            "kind": "occurrence",
            "query": self.query,
            "source": "local",
            "text_id": self.text_id,
            "mode": self.mode,
            "segment": {
                "norm": [self.norm_start, self.norm_end],
                "src": [self.src_start, self.src_end],
                "src_deleted": [list(span) for span in self.src_deleted],
                "boundary_start": self.boundary_start,
                "boundary_end": self.boundary_end,
            },
            "evidence": self.evidence,
            "context_status": self.context_status,
            "grade": "record_candidate",
            "editorial_boundaries": self.editorial_boundaries,
            "long_segment_warning": self.long_segment_warning,
            "hits": hits,
            "review_status": "unreviewed",
        }

    def serialized_bytes(
        self, measure: record_size.StringSize = record_size.string_bytes
    ) -> int:
        return record_size.occurrence_size(self, measure)


DeferredRecord = DeferredResultRecord | DeferredOccurrenceRecord
DEFERRED_RECORD_TYPES = (DeferredResultRecord, DeferredOccurrenceRecord)
