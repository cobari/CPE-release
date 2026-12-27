"""Write retained result snapshots without rerunning a search or widening disclosure."""

from __future__ import annotations

import csv
import json
import math
import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any, Literal

from cpe.export.csv_out import _EXCEL_GUARD_CHARS, excel_safe
from cpe.export.deferred import DEFERRED_RECORD_TYPES, RawJsonRecord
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
from cpe.version import export_stamp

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
    *,
    linked_parents: bool = False,
) -> PreparedInputs:
    resolved_root = resolve_path(root) if root is not None else None
    checked_links: set[Path] = set()
    for path in paths:
        # Resolve only after checking lexical entries: resolving first hides a
        # junction or dangling symlink that must not become an output grant.
        if ".." in path.parts:
            raise OSError("snapshot output contains a parent reference")
        abs_path = Path(os.path.abspath(path))
        parents = () if linked_parents else tuple(abs_path.parents)
        for part in (abs_path, *parents):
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
_CSV_ID_CACHE_MAX = 32
_CSV_KEY_MAX_DEPTH = 4
_CSV_KEY_MAX_ITEMS = 32


def _csv_cache_key(value: Any, *, _depth: int = 0) -> Any | None:
    """Build a type- and order-preserving key for small JSON values."""
    if _depth > _CSV_KEY_MAX_DEPTH:
        return None
    if value is None:
        return ("N",)
    value_type = type(value)
    if value_type is bool:
        return ("B", value)
    if value_type is int:
        return ("I", value)
    if value_type is str:
        return ("S", value)
    if value_type is float:
        return ("F", repr(value)) if math.isfinite(value) else None
    if value_type is list or value_type is tuple:
        if len(value) > _CSV_KEY_MAX_ITEMS:
            return None
        items = []
        next_depth = _depth + 1
        for item in value:
            key = _csv_cache_key(item, _depth=next_depth)
            if key is None:
                return None
            items.append(key)
        return ("L", tuple(items))
    if value_type is dict:
        if len(value) > _CSV_KEY_MAX_ITEMS:
            return None
        pairs = []
        next_depth = _depth + 1
        for k, v in value.items():
            if type(k) is not str:
                return None
            v_key = _csv_cache_key(v, _depth=next_depth)
            if v_key is None:
                return None
            pairs.append((k, v_key))
        return ("D", tuple(pairs))
    return None


_RAW_RECORD_SENTINEL = "__CPE_RAW_RECORD_SENTINEL_7F3A9C__"
_RAW_RECORD_SENTINEL_JSON = f'"{_RAW_RECORD_SENTINEL}"'
_RAW_RECORD_SENTINEL_LEN = len(_RAW_RECORD_SENTINEL_JSON)


def _guard_cell(value: str, guard_chars: frozenset[str]) -> str:
    if not value or value[0] not in guard_chars:
        return value
    return excel_safe(value)


def _write_csv(
    stream: IO[str], rows: Iterable[dict[str, Any]], columns: Sequence[str]
) -> None:
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL, lineterminator="\n")
    writer.writerow(columns)
    encode = _JSON_ENCODE
    guard_chars = _EXCEL_GUARD_CHARS
    # Per-column identity caches hit shared metadata objects (text_views,
    # group_semantics, warnings) in O(1) while holding strong references so
    # object ids cannot be recycled mid-call. Per-column value caches avoid
    # re-encoding freshly allocated identical metadata dicts/lists without
    # letting high-cardinality columns starve shared ones.
    # Entry layout: [key, is_record, id_cache, val_cache, val_hits]
    col_states: list[list[Any]] = [[key, key == "record", {}, {}, 0] for key in columns]
    id_cap = _CSV_ID_CACHE_MAX
    val_cap = _CSV_CACHE_MAX
    writerow = writer.writerow
    for row in rows:
        row_get = row.get
        out: list[str] = []
        append = out.append
        for state in col_states:
            value = row_get(state[0], "")
            vtype = type(value)
            if vtype is str:
                append(
                    value
                    if not value or value[0] not in guard_chars
                    else excel_safe(value)
                )
            elif value is None:
                append("null")
            elif vtype is bool:
                append("true" if value else "false")
            elif vtype is int:
                text = str(value)
                append("\t" + text if value < 0 else text)
            elif vtype is float and math.isfinite(value):
                # Check sign character so -0.0 is formula-guarded as "\t-0.0".
                text = str(value)
                append("\t" + text if text[0] == "-" else text)
            elif isinstance(value, str):
                append(_guard_cell(value, guard_chars))
            elif isinstance(value, bool):
                append("true" if value else "false")
            elif isinstance(value, int) or (
                isinstance(value, float) and math.isfinite(value)
            ):
                append(_guard_cell(str(value), guard_chars))
            elif state[1]:
                if isinstance(value, RawJsonRecord):
                    append(_guard_cell(value.text(), guard_chars))
                else:
                    # A canonical record belongs to just one row and may
                    # contain an entire expanded list of open-slot ends.
                    append(_guard_cell(encode(value), guard_chars))
            else:
                id_cache: dict[int, tuple[Any, str]] = state[2]
                obj_id = id(value)
                cached = id_cache.get(obj_id)
                if cached is not None and cached[0] is value:
                    append(cached[1])
                    continue
                val_cache: dict[Any, str] = state[3]
                if len(val_cache) >= val_cap and state[4] == 0:
                    cache_key = None
                else:
                    cache_key = _csv_cache_key(value)
                if cache_key is not None:
                    cached_text = val_cache.get(cache_key)
                    if cached_text is not None:
                        state[4] += 1
                        if len(id_cache) < id_cap:
                            id_cache[obj_id] = (value, cached_text)
                        append(cached_text)
                        continue
                encoded = _guard_cell(encode(value), guard_chars)
                if cache_key is not None and len(val_cache) < val_cap:
                    val_cache[cache_key] = encoded
                if len(id_cache) < id_cap:
                    id_cache[obj_id] = (value, encoded)
                append(encoded)
        writerow(out)


