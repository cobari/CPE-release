"""Compare the characters of search results and client texts, as the desktop does."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from cpe.export import collation
from cpe.export.safe import check_input_collisions, check_outputs, check_prefix
from cpe.gui import compare
from cpe.gui.app import MAX_VARIANT_TABLE_BYTES
from cpe.gui.compare_worker import AlignmentWorkerError, ComparisonCancelled
from cpe.mcp.policy import PolicyError
from cpe.mcp.service import SearchService
from cpe.mcp.workspace import Workspace, _export_error
from cpe.normalize.options import NormalizationError, VariantTable, load_variant_table

EXCERPT_NOTE = (
    "A search result supplies only the passage it shows, which the provider may "
    "have cut. Compare the same passage in every text before reading a difference "
    "as a variant. This alignment does not establish an edition or a reading."
)
_WAIT_SECONDS = 0.1
# One comparison at a time: each may start compare_worker.MAX_WORKERS processes.
_turn = threading.Lock()


class Witness(BaseModel):
    """One text to compare: a row of a retained search, or text of your own."""

    model_config = ConfigDict(extra="forbid")

    search_id: str = ""
    row_id: str = ""
    text: str = ""


@dataclass(frozen=True)
class _Resolved:
    text: str
    # The source, title and link of a search result; None for client text.
    origin: dict[str, str] | None
    reference: dict[str, Any]


def _resolve(
    workspace: Workspace, service: SearchService, witness: Witness
) -> _Resolved | dict[str, Any]:
    by_row = bool(witness.search_id and witness.row_id)
    if (
        by_row == bool(witness.text)
        or bool(witness.search_id) != by_row
        or bool(witness.row_id) != by_row
    ):
        return {"error": "bad_request"}
    if not by_row:
        return _Resolved(witness.text, None, {"origin": "client_text"})
    selected = service.select_row(witness.search_id, witness.row_id)
    if "error" in selected:
        return selected
    source_id = selected["source_id"]
    policy = workspace.disclosure
    # Refuse before aligning. Differences against a known text would otherwise
    # spell out the characters the host withholds.
    if policy is not None and not policy.allows(source_id):
        return {
            "error": "source_text_disabled",
            "disclosure": policy.describe(source_id),
        }
    row = selected["row"]
    text = compare.displayed_passage(row)
    if text is None:
        return {"error": "witness_text_missing", "source_id": source_id}
    title = str(row.get("title") or row.get("text_id") or "")
    link = str(row.get("link") or "")
    return _Resolved(
        text,
        {"source": source_id, "title": title, "link": link, "state": "result"},
        {
            "origin": "search_result",
            "search_id": witness.search_id,
            "row_id": witness.row_id,
            "source_id": source_id,
            "text_id": str(row.get("text_id") or ""),
            "title": title,
            "link": link,
        },
    )


def _variants(workspace: Workspace, path: str) -> VariantTable | None:
    """The named table, or the one of the active normalization settings."""
    if not path:
        return workspace.settings.normalization.variants
    checked = workspace.policy.check(path)
    if not checked.is_file() or checked.stat().st_size > MAX_VARIANT_TABLE_BYTES:
        raise NormalizationError("Invalid variant table file or size")
    return load_variant_table(checked)


@dataclass(frozen=True)
class _Compared:
    witnesses: list[_Resolved]
    result: dict[str, Any]


def _compare(
    workspace: Workspace,
    service: SearchService,
    witnesses: Sequence[Witness],
    *,
    ignore_punctuation: bool,
    group_variants: bool,
    variant_table: str,
    cancel: threading.Event,
) -> _Compared | dict[str, Any]:
    if not (
        compare.MIN_COMPARE_CANDIDATES
        <= len(witnesses)
        <= compare.MAX_COMPARE_CANDIDATES
    ):
        return {"error": "bad_request"}
    resolved: list[_Resolved] = []
    for index, witness in enumerate(witnesses):
        item = _resolve(workspace, service, witness)
        if isinstance(item, dict):
            return {**item, "index": index}
        resolved.append(item)
    try:
        variants = _variants(workspace, variant_table)
    except PolicyError as error:
        return {"error": error.code}
    except (OSError, NormalizationError):
        return {"error": "bad_variant_table"}
    if group_variants and variants is None:
        return {"error": "variant_table_required"}
    try:
        while not _turn.acquire(timeout=_WAIT_SECONDS):
            if cancel.is_set():
                raise ComparisonCancelled
        try:
            result = compare.compare_texts_against_base(
                resolved[0].text,
                [item.text for item in resolved[1:]],
                ignore_punctuation=ignore_punctuation,
                variants=variants,
                group_variants=group_variants,
                cancel=cancel,
            )
        finally:
            _turn.release()
    except ComparisonCancelled:
        return {"error": "comparison_cancelled"}
    except AlignmentWorkerError:
        return {"error": "comparison_failed"}
    if not result["available"]:
        return {
            "error": result.get("error", "witness_text_missing"),
            **({"max_chars": result["max_chars"]} if "max_chars" in result else {}),
        }
    return _Compared(resolved, result)


def compare_texts(
    workspace: Workspace,
    service: SearchService,
    witnesses: Sequence[Witness],
    *,
    ignore_punctuation: bool = False,
    group_variants: bool = False,
    variant_table: str = "",
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Every place where a witness differs from the first text.

    The full texts are not repeated: the client sent them or can page to them,
    and four long texts would not fit one response.
    """
    compared = _compare(
        workspace,
        service,
        witnesses,
        ignore_punctuation=ignore_punctuation,
        group_variants=group_variants,
        variant_table=variant_table,
        cancel=cancel or threading.Event(),
    )
    if isinstance(compared, dict):
        return compared
    result = compared.result
    records = []
    for index, item in enumerate(compared.witnesses):
        record = {
            "index": index,
            "role": "witness" if index else "base",
            "characters": len(item.text),
            **item.reference,
        }
        if index:
            counted = result["witnesses"][index - 1]
            record.update(
                (key, counted[key])
                for key in ("counts", "identical", "substantively_identical")
            )
        records.append(record)
    answer: dict[str, Any] = {
        "witnesses": records,
        **{
            key: result[key]
            for key in (
                "sites",
                "total_sites",
                "sites_truncated",
                "summary",
                "identical",
                "substantively_identical",
                "ignore_punctuation",
                "group_variants",
                "variant_table",
            )
        },
        "note": EXCERPT_NOTE,
    }
    scopes = dict.fromkeys(
        item.origin["source"] for item in compared.witnesses if item.origin
    )
    if workspace.disclosure is not None and scopes:
        answer["disclosures"] = [
            workspace.disclosure.describe(scope) for scope in scopes
        ]
    return answer


