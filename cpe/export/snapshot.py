"""Write retained result snapshots without rerunning a search or widening disclosure."""

from __future__ import annotations

import csv
import json
import math
import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any, Literal

from cpe.export.csv_out import excel_safe
from cpe.export.deferred import DEFERRED_RECORD_TYPES
from cpe.export.safe import (
    PreparedInputs,
    check_input_collisions,
    check_outputs,
    check_prefix,
    prepare_input_collisions,
    staged,
)
from cpe.gui.search_session import sorted_rows
from cpe.gui.sort_scope import SORTS
from cpe.local.paths import is_directory_link, is_within, resolve_path

MCP_COLUMNS = (
    "id",
    "text_id",
    "title",
    "link",
    "group",
    "kind",
    "before",
    "segment",
    "after",
    "a",
    "b",
    "reasons",
    "record",
    "core_result_id",
    "matched_field",
    "positions",
    "citation",
    "evidence_scope",
    "group_semantics",
    "text_views",
    "text_withheld",
    "record_withheld",
)
GUI_COLUMNS = (
    "panel_id",
    "source_id",
    "snapshot_id",
    "era",
    "pattern_id",
    "pattern",
    "slots",
    "itkc_result_id",
    "warnings",
    *MCP_COLUMNS,
)


def output_paths(
    target: Path, *, profile: str = "gui", format: str = "csv"
) -> tuple[Path, ...]:
    """The GUI target is an exact filename; MCP retains its prefix convention."""
    check_prefix(target)
    if profile == "mcp":
        return tuple(
            target.with_name(target.name + suffix)
            for suffix in (".csv", ".jsonl", ".run.json")
        )
    if profile != "gui" or format not in {"csv", "jsonl"}:
        raise ValueError("invalid snapshot export profile or format")
    return target, target.with_name(target.name + ".meta.json")


def _check_paths(
    paths: Sequence[Path],
    protected: Iterable[Path] | PreparedInputs,
    root: Path | None,
) -> PreparedInputs:
    resolved_root = resolve_path(root) if root is not None else None
    checked_links: set[Path] = set()
    for path in paths:
        # Resolve only after checking lexical entries: resolving first hides a
        # junction or dangling symlink that must not become an output grant.
        if ".." in path.parts:
            raise OSError("snapshot output contains a parent reference")
        abs_path = Path(os.path.abspath(path))
        for part in (abs_path, *abs_path.parents):
            if part in checked_links:
                break
            checked_links.add(part)
            if is_directory_link(part):
                raise OSError("snapshot output traverses a directory link")
        if resolved_root is not None and not is_within(resolved_root, path):
            raise OSError("snapshot output is outside the selected root")
    prepared = prepare_input_collisions(protected)
    check_input_collisions(paths, prepared)
    return prepared


_JSON_ENCODE = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
_CSV_CACHE_MAX = 256


def _write_csv(
    stream: IO[str], rows: Iterable[dict[str, Any]], columns: Sequence[str]
) -> None:
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(columns)
    encode = _JSON_ENCODE
    # Per-call identity cache keeps shared metadata dicts/lists (text_views,
    # group_semantics, warnings) from being re-encoded on every row while
    # holding strong references so object ids cannot be recycled mid-call.
    cache: dict[int, tuple[Any, str]] = {}
    for row in rows:
        out: list[str] = []
        for key in columns:
            value = row.get(key, "")
            if isinstance(value, str):
                out.append(excel_safe(value))
            elif value is None:
                out.append("null")
            elif isinstance(value, bool):
                out.append("true" if value else "false")
            elif isinstance(value, int) or (
                isinstance(value, float) and math.isfinite(value)
            ):
                out.append(excel_safe(str(value)))
            else:
                obj_id = id(value)
                cached = cache.get(obj_id)
                if cached is not None and cached[0] is value:
                    out.append(cached[1])
                else:
                    encoded = excel_safe(encode(value))
                    # A canonical record belongs to just one row and may
                    # contain an entire expanded list of open-slot ends.
                    if key != "record" and len(cache) < _CSV_CACHE_MAX:
                        cache[obj_id] = (value, encoded)
                    out.append(encoded)
        writer.writerow(out)


def _write_jsonl(
    stream: IO[str],
    rows: Sequence[dict[str, Any]],
    *,
    schema: str,
    source: Any = None,
) -> None:
    encode = _JSON_ENCODE
    for row in rows:
        record: dict[str, Any] = {"schema": schema}
        if source is not None:
            record["source"] = source
        record["result"] = row
        stream.write(encode(record) + "\n")


def _mcp_rows(
    rows: Iterable[dict[str, Any]], stream: IO[str], source: Any
) -> Iterator[dict[str, Any]]:
    """Feed both staged outputs from the same single-row materialization."""
    for row in rows:
        record = row.get("record")
        if isinstance(record, DEFERRED_RECORD_TYPES):
            row = {**row, "record": record.materialize()}
        _write_jsonl(stream, (row,), schema="cpe.mcp.snapshot-row/1", source=source)
        yield row


