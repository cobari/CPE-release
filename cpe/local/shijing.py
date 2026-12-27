"""Offline TEI P5 layer-aware parser for CHI-KNOW-PO shijing-net files.

Separates poem lines (<l>), Prefaces (<div type="preface">), and Han/Tang
commentaries tagged with @resp (#Mao, #ZX, #LDM, #KYD) into distinct Unit
records keyed by xml:id. Zero network calls are performed. Files referencing
chi-know-po/library (license conflict and ongoing HTR proofreading) are
rejected explicitly.

See docs/research/shijing-net-tei-import.md for scope, coverage and terms.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import Any

from cpe.http import has_xml_dtd_or_entity, parse_xml_bounded
from cpe.local.external import Download, DownloadControl, ExternalError, Unit

_TEI = "{http://www.tei-c.org/ns/1.0}"
_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
_SOURCE = "https://gitlab.huma-num.fr/chi-know-po/shijing-net"
_COVERAGE = "212 of 305 poems (Poems 001-215)"
_LICENSE = "CC-BY-SA-4.0"
_EDITION = (
    "CHI-KNOW-PO Maoshi Zhengyi TEI (Ruan Yuan 1997 Shisanjing zhushu; "
    "212 of 305 poems)"
)
_ATTRIBUTION = (
    "CHI-KNOW-PO (Université de Strasbourg & CNRS Huma-Num) · "
    "CC-BY-SA-4.0 · Ruan Yuan 1997 Shisanjing zhushu"
)
_AVAILABILITY = (
    "CC-BY-SA-4.0 · CHI-KNOW-PO (Université de Strasbourg & CNRS Huma-Num) · "
    "Covers 212 of 305 poems (Poems 001-215); Ruan Yuan 1997 Shisanjing zhushu"
)
_ALLOWED_RESPS: dict[str, str] = {
    "#Mao": "Mao",
    "#ZX": "ZX",
    "#LDM": "LDM",
    "#KYD": "KYD",
}
_UNSUPPORTED_INLINE_REASONS = {
    "g": "unresolved_glyph",
    "choice": "inline_apparatus_or_note",
    "app": "inline_apparatus_or_note",
    "ptr": "inline_apparatus_or_note",
}


def _name(node: ET.Element) -> str:
    if not isinstance(node.tag, str):
        return "xml_markup"
    if not node.tag.startswith(_TEI):
        return "other_namespace"
    return node.tag.removeprefix(_TEI)


def _header_text(header: ET.Element) -> str:
    return " ".join("".join(header.itertext()).split())


def _header_search_text(header: ET.Element) -> str:
    parts = [text.strip() for text in header.itertext() if text.strip()]
    for elem in header.iter():
        for value in elem.attrib.values():
            stripped = value.strip()
            if stripped:
                parts.append(stripped)
    return " ".join(parts)


def _extract_title(header: ET.Element, fallback: str) -> str:
    for node in header.findall(f".//{_TEI}titleStmt/{_TEI}title"):
        text = " ".join("".join(node.itertext()).split())
        if text:
            return text
    return fallback


def _unit_id(node: ET.Element, fallback_prefix: str, counters: dict[str, int]) -> str:
    xml_id = (node.get(_XML_ID) or "").strip()
    if xml_id:
        return xml_id
    counters[fallback_prefix] += 1
    return f"{fallback_prefix}:{counters[fallback_prefix]}"


def _extract_mixed(
    node: ET.Element,
    locator: str,
    layer: str,
    units: list[Unit],
    excluded: list[dict[str, Any]],
    counters: dict[str, int],
    control: DownloadControl | None,
    *,
    allow_nested_commentary: bool,
) -> None:
    """Emit contiguous text fragments while separating commentary and exclusions.

    Never merges text across excluded inline nodes or across nested commentary
    elements tagged with @resp.
    """
    parts = [node.text or ""]
    segment_index = 0
    omissions: dict[str, dict[str, list[int]]] = defaultdict(dict)

    def flush() -> None:
        nonlocal segment_index
        text = "".join(parts).strip()
        parts.clear()
        if not text:
            return
        segment_index += 1
        uid = locator if segment_index == 1 else f"{locator}:part{segment_index}"
        units.append(Unit(uid, text, _SOURCE, {"layer": layer}))

    for child_index, child in enumerate(node, 1):
        if control:
            control.checkpoint()
        name = _name(child)
        resp = (child.get("resp") or "").strip()
        if (
            allow_nested_commentary
            and name in {"note", "seg"}
            and resp in _ALLOWED_RESPS
        ):
            flush()
            child_layer = _ALLOWED_RESPS[resp]
            child_id = _unit_id(child, f"{locator}:{child_layer}", counters)
            _extract_mixed(
                child,
                child_id,
                child_layer,
                units,
                excluded,
                counters,
                control,
                allow_nested_commentary=True,
            )
            parts.append(child.tail or "")
            continue
        if name == "lb" and not len(child) and not (child.text or "").strip():
            # Line breaks are boundaries rather than silently joined words.
            flush()
            parts.append(child.tail or "")
            continue
        # Unsupported inline or unknown @resp: flush as barrier and log omission.
        flush()
        if resp and resp not in _ALLOWED_RESPS:
            reason = "inline_apparatus_or_note"
        else:
            reason = _UNSUPPORTED_INLINE_REASONS.get(name, "unsupported_inline")
        omissions[reason].setdefault(name, []).append(child_index)
        parts.append(child.tail or "")

    flush()
    for reason, positions in omissions.items():
        excluded.append({"id": locator, "reason": reason, "children": positions})


def _walk_body(
    container: ET.Element,
    units: list[Unit],
    excluded: list[dict[str, Any]],
    counters: dict[str, int],
    signals: dict[str, bool],
    control: DownloadControl | None,
    *,
    in_preface: bool = False,
) -> None:
    # Only elements become units, so text directly in a container is left out of
    # the search. Without this entry the import would report nothing omitted.
    if (container.text or "").strip() or any(
        (child.tail or "").strip() for child in container
    ):
        excluded.append(
            {
                "id": _unit_id(container, _name(container), counters),
                "reason": "text_outside_units",
            }
        )
    for child in container:
        if control:
            control.checkpoint()
        name = _name(child)
        xml_id = (child.get(_XML_ID) or "").strip()
        if xml_id.startswith("sj"):
            signals["sj_id"] = True
        resp = (child.get("resp") or "").strip()
        if resp in _ALLOWED_RESPS:
            signals["resp"] = True
            layer = _ALLOWED_RESPS[resp]
            locator = _unit_id(child, f"comment:{layer}", counters)
            _extract_mixed(
                child,
                locator,
                layer,
                units,
                excluded,
                counters,
                control,
                allow_nested_commentary=True,
            )
            continue
        if resp:
            locator = _unit_id(child, "unknown_resp", counters)
            excluded.append(
                {
                    "id": locator,
                    "reason": "inline_apparatus_or_note",
                    "children": {name: [1]},
                }
            )
            continue
        if name == "div":
            div_type = (child.get("type") or "").strip().lower()
            _walk_body(
                child,
                units,
                excluded,
                counters,
                signals,
                control,
                in_preface=in_preface or div_type == "preface",
            )
            continue
        if name == "l":
            locator = _unit_id(child, "line", counters)
            _extract_mixed(
                child,
                locator,
                "poem",
                units,
                excluded,
                counters,
                control,
                allow_nested_commentary=True,
            )
            continue
        if name == "lg":
            _walk_body(
                child,
                units,
                excluded,
                counters,
                signals,
                control,
                in_preface=in_preface,
            )
            continue
        if name in {"p", "ab"} and in_preface:
            locator = _unit_id(child, "preface", counters)
            _extract_mixed(
                child,
                locator,
                "preface",
                units,
                excluded,
                counters,
                control,
                allow_nested_commentary=True,
            )
            continue
        if name in {"p", "ab"}:
            # Check if a plain paragraph/ab directly wraps allowed commentary notes.
            if any(
                (desc.get("resp") or "").strip() in _ALLOWED_RESPS
                for desc in child.iter()
            ):
                _walk_body(
                    child,
                    units,
                    excluded,
                    counters,
                    signals,
                    control,
                    in_preface=False,
                )
            else:
                locator = _unit_id(child, name, counters)
                excluded.append(
                    {
                        "id": locator,
                        "reason": "nonprose_or_unsupported_container",
                        "children": {name: [1]},
                    }
                )
            continue
        if name == "head":
            # Structural headings are metadata labels, not body units.
            continue
        locator = _unit_id(child, name, counters)
        excluded.append(
            {
                "id": locator,
                "reason": (
                    "nonprose_or_unsupported_container"
                    if name not in {"g", "choice", "app", "ptr"}
                    else _UNSUPPORTED_INLINE_REASONS.get(name, "unsupported_inline")
                ),
                "children": {name: [1]},
            }
        )


def parse_tei(
    raw: bytes,
    id_: str,
    filename: str,
    control: DownloadControl | None = None,
) -> Download:
    """Parse one user-supplied shijing-net TEI P5 XML file offline."""
    try:
        document = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExternalError("external_offline_format") from None
    if "\0" in document or has_xml_dtd_or_entity(document):
        raise ExternalError("external_offline_format")
    try:
        root = parse_xml_bounded(document, insert_comments=True, insert_pis=True)
    except (ET.ParseError, ValueError):
        raise ExternalError("external_offline_format") from None
    if root.tag != f"{_TEI}TEI":
        raise ExternalError("external_offline_format")
    headers = root.findall(f"{_TEI}teiHeader")
    bodies = root.findall(f"{_TEI}text/{_TEI}body")
    if len(headers) != 1 or len(bodies) != 1:
        raise ExternalError("external_offline_format")
    header = headers[0]
    header_summary = _header_text(header)
    if "chi-know-po/library" in _header_search_text(header).lower():
        raise ExternalError("external_offline_format")

    source_title = _extract_title(header, filename)
    signals = {
        "sj_id": False,
        "resp": False,
        "marker": any(
            token in header_summary or token in filename
            for token in ("shijing-net", "毛詩正義", "Maoshizhengyi")
        ),
    }
    units: list[Unit] = []
    excluded: list[dict[str, Any]] = []
    counters: dict[str, int] = defaultdict(int)
    _walk_body(bodies[0], units, excluded, counters, signals, control)

    # Confirm the file genuinely belongs to shijing-net structure.
    if not any(signals.values()):
        raise ExternalError("external_offline_format")
    if not units:
        raise ExternalError("external_offline_empty")

    # Deduplicate unit IDs defensively without colliding with existing ids.
    seen: dict[str, int] = defaultdict(lambda: 1)
    used: set[str] = set()
    unique_units: list[Unit] = []
    for unit in units:
        if unit.id not in used:
            uid = unit.id
        else:
            seen[unit.id] += 1
            uid = f"{unit.id}:{seen[unit.id]}"
            while uid in used:
                seen[unit.id] += 1
                uid = f"{unit.id}:{seen[unit.id]}"
        used.add(uid)
        unique_units.append(Unit(uid, unit.text, unit.source, dict(unit.metadata)))

    return Download(
        "shijing-net",
        id_,
        source_title,
        _EDITION,
        tuple(unique_units),
        ((filename, raw),),
        {
            "origin": "local_file",
            "source_file": filename,
            "source_title": source_title,
            "layer": "commentary_layers",
            "coverage": _COVERAGE,
            "license": _LICENSE,
            "attribution": _ATTRIBUTION,
            "availability": _AVAILABILITY,
            "policy": "separate_poem_preface_and_commentary_layers",
            "excluded": excluded,
        },
    )