def _write_jsonl_row(
    stream: IO[str],
    row: dict[str, Any],
    *,
    prefix: str,
    encode: Any,
) -> None:
    raw_record = row.get("record")
    if isinstance(raw_record, RawJsonRecord):
        row_copy = dict(row)
        row_copy["record"] = _RAW_RECORD_SENTINEL
        encoded = encode(row_copy)
        pos = encoded.find(_RAW_RECORD_SENTINEL_JSON)
        if pos >= 0 and encoded.find(_RAW_RECORD_SENTINEL_JSON, pos + 1) < 0:
            spliced = (
                f"{encoded[:pos]}{raw_record.text()}"
                f"{encoded[pos + _RAW_RECORD_SENTINEL_LEN :]}"
            )
            stream.write(f"{prefix}{spliced}}}\n")
            return
        # Sentinel appeared elsewhere in row values: fall back to split encoding.
        before: dict[str, Any] = {}
        after: dict[str, Any] = {}
        seen_record = False
        for key, value in row.items():
            if key == "record":
                seen_record = True
                continue
            if seen_record:
                after[key] = value
            else:
                before[key] = value
        sep = "," if before else ""
        tail = f",{encode(after)[1:]}}}\n" if after else "}}\n"
        encoded_before = encode(before)[:-1]
        stream.write(f'{prefix}{encoded_before}{sep}"record":{raw_record.text()}{tail}')
        return
    stream.write(f"{prefix}{encode(row)}}}\n")


def _write_jsonl(
    stream: IO[str],
    rows: Iterable[dict[str, Any]],
    *,
    schema: str,
) -> None:
    encode = _JSON_ENCODE
    prefix = encode({"schema": schema, "result": {}})[:-3]
    for row in rows:
        _write_jsonl_row(stream, row, prefix=prefix, encode=encode)


def _mcp_rows(
    rows: Iterable[dict[str, Any]], stream: IO[str], source: Any
) -> Iterator[dict[str, Any]]:
    """Feed both staged outputs from one single-row materialization and encode."""
    encode = _JSON_ENCODE
    source_prefix = encode(
        {"schema": "cpe.mcp.snapshot-row/1", "source": source, "result": {}}
    )[:-3]
    for row in rows:
        record = row.get("record")
        if isinstance(record, DEFERRED_RECORD_TYPES):
            row = {
                **row,
                "record": RawJsonRecord(encode(record.materialize()).encode("utf-8")),
            }
        elif "record" in row and not isinstance(record, RawJsonRecord):
            row = {**row, "record": RawJsonRecord(encode(record).encode("utf-8"))}
        _write_jsonl_row(
            stream,
            row,
            prefix=source_prefix,
            encode=encode,
        )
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