def _tagged_gui_row(
    row: dict[str, Any],
    group: str,
    panel_id: str,
    source_id: str,
    snapshot_id: str,
    default_warnings: Any,
) -> dict[str, Any]:
    item = dict(row)
    item["group"] = group
    item.update(
        panel_id=panel_id,
        source_id=source_id,
        snapshot_id=snapshot_id,
    )
    if "result_id" in row:
        item["itkc_result_id"] = row["result_id"]
    item.setdefault("warnings", default_warnings)
    return item


def _gui_payload(
    snapshot: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    order = snapshot.get("sort", "source")
    if order not in SORTS:
        raise ValueError("invalid snapshot sort")
    panels = snapshot.get("panels", [snapshot])
    if not isinstance(panels, (list, tuple)):
        raise ValueError("snapshot panels must be a sequence")
    rows: list[dict[str, Any]] = []
    metadata = {
        key: value
        for key, value in snapshot.items()
        if key not in {"rows", "likely", "less", "panels"}
    }
    panel_metadata = []
    for panel in panels:
        if not isinstance(panel, Mapping) or ("error" in panel and "rows" not in panel):
            raise ValueError("invalid snapshot panel")
        source = panel.get("source", {})
        source_id = panel.get(
            "source_id", source.get("name", "") if isinstance(source, dict) else ""
        )
        panel_id = panel.get("panel_id", source_id)
        snapshot_id = panel.get("snapshot_id", panel.get("id", ""))
        default_warnings = panel.get("warnings", [])
        raw_rows = panel.get("rows")
        tagged: list[dict[str, Any]] = []
        seen_less = False
        already_grouped = True
        if raw_rows is None:
            for group in ("likely", "less"):
                group_rows = panel.get(group, [])
                if not isinstance(group_rows, (list, tuple)) or not all(
                    isinstance(row, dict) for row in group_rows
                ):
                    raise ValueError("snapshot rows must be objects")
                for row in group_rows:
                    tagged.append(
                        _tagged_gui_row(
                            row,
                            group,
                            panel_id,
                            source_id,
                            snapshot_id,
                            default_warnings,
                        )
                    )
        else:
            if not isinstance(raw_rows, (list, tuple)) or not all(
                isinstance(row, dict) for row in raw_rows
            ):
                raise ValueError("snapshot rows must be objects")
            for row in raw_rows:
                group = row.get("group", "likely")
                if group not in {"likely", "less"}:
                    raise ValueError("invalid snapshot group")
                if group == "less":
                    seen_less = True
                elif seen_less:
                    already_grouped = False
                tagged.append(
                    _tagged_gui_row(
                        row, group, panel_id, source_id, snapshot_id, default_warnings
                    )
                )
        # Preserve the two display groups and stable source order within ties.
        # Panels returned by ResultSnapshotStore.get(id, sort) carry sort == order
        # and are already grouped and sorted.
        panel_order = panel.get("sort", order)
        if panel_order not in SORTS:
            raise ValueError("invalid snapshot sort")
        if (
            raw_rows is not None
            and panel.get("sort") == panel_order
            and already_grouped
        ):
            rows.extend(tagged)
        else:
            for group in ("likely", "less"):
                rows.extend(
                    sorted_rows(
                        [row for row in tagged if row["group"] == group],
                        panel_order,
                    )
                )
        panel_meta = {
            key: value
            for key, value in panel.items()
            if key not in {"rows", "likely", "less"}
        }
        panel_meta["sort"] = panel_order
        panel_metadata.append(panel_meta)
    metadata.update(
        schema="cpe.gui.snapshot/1",
        panels=panel_metadata,
        sort=order,
        row_count=len(rows),
    )
    return rows, metadata


def write(
    snapshot: Mapping[str, Any],
    target: Path,
    *,
    profile: Literal["mcp", "gui"] = "gui",
    format: Literal["csv", "jsonl"] = "csv",
    force: bool = False,
    protected: Sequence[Path] = (),
    root: Path | None = None,
) -> dict[str, Any]:
    """Write an already-projected snapshot; callers retain authority over disclosure."""
    paths = output_paths(target, profile=profile, format=format)
    prepared = _check_paths(paths, protected, root)
    check_outputs(paths, force=force)
    if profile == "mcp":
        rows = snapshot["rows"]
        metadata = {key: value for key, value in snapshot.items() if key != "rows"}
        metadata.update(schema="cpe.mcp.snapshot/1", row_count=len(rows))
    else:
        rows, metadata = _gui_payload(snapshot)
    with staged(paths, force=force) as temporary:
        _check_paths(paths, prepared, root)
        if profile == "mcp":
            csv_path, jsonl_path, meta_path = temporary
            with (
                csv_path.open("w", encoding="utf-8-sig", newline="") as csv_stream,
                jsonl_path.open("w", encoding="utf-8", newline="") as jsonl_stream,
            ):
                _write_csv(
                    csv_stream,
                    _mcp_rows(rows, jsonl_stream, snapshot["source"]),
                    MCP_COLUMNS,
                )
        else:
            path, meta_path = temporary
            encoding = "utf-8-sig" if format == "csv" else "utf-8"
            with path.open("w", encoding=encoding, newline="") as stream:
                if format == "csv":
                    _write_csv(stream, rows, GUI_COLUMNS)
                else:
                    _write_jsonl(stream, rows, schema="cpe.gui.snapshot-row/1")
        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="",
        )
    return {
        "files": [str(path) for path in paths],
        "rows": len(rows),
        "schema": metadata["schema"],
    }
