"""Unicode fragments of selected Zenodo 1133490 TEI witnesses.

See docs/research/dunhuang-early-chan.md for the release manifest, editorial
evidence and the separate terms stated by Zenodo and the archive README.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict
from typing import Any

from cpe.http import has_xml_dtd_or_entity, parse_xml_bounded
from cpe.local.external import Download, DownloadControl, ExternalError, Unit

_TEI = "{http://www.tei-c.org/ns/1.0}"
_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"
_DOI = "10.5281/zenodo.1133490"
_SOURCE = f"https://doi.org/{_DOI}"
_EDITION = "Four Early Chan Texts from Dunhuang - A TEI-based Edition"
_ATTRIBUTION = f"Marcus Bingenheimer, Chang Po-Yung (2017) · {_EDITION} · {_DOI}"

# ZIP central directory, xml_and_stylesheets/. Size and CRC detect accidental
# edits or a different release. They do not authenticate a user-supplied file.
_MEMBERS = {
    "chuanfabaoji-P-2634.xml": (28674, 0x0A9CEE1C),
    "chuanfabaoji-P-3664.xml": (129763, 0x57FE1A30),
    "chuanfabaoji-P-3858.xml": (12910, 0xDABBE7AD),
    "chuanfabaoji-S-10484.xml": (2712, 0x427D6113),
    "guanxinlun-P-2460.xml": (110911, 0x2AF38297),
    "guanxinlun-P-2657.xml": (69262, 0x36E5AD50),
    "guanxinlun-P-4646.xml": (112382, 0x618474F4),
    "guanxinlun-P-4745.xml": (8368, 0x40CF83D1),
    "guanxinlun-Ryukoku-122.xml": (116917, 0x145040CB),
    "guanxinlun-S-0646.xml": (7419, 0x5D1DB27E),
    "guanxinlun-S-2595.xml": (99291, 0x4DB0241A),
    "guanxinlun-S-5532.xml": (82924, 0x8FAB2D6F),
    "lengqieshiziji-BD10428.xml": (3516, 0x76201D22),
    "lengqieshiziji-BD11884.xml": (5234, 0xD74A3373),
    "lengqieshiziji-BD9933.xml": (3307, 0xF811B8EE),
    "lengqieshiziji-BD9934.xml": (2331, 0x08EECEC5),
    "lengqieshiziji-Dh1728.xml": (4763, 0xA64E308C),
    "lengqieshiziji-Dh5464+Dh5466.xml": (17998, 0x14CFABE5),
    "lengqieshiziji-Dh8300+Dh18947.xml": (2389, 0x4D9EA55D),
    "lengqieshiziji-P-3294.xml": (22346, 0x2FE5EC67),
    "lengqieshiziji-P-3436.xml": (302634, 0x24ECAEF9),
    "lengqieshiziji-P-3537.xml": (36241, 0xD300F4EC),
    "lengqieshiziji-P-3703.xml": (37747, 0xFE1BDCE1),
    "lengqieshiziji-P-4564.xml": (5240, 0x639F2978),
    "lengqieshiziji-S-2054.xml": (264517, 0xAD828DCD),
    "lengqieshiziji-S-4272.xml": (36890, 0x8F58A9B8),
    "xiuxinyaolun-BD-0204.xml": (77584, 0xF5DAD6FC),
    "xiuxinyaolun-BD-8475.xml": (2683, 0x0CA75FEB),
    "xiuxinyaolun-Dh-0649.xml": (2488, 0x69488FC8),
    "xiuxinyaolun-Dh-5955.xml": (13782, 0x9904BBA5),
    "xiuxinyaolun-Dh1996B+Dh2006B.xml": (3431, 0x503737B7),
    "xiuxinyaolun-Kyou-395.xml": (64338, 0x7630DAF1),
    "xiuxinyaolun-P-3434.xml": (79749, 0xD685C2AF),
    "xiuxinyaolun-P-3664.xml": (101845, 0xEC74912C),
    "xiuxinyaolun-P-3777.xml": (82955, 0xECC9B938),
    "xiuxinyaolun-Ryukoku-122.xml": (92838, 0xB10B6E8D),
    "xiuxinyaolun-S-2669.xml": (82125, 0x74360BA0),
    "xiuxinyaolun-S-3558.xml": (32526, 0x47279855),
    "xiuxinyaolun-S-4064.xml": (82011, 0x1F859CA1),
    "xiuxinyaolun-S-6159.xml": (6823, 0xC83EB1CB),
}


ZENODO_MEMBERS = _MEMBERS


def member_size(filename: str) -> int:
    """Bound reads to one extracted member. Wrappers and notes are ineligible."""
    if filename not in _MEMBERS:
        raise ExternalError("external_offline_format")
    return _MEMBERS[filename][0]


def _one(root: ET.Element, path: str) -> ET.Element:
    matches = root.findall(path, {"t": _TEI[1:-1]})
    if len(matches) != 1:
        raise ExternalError("external_offline_format")
    return matches[0]


def _name(node: ET.Element) -> str:
    # Retain comments and processing instructions as barriers in mixed text.
    if not isinstance(node.tag, str):
        return "xml_markup"
    if not node.tag.startswith(_TEI):
        return "other_namespace"
    return node.tag.removeprefix(_TEI)


def _block(
    ab: ET.Element,
    block: str,
    source_url: str,
    units: list[Unit],
    excluded: list[dict[str, Any]],
    control: DownloadControl | None,
) -> None:
    line = ""
    after = 0
    parts = [ab.text or ""]
    omissions: dict[str, dict[str, list[int]]] = defaultdict(dict)

    def emit() -> None:
        text = "".join(parts)
        parts.clear()
        if text.strip():
            locator = f"{block}/{line}" if line else block
            units.append(Unit(f"{locator}:{after}", text, source_url))

    for index, child in enumerate(ab, 1):
        if control:
            control.checkpoint()
        name = _name(child)
        # A literal orig is the recorded form. Its reg attribute and a nested
        # image-only glyph cannot supply a missing Unicode transcription.
        if (
            not len(child)
            and (child.text or "").strip()
            and (name == "orig" or (name == "pc" and child.get("resp") == "handPunct"))
        ):
            parts.append(child.text or "")
        else:
            emit()
            after = index
            if name == "lb" and not len(child) and not (child.text or "").strip():
                line = child.get(_XML_ID, "")
            else:
                if child.find(f".//{_TEI}lb") is not None or name == "lb":
                    line = ""
                if name == "g" or (
                    name == "orig" and child.find(f"{_TEI}g") is not None
                ):
                    reason = "unresolved_glyph"
                elif name in {"choice", "app", "note", "ptr"}:
                    reason = "inline_apparatus_or_note"
                elif name == "title":
                    reason = "nonprose_or_unsupported_container"
                else:
                    reason = "unsupported_inline"
                omissions[reason].setdefault(name, []).append(index)
        parts.append(child.tail or "")
    emit()
    # Group repeated omissions so a dense witness still has a readable preview.
    for reason, positions in omissions.items():
        excluded.append({"id": block, "reason": reason, "children": positions})


def parse_tei_root(raw: bytes) -> ET.Element:
    """Decode and parse one bounded TEI P5 witness without DTD or entities."""
    try:
        document = raw.decode("utf-8-sig")
        if "\0" in document or has_xml_dtd_or_entity(document):
            raise ExternalError("external_offline_format")
        root = parse_xml_bounded(document, insert_comments=True, insert_pis=True)
    except (UnicodeError, ET.ParseError):
        raise ExternalError("external_offline_format") from None
    if root.tag != _TEI + "TEI" or any(
        len(value) > 128 or "/" in value
        for item in root.iter()
        if (value := item.get(_XML_ID))
    ):
        raise ExternalError("external_offline_format")
    return root


def extract_witness_body(
    root: ET.Element,
    source_url: str,
    control: DownloadControl | None,
    *,
    allow_p_blocks: bool = False,
) -> tuple[list[Unit], list[dict[str, Any]]]:
    """Extract contiguous Unicode text units from ``text/body/div/ab`` blocks.

    When ``allow_p_blocks`` is True (used by DMCT witnesses), ``div/p`` blocks
    are also accepted and receive a deterministic positional locator when
    ``xml:id`` is omitted.
    """
    text = _one(root, "t:text")
    body = _one(text, "t:body")
    units: list[Unit] = []
    excluded: list[dict[str, Any]] = []
    blocks: set[str] = set()

    def walk(parent: ET.Element, locator: str) -> None:
        if (parent.text or "").strip() or any(
            (item.tail or "").strip() for item in parent
        ):
            excluded.append({"id": locator, "reason": "text_outside_units"})
        for index, child in enumerate(parent, 1):
            if control:
                control.checkpoint()
            name = _name(child)
            child_id = child.get(_XML_ID) or f"{locator}/{name}[{index}]"
            if child is body or (parent is body and name == "div"):
                walk(child, child_id)
            elif parent.tag == _TEI + "div" and name == "ab":
                block = child.get(_XML_ID, "")
                if not block.strip() or block in blocks:
                    raise ExternalError("external_offline_format")
                blocks.add(block)
                _block(child, block, source_url, units, excluded, control)
            elif allow_p_blocks and parent.tag == _TEI + "div" and name == "p":
                block = (child.get(_XML_ID) or "").strip() or f"{locator}/p[{index}]"
                if block in blocks:
                    raise ExternalError("external_offline_format")
                blocks.add(block)
                _block(child, block, source_url, units, excluded, control)
            else:
                excluded.append(
                    {"id": child_id, "reason": "nonprose_or_unsupported_container"}
                )

    walk(text, "text")
    if not blocks:
        raise ExternalError("external_offline_format")
    if not units and not excluded:
        raise ExternalError("external_offline_empty")
    return units, excluded


def witness(
    raw: bytes, id_: str, filename: str, control: DownloadControl | None
) -> Download:
    """Keep only contiguous, directly encoded text in a witness body."""
    if (len(raw), zlib.crc32(raw)) != _MEMBERS.get(filename):
        raise ExternalError("external_offline_format")
    root = parse_tei_root(raw)
    heading = _one(root, "t:teiHeader/t:fileDesc/t:titleStmt/t:title[@type='simple']")
    title = (heading.text or "").strip()
    if not title or len(heading):
        raise ExternalError("external_offline_format")
    units, excluded = extract_witness_body(root, _SOURCE, control)
    work, _, label = filename.removesuffix(".xml").partition("-")
    return Download(
        "dunhuang",
        id_,
        title,
        f"{_EDITION} · {_DOI}",
        tuple(units),
        ((_SOURCE, raw),),
        {
            "source_file": filename,
            "source_title": title,
            "source_work_id": work,
            "witness_label": label,
            "source_revision": _DOI,
            "revision_verification": "filename_size_crc32",
            "layer": "witness_fragments",
            "policy": "direct_unicode_no_reconstruction",
            "attribution": _ATTRIBUTION,
            "availability": (
                f"{_ATTRIBUTION}\nZenodo · CC BY 4.0\nREADME · CC BY-SA 4.0"
            ),
            "excluded": excluded,
        },
    )
