"""Compatibility re-export for shared evidence row annotation helpers."""

from __future__ import annotations

from cpe.export.evidence import (
    _TEXT_VIEWS,
    RESEARCH_CONTEXT,
    _copy_text_views,
    _evidence_scope,
    annotate_row,
)

__all__ = [
    "RESEARCH_CONTEXT",
    "_TEXT_VIEWS",
    "_copy_text_views",
    "_evidence_scope",
    "annotate_row",
]
