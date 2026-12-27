"""Export witness collation comparisons to Markdown and CSV."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cpe.export.csv_out import excel_safe
from cpe.export.safe import check_input_collisions, staged
from cpe.sources import LOCAL_SOURCE_IDS
from cpe.version import export_stamp


def _is_reference_only(item: Mapping[str, Any]) -> bool:
    flag = item.get("reference_only")
    if isinstance(flag, bool):
        return flag
    source = item.get("source_id")
    return isinstance(source, str) and bool(source) and source not in LOCAL_SOURCE_IDS


_SUBSTANTIVE_STATUSES = frozenset({"diff", "omit", "insert"})


def _span_text(spans: Any) -> str:
    if not isinstance(spans, Sequence) or isinstance(spans, (str, bytes)):
        return ""
    return "".join(
        str(span.get("text", "")) for span in spans if isinstance(span, Mapping)
    )


def _format_citation(raw: Any) -> str:
    if not isinstance(raw, Mapping) or not raw:
        return ""
    parts = [
        f"{key}: {value}"
        for key, value in raw.items()
        if isinstance(value, str) and value
    ]
    return "; ".join(parts)


# Characters of a title that would start a link, HTML, code or emphasis.
_MD_ACTIVE = re.compile(r"[\\`*\[\]<]")


def _http_link(value: Any) -> str:
    """Return a one-line http(s) link that cannot end a Markdown <link>."""
    link = " ".join(value.split()) if isinstance(value, str) else ""
    if not link.startswith(("https://", "http://")):
        return ""
    return link.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")


def _csv_label(witness: Mapping[str, Any]) -> str:
    """Return the label with the stated origin, which CSV has no other place for."""
    origin = witness.get("origin")
    label = _witness_label(witness)
    return f"{label} [{origin}]" if origin else label


def _witness_label(witness: Mapping[str, Any], *, markdown: bool = False) -> str:
    slot = int(witness.get("slot", 0))
    role = str(witness.get("role", "witness"))
    title = str(witness.get("title") or "").strip()
    source_id = str(witness.get("source_id") or "").strip()
    prefix = f"#{slot} Base" if role == "base" else f"#{slot} Witness"
    link = str(witness.get("link") or "").strip()
    if markdown:
        title = _MD_ACTIVE.sub(r"\\\g<0>", title)
    label_parts = [part for part in (source_id, title, link) if part]
    if label_parts:
        return f"{prefix} ({' / '.join(label_parts)})"
    return prefix


def witnesses_from_candidates(
    candidates: Sequence[Mapping[str, Any]], comparison: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Build ordered witness records for a saved-candidate comparison."""
    witness_comp = comparison.get("witnesses")
    witness_list = (
        list(witness_comp)
        if isinstance(witness_comp, Sequence)
        and not isinstance(witness_comp, (str, bytes))
        else []
    )
    out: list[dict[str, Any]] = []
    for index, item in enumerate(candidates):
        result = item.get("result")
        result_map = result if isinstance(result, Mapping) else {}
        text_id = str(result_map.get("text_id") or "")
        provenance = item.get("provenance")
        prov_map = provenance if isinstance(provenance, Mapping) else {}
        inputs = prov_map.get("inputs")
        matched_input: Mapping[str, Any] = {}
        if isinstance(inputs, Sequence) and not isinstance(inputs, (str, bytes)):
            for entry in inputs:
                if isinstance(entry, Mapping) and entry.get("text_id") == text_id:
                    matched_input = entry
                    break
        reference_only = _is_reference_only(item)
        if index == 0:
            available = bool(comparison.get("available"))
            text = _span_text(comparison.get("base_spans"))
        else:
            comp_entry = (
                witness_list[index - 1] if index - 1 < len(witness_list) else {}
            )
            available = (
                bool(comp_entry.get("available"))
                if isinstance(comp_entry, Mapping)
                else False
            )
            text = (
                _span_text(comp_entry.get("spans"))
                if isinstance(comp_entry, Mapping) and available
                else ""
            )
        out.append(
            {
                "slot": index + 1,
                "role": "base" if index == 0 else "witness",
                "available": available and not reference_only,
                "source_id": str(item.get("source_id") or ""),
                "title": str(result_map.get("title") or ""),
                "link": _http_link(result_map.get("link")),
                "text_id": text_id,
                "edition": str(matched_input.get("edition") or ""),
                "citation": _format_citation(result_map.get("citation")),
                "review_status": str(item.get("status") or ""),
                "review_note": str(item.get("note") or ""),
                "reference_only": reference_only,
                "text": text,
            }
        )
    return out


