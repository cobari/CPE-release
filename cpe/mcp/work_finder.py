"""Look up the desktop's curated guide of works by title, without network access."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from cpe.docusky.adapter import SOURCE_PREFIX, TEMPLE
from cpe.gui.work_finder import CURATED_WORKS, OnlineMatch, WorkFinderEntry

SCOPE_NOTE = (
    "A curated guide to selected works and collections, not a search of the "
    "databases. A work missing here may still be held by a source, and a listed "
    "source may hold only part of a work. Check each note and get_source_details."
)
# The tool that continues each import the desktop guide points to.
_IMPORT_TOOLS = {
    "ctp": 'import_remote_release(provider="ctp")',
    "ndl": 'preview_import(provider="ndl")',
    "release_local": "import_local_release",
}
_I18N = Path(__file__).resolve().parents[1] / "gui" / "i18n"


@lru_cache(maxsize=1)
def _catalogs() -> dict[str, dict[str, str]]:
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(_I18N.glob("*.json"))
    }


def _folded(text: str) -> str:
    """Letters and digits only, without case or accents, for title lookup.

    This compares catalogue titles. It never touches source text.
    """
    decomposed = unicodedata.normalize("NFKD", text).casefold().replace("đ", "d")
    return unicodedata.normalize(
        "NFC", "".join(char for char in decomposed if char.isalnum())
    )


@lru_cache(maxsize=1)
def _index() -> tuple[tuple[WorkFinderEntry, tuple[str, ...], tuple[str, ...]], ...]:
    catalogs = _catalogs().values()
    return tuple(
        (
            work,
            tuple(_folded(labels[work.title_key]) for labels in catalogs),
            tuple(_folded(labels[work.summary_key]) for labels in catalogs),
        )
        for work in CURATED_WORKS
    )


def _online(
    match: OnlineMatch, labels: dict[str, str], enabled: Callable[[str], bool]
) -> dict[str, Any]:
    source_id = match.source
    options: dict[str, str] = {}
    if match.site:
        options["historydb_site"] = match.site
    if match.collection:
        options[f"{match.source}_collection"] = match.collection
    if match.database and match.database != TEMPLE.database:
        source_id = SOURCE_PREFIX + match.database
    return {
        "source_id": source_id,
        "name": labels[f"source.{match.source}"],
        "options": options,
        "note": labels[match.note_key],
        "enabled": enabled(source_id),
    }


def find_works(query: str, enabled: Callable[[str], bool]) -> dict[str, Any]:
    """Works whose title, then whose description, contains ``query``.

    Titles are compared in all six interface languages, so a Hanja, Korean or
    romanized title reaches the same entry. The catalogues give original titles
    in traditional characters, so a simplified title usually matches nothing.
    An empty query lists all.
    """
    wanted = _folded(query)
    labels = _catalogs()["en"]
    by_title: list[dict[str, Any]] = []
    by_summary: list[dict[str, Any]] = []
    for work, titles, summaries in _index():
        if not query.strip() or (wanted and any(wanted in title for title in titles)):
            found, matched = by_title, "title"
        elif wanted and any(wanted in summary for summary in summaries):
            found, matched = by_summary, "summary"
        else:
            continue
        found.append(
            {
                "id": work.work_id,
                "title": labels[work.title_key],
                "matched_in": matched if query.strip() else None,
                "category": labels[work.category_key],
                "summary": labels[work.summary_key],
                "online": [_online(item, labels, enabled) for item in work.online],
                "releases": [
                    {
                        "provider": "portal",
                        "identifier": identifier,
                        "title": labels[f"release.ds.{identifier}"],
                    }
                    for identifier in work.releases
                ],
                "imports": [
                    {
                        "label": labels[f"work_finder.external.{code}"],
                        "tool": _IMPORT_TOOLS[code],
                    }
                    for code in work.external_imports
                ],
            }
        )
    return {"items": [*by_title, *by_summary], "scope_note": SCOPE_NOTE}