def _gui_stream(
    snapshot: Mapping[str, Any], *, raw_records: bool = False
) -> tuple[Iterator[dict[str, Any]], dict[str, Any]]:
    """Validate snapshot metadata and return a lazy row iterator."""
    order = snapshot.get("sort", "source")
    if order not in SORTS:
        raise ValueError("invalid snapshot sort")
    panels = snapshot.get("panels", [snapshot])
    if not isinstance(panels, (list, tuple)):
        raise ValueError("snapshot panels must be a sequence")
    metadata = {
        key: value
        for key, value in snapshot.items()
        if key not in {"rows", "likely", "less", "panels"}
    }
    panel_metadata: list[dict[str, Any]] = []
    panel_plans: list[
        tuple[str, str, str, Any, str, Any, bool, Iterable[dict[str, Any]] | None]
    ] = []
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
        panel_order = panel.get("sort", order)
        if panel_order not in SORTS:
            raise ValueError("invalid snapshot sort")
        raw_rows = panel.get("rows")
        if raw_rows is None:
            for group in ("likely", "less"):
                group_rows = panel.get(group, [])
                if not isinstance(group_rows, (list, tuple)) or not all(
                    isinstance(row, dict) for row in group_rows
                ):
                    raise ValueError("snapshot rows must be objects")
            panel_plans.append(
                (
                    panel_id,
                    source_id,
                    snapshot_id,
                    default_warnings,
                    panel_order,
                    panel,
                    False,
                    None,
                )
            )
        elif isinstance(raw_rows, (list, tuple)):
            if not all(isinstance(row, dict) for row in raw_rows):
                raise ValueError("snapshot rows must be objects")
            panel_plans.append(
                (
                    panel_id,
                    source_id,
                    snapshot_id,
                    default_warnings,
                    panel_order,
                    panel,
                    panel.get("sort") == panel_order,
                    raw_rows,
                )
            )
        elif isinstance(raw_rows, Iterable) and not isinstance(
            raw_rows, (str, bytes, Mapping)
        ):
            if panel.get("sort") != panel_order:
                raise ValueError("streaming snapshot panel must match sort order")
            panel_plans.append(
                (
                    panel_id,
                    source_id,
                    snapshot_id,
                    default_warnings,
                    panel_order,
                    panel,
                    True,
                    raw_rows,
                )
            )
        else:
            raise ValueError("snapshot rows must be objects")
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
        row_count=0,
    )

    def _emit_row(
        row: dict[str, Any],
        group: str,
        panel_id: str,
        source_id: str,
        snapshot_id: str,
        default_warnings: Any,
    ) -> dict[str, Any]:
        record = row.get("record")
        if isinstance(record, DEFERRED_RECORD_TYPES):
            row = {**row, "record": record.materialize()}
        return _tagged_gui_row(
            row, group, panel_id, source_id, snapshot_id, default_warnings
        )

    def _iter_rows() -> Iterator[dict[str, Any]]:
        for (
            panel_id,
            source_id,
            snapshot_id,
            default_warnings,
            panel_order,
            panel,
            pre_sorted,
            raw_rows,
        ) in panel_plans:
            if raw_rows is None:
                for group in ("likely", "less"):
                    tagged_group = [
                        _emit_row(
                            row,
                            group,
                            panel_id,
                            source_id,
                            snapshot_id,
                            default_warnings,
                        )
                        for row in panel.get(group, [])
                    ]
                    yield from sorted_rows(tagged_group, panel_order)
            elif pre_sorted and not isinstance(raw_rows, (list, tuple)):
                seen_less = False
                stream_iter = (
                    raw_rows.iter_export_rows()
                    if raw_records and hasattr(raw_rows, "iter_export_rows")
                    else raw_rows
                )
                for row in stream_iter:
                    if not isinstance(row, dict):
                        raise ValueError("snapshot rows must be objects")
                    group = row.get("group", "likely")
                    if group not in {"likely", "less"}:
                        raise ValueError("invalid snapshot group")
                    if group == "less":
                        seen_less = True
                    elif seen_less:
                        raise ValueError("streaming snapshot panel must be grouped")
                    yield _emit_row(
                        row,
                        group,
                        panel_id,
                        source_id,
                        snapshot_id,
                        default_warnings,
                    )
            else:
                tagged: list[dict[str, Any]] = []
                seen_less = False
                already_grouped = True
                for row in raw_rows:
                    group = row.get("group", "likely")
                    if group not in {"likely", "less"}:
                        raise ValueError("invalid snapshot group")
                    if group == "less":
                        seen_less = True
                    elif seen_less:
                        already_grouped = False
                    tagged.append(
                        _emit_row(
                            row,
                            group,
                            panel_id,
                            source_id,
                            snapshot_id,
                            default_warnings,
                        )
                    )
                if pre_sorted and already_grouped:
                    yield from tagged
                else:
                    for group in ("likely", "less"):
                        yield from sorted_rows(
                            [row for row in tagged if row["group"] == group],
                            panel_order,
                        )

    return _iter_rows(), metadata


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
    # A target picked in the Save dialog may be in a linked folder, such as a
    # synced one. Under a granted root a link could lead out of the grant.
    linked_parents = profile == "gui" and root is None
    prepared = _check_paths(paths, protected, root, linked_parents=linked_parents)
    check_outputs(paths, force=force)
    if profile == "mcp":
        rows: Iterable[dict[str, Any]] = snapshot["rows"]
        row_count = len(snapshot["rows"])
        metadata = {key: value for key, value in snapshot.items() if key != "rows"}
        metadata.update(schema="cpe.mcp.snapshot/1", row_count=row_count)
    else:
        rows, metadata = _gui_stream(snapshot, raw_records=True)
        row_count = 0
    with staged(paths, force=force) as temporary:
        _check_paths(paths, prepared, root, linked_parents=linked_parents)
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

            def _counting(items: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
                nonlocal row_count
                for item in items:
                    row_count += 1
                    yield item

            with path.open("w", encoding=encoding, newline="") as stream:
                if format == "csv":
                    _write_csv(stream, _counting(rows), GUI_COLUMNS)
                else:
                    _write_jsonl(
                        stream, _counting(rows), schema="cpe.gui.snapshot-row/1"
                    )
            metadata["row_count"] = row_count
        metadata.update(export_stamp())
        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="",
        )
    return {
        "files": [str(path) for path in paths],
        "rows": row_count,
        "schema": metadata["schema"],
    }