_ORIGIN_NOTES = {
    "result": "text as returned by a CPE search",
    "edited": "text from a CPE search, edited before comparison",
    "pasted": "text pasted by the user for this reference",
}


def _origin_fields(origins: Any, index: int) -> dict[str, str]:
    """Return one text's stated origin, or the plain pasted-text fields."""
    raw = origins[index] if isinstance(origins, list) and index < len(origins) else None
    state = raw.get("state") if isinstance(raw, Mapping) else None
    if (
        not isinstance(raw, Mapping)
        or not isinstance(state, str)
        or state not in _ORIGIN_NOTES
    ):
        return {"source_id": "pasted", "title": ""}

    def field(name: str) -> str:
        value = raw.get(name)
        # One line: the value goes into a Markdown heading and list item.
        return " ".join(value.split())[:500] if isinstance(value, str) else ""

    return {
        "source_id": field("source"),
        "title": field("title"),
        "link": _http_link(raw.get("link"))[:2000],
        "origin": _ORIGIN_NOTES[state],
    }


def witnesses_from_pasted(
    texts: Sequence[str], comparison: Mapping[str, Any], origins: Any = None
) -> list[dict[str, Any]]:
    """Build ordered witness records for a comparison of unsaved texts.

    ``origins`` holds, per text, the search result it came from or None. A text
    from a provider keeps its source and link in every written file.
    """
    witness_comp = comparison.get("witnesses")
    witness_list = (
        list(witness_comp)
        if isinstance(witness_comp, Sequence)
        and not isinstance(witness_comp, (str, bytes))
        else []
    )
    out: list[dict[str, Any]] = []
    for index, raw_text in enumerate(texts):
        if index == 0:
            available = bool(raw_text) and bool(comparison.get("available"))
            text = _span_text(comparison.get("base_spans")) or raw_text
        else:
            comp_entry = (
                witness_list[index - 1] if index - 1 < len(witness_list) else {}
            )
            available = (
                bool(comp_entry.get("available"))
                if isinstance(comp_entry, Mapping)
                else bool(raw_text)
            )
            text = raw_text
        out.append(
            {
                "slot": index + 1,
                "role": "base" if index == 0 else "witness",
                "available": available,
                **_origin_fields(origins, index),
                "text_id": "",
                "edition": "",
                "citation": "",
                "review_status": "",
                "review_note": "",
                "reference_only": False,
                "text": text,
            }
        )
    return out


def _md_fence(text: str) -> str:
    longest = 0
    current = 0
    for ch in text:
        if ch == "`":
            current += 1
            if current > longest:
                longest = current
        else:
            current = 0
    return "`" * max(3, longest + 1)