def export_comparison(
    workspace: Workspace,
    service: SearchService,
    witnesses: Sequence[Witness],
    output_prefix: str,
    fmt: str,
    *,
    ignore_punctuation: bool = False,
    group_variants: bool = False,
    variant_table: str = "",
    force: bool = False,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Write the desktop's comparison table below a host write root."""
    written: tuple[Path, ...] = ()
    cancel = cancel or threading.Event()

    def protected_inputs() -> list[Path]:
        paths = workspace._protected_inputs(written)
        if variant_table:
            paths.append(workspace.policy.check(variant_table))
        return paths

    try:
        prefix = workspace.policy.check(output_prefix, write=True)
        check_prefix(prefix)
        target = workspace.policy.check(
            prefix.with_name(f"{prefix.name}.{fmt}"), write=True
        )
        written = (target,)
        # write_collation repeats both checks, but only after the comparison.
        check_input_collisions([target], protected_inputs())
        check_outputs([target], force=force)
        compared = _compare(
            workspace,
            service,
            witnesses,
            ignore_punctuation=ignore_punctuation,
            group_variants=group_variants,
            variant_table=variant_table,
            cancel=cancel,
        )
        if isinstance(compared, dict):
            return compared
        # The request that started this thread may be gone. A client that
        # cancelled must not find a new or replaced file afterwards.
        if cancel.is_set():
            return {"error": "comparison_cancelled"}
        answer = collation.write_collation(
            target,
            fmt=fmt,
            witnesses=collation.witnesses_from_pasted(
                [item.text for item in compared.witnesses],
                compared.result,
                [item.origin for item in compared.witnesses],
            ),
            comparison=compared.result,
            mode="pasted",
            force=force,
            protected_paths=protected_inputs(),
        )
        content = target.read_bytes()
    except PolicyError as error:
        return {"error": error.code}
    except OSError as error:
        return {"error": _export_error(error, written, force=force)}
    return {
        "files": [
            {
                "path": str(target),
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        ],
        "format": fmt,
        "sites": answer["sites"],
        "total_sites": compared.result["total_sites"],
        "sites_truncated": answer["sites_truncated"],
    }
