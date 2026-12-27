"""Offline TEI P5 importer for CC BY-SA 4.0 DMCT Dunhuang witnesses.

See docs/research/dmct-tei-import.md for the live-verified archive scope
(56 DMCT project + 27 accepted Chan witnesses), CC BY-SA 4.0 validation
inside publicationStmt, the explicit exclusion of Zutang_ji_xmls.zip
(CC BY-NC-ND 4.0) and XInclude wrappers, and the 40-entry Zenodo 1133490
blocklist (16 filename overlaps observed in the Chan archive).
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Sequence
from pathlib import Path

from cpe.local.dunhuang import ZENODO_MEMBERS, extract_witness_body, parse_tei_root
from cpe.local.external import Download, DownloadControl, ExternalError

_TEI = "{http://www.tei-c.org/ns/1.0}"
_NS = {"t": _TEI[1:-1]}
_SOURCE = "https://database-of-medieval-chinese-texts.be/"
_EDITION = "Database of Medieval Chinese Texts (DMCT) - CC BY-SA 4.0 Witnesses"
_ATTRIBUTION = (
    "Ghent University & Dharma Drum Institute of Liberal Arts (DILA) · "
    "Database of Medieval Chinese Texts (DMCT) · CC BY-SA 4.0"
)
_ZENODO_MEMBERS_LOWER = frozenset(name.casefold() for name in ZENODO_MEMBERS)
_ZENODO_CHECKSUMS = frozenset(ZENODO_MEMBERS.values())
_BLOCKED_LICENSE_MARKERS = (
    "by-nc",
    "by-nd",
    "nc-nd",
    "by-nc-nd",
    "non-commercial",
    "noncommercial",
    "no-derivatives",
)
_CC_BY_SA_4_RE = re.compile(
    r"\bcc\s+by-sa\s+4\.0\b|\bby-sa/4\.0\b|attribution-sharealike\s+4\.0"
)


def _element_text_parts(
    node: ET.Element, parts: list[str], *, include_tail: bool = False
) -> None:
    if isinstance(node.tag, str) and node.text:
        stripped = node.text.strip()
        if stripped:
            parts.append(stripped)
    for child in node:
        _element_text_parts(child, parts, include_tail=True)
    if include_tail and node.tail:
        stripped = node.tail.strip()
        if stripped:
            parts.append(stripped)


def _publication_license_text(root: ET.Element) -> tuple[list[str], str]:
    matches = root.findall("t:teiHeader/t:fileDesc/t:publicationStmt", _NS)
    if len(matches) != 1:
        raise ExternalError("external_offline_format")
    pub_stmt = matches[0]
    node_texts: list[str] = []
    for tag in ("t:availability", "t:p"):
        for node in pub_stmt.findall(tag, _NS):
            parts: list[str] = []
            _element_text_parts(node, parts)
            for elem in node.iter():
                if not isinstance(elem.tag, str):
                    continue
                for attr in ("target", "n"):
                    value = (elem.get(attr) or "").strip()
                    if value:
                        parts.append(value)
            if parts:
                node_texts.append(" ".join(parts))
    if not node_texts:
        raise ExternalError("external_offline_format")
    return node_texts, " ".join(node_texts)


def _require_cc_by_sa_4(node_texts: Sequence[str]) -> None:
    normalized = [" ".join(text.lower().split()) for text in node_texts]
    if any(
        marker in text for text in normalized for marker in _BLOCKED_LICENSE_MARKERS
    ):
        raise ExternalError("external_offline_format")
    if not any(_CC_BY_SA_4_RE.search(text) for text in normalized):
        raise ExternalError("external_offline_format")


def _title(root: ET.Element) -> str:
    simple = root.findall(
        "t:teiHeader/t:fileDesc/t:titleStmt/t:title[@type='simple']", _NS
    )
    if len(simple) == 1:
        heading = simple[0]
    else:
        titles = root.findall("t:teiHeader/t:fileDesc/t:titleStmt/t:title", _NS)
        if not titles:
            raise ExternalError("external_offline_format")
        heading = titles[0]
    title = (heading.text or "").strip()
    if not title or len(heading):
        raise ExternalError("external_offline_format")
    return title


def witness(
    raw: bytes, id_: str, filename: str, control: DownloadControl | None
) -> Download:
    """Parse one user-supplied CC BY-SA 4.0 DMCT TEI P5 witness offline."""
    if (
        filename.casefold() in _ZENODO_MEMBERS_LOWER
        or (len(raw), zlib.crc32(raw)) in _ZENODO_CHECKSUMS
    ):
        raise ExternalError("external_offline_format")
    root = parse_tei_root(raw)
    license_nodes, availability = _publication_license_text(root)
    _require_cc_by_sa_4(license_nodes)
    title = _title(root)
    units, excluded = extract_witness_body(root, _SOURCE, control, allow_p_blocks=True)
    work, _, label = Path(filename).stem.partition("-")
    return Download(
        "dmct",
        id_,
        title,
        _EDITION,
        tuple(units),
        ((_SOURCE, raw),),
        {
            "source_file": filename,
            "source_title": title,
            "source_work_id": work,
            "witness_label": label,
            "source_revision": "dmct-cc-by-sa-4.0",
            "revision_verification": "tei_header_publication_cc_by_sa_4_0",
            "layer": "witness_fragments",
            "policy": "direct_unicode_no_reconstruction",
            "attribution": _ATTRIBUTION,
            "availability": f"{_ATTRIBUTION}\n{availability}",
            "excluded": excluded,
        },
    )