def _md_cell(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("\r\n", " ")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _site_type(site: Mapping[str, Any]) -> str:
    readings = site.get("readings")
    if isinstance(readings, Sequence) and not isinstance(readings, (str, bytes)):
        statuses = {
            str(entry.get("status") or "")
            for entry in readings
            if isinstance(entry, Mapping)
        }
        if statuses & _SUBSTANTIVE_STATUSES:
            return "substantive"
        if "variant" in statuses:
            return "variant"
    return "substantive"


def _site_bounds(site: Mapping[str, Any]) -> tuple[int, int]:
    bounds = site.get("base_src") or [0, 0]
    start = int(bounds[0]) if len(bounds) >= 1 else 0
    end = int(bounds[1]) if len(bounds) >= 2 else start
    return start, end


def _site_reading_map(site: Mapping[str, Any]) -> dict[int, Mapping[str, Any]]:
    readings = site.get("readings")
    reading_map: dict[int, Mapping[str, Any]] = {}
    if isinstance(readings, Sequence) and not isinstance(readings, (str, bytes)):
        for entry in readings:
            if isinstance(entry, Mapping) and isinstance(entry.get("index"), int):
                reading_map[entry["index"]] = entry
    return reading_map


def _variant_label(comparison: Mapping[str, Any]) -> str:
    vt = comparison.get("variant_table")
    if not isinstance(vt, Mapping) or not vt.get("id"):
        return "none"
    version = vt.get("version")
    return f"{vt['id']} ({version})" if version else str(vt["id"])


def render_collation_markdown(
    witnesses: Sequence[Mapping[str, Any]],
    comparison: Mapping[str, Any],
    *,
    mode: str,
) -> str:
    """Render witness metadata, verbatim compared texts, and divergence sites."""
    summary = comparison.get("summary")
    summary_map = summary if isinstance(summary, Mapping) else {}
    total_sites = int(
        comparison.get("total_sites") or summary_map.get("total_sites") or 0
    )
    substantive_sites = int(summary_map.get("substantive_sites") or 0)
    variant_only_sites = int(summary_map.get("variant_only_sites") or 0)
    sites_truncated = bool(comparison.get("sites_truncated"))
    compared_count = int(
        comparison.get("compared_witness_count")
        or sum(1 for item in witnesses[1:] if item.get("available"))
    )

    ignore_label = "yes" if comparison.get("ignore_punctuation") else "no"
    variant_label = "yes" if comparison.get("group_variants") else "no"
    stamp = export_stamp()
    lines: list[str] = [
        "# Witness Collation",
        "",
        f"- Classic Pattern Explorer {stamp['cpe_version']}, {stamp['exported_at']}",
        f"- Mode: `{mode}`",
        f"- Witnesses compared against #1 (base): {compared_count}",
        f"- Ignore punctuation/whitespace: {ignore_label}",
        f"- Group variant characters: {variant_label}",
        f"- Variant table: {_variant_label(comparison)}",
        (
            f"- Divergence sites: {total_sites} "
            f"(substantive: {substantive_sites}, variant-only: {variant_only_sites})"
        ),
    ]
    if sites_truncated:
        shown_count = len(comparison.get("sites") or ())
        lines.append(
            "- Truncated notice: Divergence table shows first "
            f"{shown_count} of {total_sites} sites."
        )
    if mode == "pasted" and any(not witness.get("origin") for witness in witnesses):
        lines.append(
            "- Input note: Pasted witness texts are user-supplied "
            "strings and carry no source provenance."
        )

    lines.extend(["", "## Witnesses", ""])
    for witness in witnesses:
        lines.append(f"### {_witness_label(witness, markdown=True)}")
        lines.append("")
        meta: list[str] = []
        if witness.get("origin"):
            meta.append(f"- Origin: {witness['origin']}")
        if witness.get("link"):
            meta.append(f"- Link: <{witness['link']}>")
        if witness.get("text_id"):
            meta.append(f"- Text ID: `{witness['text_id']}`")
        if witness.get("edition"):
            meta.append(f"- Edition: {witness['edition']}")
        if witness.get("citation"):
            meta.append(f"- Citation: {witness['citation']}")
        if witness.get("review_status"):
            meta.append(f"- Review status: {witness['review_status']}")
        if witness.get("review_note"):
            note_clean = (
                str(witness["review_note"]).replace("\r\n", " ").replace("\n", " ")
            )
            meta.append(f"- Review note: {note_clean}")
        if meta:
            lines.extend(meta)
            lines.append("")
        if not witness.get("available"):
            reason = (
                "Reference-only record (no local full-text segment stored)."
                if witness.get("reference_only")
                else "No text provided for comparison."
            )
            lines.extend([reason, ""])
        else:
            body = str(witness.get("text") or "")
            fence = _md_fence(body)
            lines.append(f"{fence}text")
            lines.append(body)
            lines.append(fence)
            lines.append("")

    lines.extend(["## Divergence Sites", ""])
    sites = comparison.get("sites") or ()
    if not sites:
        lines.append("No divergence sites recorded.")
    else:
        witness_headers = [f"Witness #{item.get('slot')}" for item in witnesses[1:]]
        header_cells = ["#", "Base range", "Type", "Base (#1)", *witness_headers]
        lines.append("| " + " | ".join(_md_cell(cell) for cell in header_cells) + " |")
        lines.append("| " + " | ".join("---" for _ in header_cells) + " |")
        for idx, site in enumerate(sites, start=1):
            if not isinstance(site, Mapping):
                continue
            start, end = _site_bounds(site)
            base_text = str(site.get("base_text") or "") or "(none)"
            reading_map = _site_reading_map(site)
            row_cells = [
                str(idx),
                f"{start}-{end}",
                _site_type(site),
                base_text,
            ]
            for w_index in range(1, len(witnesses)):
                entry = reading_map.get(w_index, {})
                w_status = str(entry.get("status") or "unavailable")
                w_text = str(entry.get("text") or "")
                if w_status == "equal":
                    row_cells.append("= [equal]")
                elif w_status == "omit":
                    row_cells.append("[omit]")
                elif w_status == "unavailable":
                    row_cells.append("[unavailable]")
                else:
                    row_cells.append(f"{w_text} [{w_status}]")
            lines.append("| " + " | ".join(_md_cell(cell) for cell in row_cells) + " |")
    lines.append("")
    return "\n".join(lines)


def _safe_row(values: Sequence[object]) -> list[str]:
    return [excel_safe(str(value)) for value in values]


def render_collation_csv(
    witnesses: Sequence[Mapping[str, Any]],
    comparison: Mapping[str, Any],
    *,
    mode: str,
) -> str:
    """Render divergence sites as spreadsheet-guarded CSV."""
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\n", quoting=csv.QUOTE_ALL)
    witness_cols: list[str] = []
    for item in witnesses[1:]:
        slot = int(item.get("slot", 0))
        witness_cols.extend((f"w{slot}_reading", f"w{slot}_status"))
    header = [
        "site_index",
        "base_start",
        "base_end",
        "site_type",
        "base_reading",
        *witness_cols,
        "comparison_mode",
        "ignore_punctuation",
        "group_variants",
        "variant_table",
        "sites_truncated",
        "base_label",
        "witness_labels",
    ]
    writer.writerow(_safe_row(header))

    ignore_flag = "true" if comparison.get("ignore_punctuation") else "false"
    variant_flag = "true" if comparison.get("group_variants") else "false"
    variant_name = _variant_label(comparison)
    truncated_flag = "true" if comparison.get("sites_truncated") else "false"
    base_label = _csv_label(witnesses[0]) if witnesses else ""
    witness_labels = " | ".join(_csv_label(item) for item in witnesses[1:])

    sites = comparison.get("sites") or ()
    for idx, site in enumerate(sites, start=1):
        if not isinstance(site, Mapping):
            continue
        start, end = _site_bounds(site)
        base_text = str(site.get("base_text") or "")
        reading_map = _site_reading_map(site)
        w_cells: list[str] = []
        for w_index in range(1, len(witnesses)):
            entry = reading_map.get(w_index, {})
            w_cells.extend(
                (
                    str(entry.get("text") or ""),
                    str(entry.get("status") or "unavailable"),
                )
            )
        row = [
            idx,
            start,
            end,
            _site_type(site),
            base_text,
            *w_cells,
            mode,
            ignore_flag,
            variant_flag,
            variant_name,
            truncated_flag,
            base_label,
            witness_labels,
        ]
        writer.writerow(_safe_row(row))
    return output.getvalue()


def write_collation(
    path: Path,
    *,
    fmt: str,
    witnesses: Sequence[Mapping[str, Any]],
    comparison: Mapping[str, Any],
    mode: str,
    force: bool = False,
    protected_paths: Sequence[Path] = (),
) -> dict[str, Any]:
    """Write witness collation to Markdown or CSV via atomic staging."""
    if fmt not in ("md", "csv"):
        raise ValueError(f"unsupported collation format: {fmt!r}")
    check_input_collisions([path], protected_paths)
    content = (
        render_collation_csv(witnesses, comparison, mode=mode)
        if fmt == "csv"
        else render_collation_markdown(witnesses, comparison, mode=mode)
    )
    encoding = "utf-8-sig" if fmt == "csv" else "utf-8"
    with staged([path], force=force) as [temporary]:
        with temporary.open("w", encoding=encoding, newline="") as handle:
            handle.write(content)
    return {
        "written": [str(path)],
        "format": fmt,
        "sites": len(comparison.get("sites") or ()),
        "sites_truncated": bool(comparison.get("sites_truncated")),
    }
