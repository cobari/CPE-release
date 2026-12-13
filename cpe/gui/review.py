"""Local persistence for selected candidates and saved search conditions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from cpe.export.run_file import inputs_section
from cpe.gui.service import Library
from cpe.match.engine import Settings
from cpe.normalize.options import options_from_mapping

STATUSES = ("unreviewed", "keep", "exclude")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
BACKUP_SCHEMA = "cpe.review-backup/1"
MAX_BACKUP_ITEMS = 10_000
MAX_QUERY_CHARS = 200
MAX_NOTE_CHARS = 20_000
MAX_ID_CHARS = 128
SUMMARY_RESULT_FIELDS = (
    "title",
    "text_id",
    "link",
    "segment",
    "edges",
    "citation",
    "evidence_scope",
)
REFERENCE_FIELDS = (
    "id",
    "result_id",
    "text_id",
    "title",
    "link",
    "era",
    "group",
    "kind",
    "evidence_scope",
    "citation",
)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fingerprint(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def library_fingerprint(library: Library) -> str:
    entries = inputs_section([text.local for text in library.texts])
    for entry, text in zip(entries, library.texts, strict=True):
        try:
            entry["path"] = text.local.path.resolve().as_posix()
        except OSError:
            entry["path"] = text.local.path.as_posix()
        entry["era"] = text.era
    return fingerprint({"texts": entries, "skipped": library.skipped})


def capture_settings(settings: Settings) -> dict[str, Any]:
    return settings.to_mapping()


def restore_settings(data: dict[str, Any]) -> Settings:
    return Settings(
        sentence_delimiters=frozenset(data["sentence_delimiters"]),
        clause_delimiters=frozenset(data["clause_delimiters"]),
        state_limit=data["state_limit"],
        result_limit=data["result_limit"],
        long_segment_threshold=data["long_segment_threshold"],
        normalization=options_from_mapping(data["normalization"]),
    )


def candidate(
    snapshot: Mapping[str, Any], row: dict[str, Any], *, local: bool
) -> dict[str, Any]:
    if local:
        result = row
    else:
        result = {key: row[key] for key in REFERENCE_FIELDS if key in row}
        citation = result.get("citation")
        if isinstance(citation, Mapping):
            cleaned = {
                key: value
                for key, value in citation.items()
                if isinstance(key, str) and isinstance(value, (str, int, float, bool))
            }
            if cleaned:
                result["citation"] = cleaned
            else:
                result.pop("citation", None)
        elif "citation" in result:
            result.pop("citation", None)
    query = {
        key: snapshot["query"][key]
        for key in (
            "mode",
            "query",
            "first",
            "second",
            "expression",
            "pattern_file",
            "site",
            "item",
            "database",
        )
        if key in snapshot["query"]
    }
    provenance: dict[str, Any] = {}
    if local:
        provenance = {
            key: snapshot[key]
            for key in (
                "normalization",
                "settings",
                "engine_version",
                "pattern_file_sha256",
            )
            if key in snapshot
        }
        provenance["inputs"] = [
            entry
            for entry in snapshot.get("inputs", ())
            if entry["text_id"] == row.get("text_id")
        ]
    return {
        "source_id": snapshot["source_id"],
        "snapshot_id": snapshot["snapshot_id"],
        "query": query,
        "reference_only": not local,
        "result": result,
        "provenance": provenance,
    }


def candidate_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Strip heavy record/provenance payloads for paginated list rendering."""
    raw_result = item.get("result")
    result = (
        {key: raw_result[key] for key in SUMMARY_RESULT_FIELDS if key in raw_result}
        if isinstance(raw_result, Mapping)
        else {}
    )
    return {
        "id": item["id"],
        "source_id": item.get("source_id", ""),
        "query": item.get("query", {}),
        "reference_only": bool(item.get("reference_only", False)),
        "status": item.get("status", "unreviewed"),
        "note": item.get("note", ""),
        "result": result,
    }


class ReviewStore:
    """Atomic per-item writes shared by desktop windows using the same profile."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @contextmanager
    def _connect(
        self, *, write: bool = False, filters: bool = False
    ) -> Iterator[sqlite3.Connection | None]:
        if not write and not self.path.is_file():
            yield None
            return
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            if write:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS review (
                       id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                       status TEXT NOT NULL DEFAULT 'unreviewed',
                       note TEXT NOT NULL DEFAULT ''
                    )"""
                )
            if write or filters:
                connection.create_function("review_source", 1, self._legacy_source)
                connection.create_function("review_terms", 1, self._legacy_terms)
                connection.create_function("review_fold", 1, str.casefold)
                self._prepare_filters(connection)
                # SQLite indexes implicitly end in rowid. A kind-only prefix
                # preserves insertion order across different sources and statuses.
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS review_kind ON review(kind)"
                )
            yield connection

    @staticmethod
    def _prepare_filters(connection: sqlite3.Connection) -> None:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review)")}
        if "search_terms" in columns:
            return
        # Take the writer lock before checking a second time. Another window
        # may have migrated while this connection waited to acquire it.
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review)")}
        if "search_terms" not in columns:
            connection.execute("ALTER TABLE review ADD COLUMN source_id TEXT")
            connection.execute("ALTER TABLE review ADD COLUMN search_terms TEXT")
            connection.execute(
                "UPDATE review SET source_id = review_source(payload),"
                " search_terms = review_terms(payload)"
            )
            connection.execute(
                "CREATE INDEX review_kind_source_status"
                " ON review (kind, source_id, status)"
            )
        connection.commit()

    def put(self, id_: str, kind: str, payload: dict[str, Any]) -> None:
        with self._connect(write=True) as connection:
            assert connection is not None
            connection.execute(
                "INSERT OR IGNORE INTO review"
                " (id, kind, payload, source_id, search_terms)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    id_,
                    kind,
                    _json(payload),
                    self._source_id(payload),
                    self._terms(payload),
                ),
            )

    def items(self, kind: str, ids: list[str] | None = None) -> list[dict[str, Any]]:
        with self._connect() as connection:
            if connection is None:
                return []
            return self._items(connection, kind, ids)

    @staticmethod
    def _items(
        connection: sqlite3.Connection, kind: str, ids: list[str] | None = None
    ) -> list[dict[str, Any]]:
        query = "SELECT id, payload, status, note FROM review WHERE kind = ?"
        args = [kind]
        if ids is not None:
            query += " AND id IN (" + ",".join("?" for _ in ids) + ")"
            args.extend(ids)
        records = connection.execute(query + " ORDER BY rowid DESC", args)
        return [
            {**json.loads(payload), "id": id_, "status": status, "note": note}
            for id_, payload, status, note in records
        ]

    def count(self, kind: str) -> int:
        if kind not in ("candidate", "search"):
            raise ValueError("invalid review kind")
        with self._connect() as connection:
            if connection is None:
                return 0
            row = connection.execute(
                "SELECT COUNT(*) FROM review WHERE kind = ?", (kind,)
            ).fetchone()
            return int(row[0]) if row is not None else 0

    def sources(self, kind: str) -> list[str]:
        if kind not in ("candidate", "search"):
            raise ValueError("invalid review kind")
        with self._connect(filters=True) as connection:
            if connection is None:
                return []
            return self._sources(connection, kind)

    @staticmethod
    def _sources(connection: sqlite3.Connection, kind: str) -> list[str]:
        return [
            value
            for (value,) in connection.execute(
                "SELECT source_id AS source FROM review WHERE kind=? AND source_id > ''"
                " UNION SELECT review_source(payload) AS source FROM review"
                " WHERE kind = ? AND source_id IS NULL AND review_source(payload) != ''"
                " ORDER BY source",
                (kind, kind),
            )
        ]

    @staticmethod
    def _source_id(payload: Mapping[str, Any]) -> str:
        source = payload.get("source_id")
        return source if isinstance(source, str) else ""

    @classmethod
    def _legacy_source(cls, payload: str) -> str:
        return cls._source_id(json.loads(payload))

    @classmethod
    def _legacy_terms(cls, payload: str) -> str:
        return cls._terms(json.loads(payload))

    @staticmethod
    def _terms(payload: Mapping[str, Any]) -> str:
        fragments: list[str] = []
        source = ReviewStore._source_id(payload)
        if source:
            fragments.append(source)
        result = payload.get("result")
        if isinstance(result, Mapping):
            for key in ("title", "text_id", "segment"):
                val = result.get(key)
                if isinstance(val, str) and val:
                    fragments.append(val)
            citation = result.get("citation")
            if isinstance(citation, Mapping):
                fragments.extend(
                    val for val in citation.values() if isinstance(val, str) and val
                )
        query_obj = payload.get("query")
        if isinstance(query_obj, str) and query_obj:
            fragments.append(query_obj)
        elif isinstance(query_obj, Mapping):
            fragments.extend(
                val for val in query_obj.values() if isinstance(val, str) and val
            )
        return _json([fragment.casefold() for fragment in fragments])

    def page(
        self,
        kind: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_SIZE,
        source: str = "",
        status: str = "",
        has_note: bool = False,
        query: str = "",
    ) -> tuple[list[dict[str, Any]], int]:
        if (
            kind not in ("candidate", "search")
            or offset < 0
            or not 1 <= limit <= MAX_PAGE_SIZE
            or (status and status not in STATUSES)
            or not isinstance(source, str)
            or not isinstance(has_note, bool)
            or not isinstance(query, str)
            or len(query) > MAX_QUERY_CHARS
        ):
            raise ValueError("invalid review page request")
        with self._connect(filters=True) as connection:
            if connection is None:
                return [], 0
            connection.execute("BEGIN")
            entries, total, _ = self._page(
                connection, kind, offset, limit, source, status, has_note, query
            )
            return entries, total

    @staticmethod
    def _page(
        connection: sqlite3.Connection,
        kind: str,
        offset: int,
        limit: int,
        source: str,
        status: str,
        has_note: bool,
        query: str,
        *,
        clamp: bool = False,
    ) -> tuple[list[dict[str, Any]], int, int]:
        where = " FROM review WHERE kind = ?"
        args = [kind]
        if source:
            where += (
                " AND (source_id = ? OR"
                " (source_id IS NULL AND review_source(payload) = ?))"
            )
            args.extend((source, source))
        if status:
            where += " AND status = ?"
            args.append(status)
        if has_note:
            where += " AND note != ''"
        matched = None
        if needle := query.strip().casefold():
            # Stored terms use canonical JSON. The escaped substring is a cheap
            # necessary condition only, since separators can also match.
            where += (
                " AND ((note != '' AND instr(review_fold(note), ?) > 0)"
                " OR ((search_terms IS NULL OR instr(search_terms, ?) > 0)"
                " AND EXISTS (SELECT 1 FROM json_each("
                " COALESCE(search_terms, review_terms(payload)))"
                " WHERE instr(value, ?) > 0)))"
            )
            args.extend((needle, _json(needle)[1:-1], needle))
            matched = [
                row[0]
                for row in connection.execute(
                    "SELECT rowid" + where + " ORDER BY rowid DESC", args
                )
            ]
            total = len(matched)
        else:
            (total,) = connection.execute("SELECT COUNT(*)" + where, args).fetchone()
        if clamp and total > 0 and offset >= total:
            offset = ((total - 1) // limit) * limit
        if offset >= total:
            return [], total, offset
        if matched is not None:
            keys = matched[offset : offset + limit]
            records = connection.execute(
                "SELECT id, payload, status, note FROM review WHERE rowid IN ("
                + ",".join("?" for _ in keys)
                + ") ORDER BY rowid DESC",
                keys,
            )
        else:
            records = connection.execute(
                "SELECT id, payload, status, note"
                + where
                + " ORDER BY rowid DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )
        entries = [
            {**json.loads(payload), "id": id_, "status": st, "note": note}
            for id_, payload, st, note in records
        ]
        if kind == "candidate":
            entries = [candidate_summary(entry) for entry in entries]
        return entries, total, offset

    def notebook_page(
        self,
        offset: int,
        limit: int,
        source: str,
        status: str,
        has_note: bool,
        query: str,
    ) -> dict[str, Any]:
        """Read one candidate page and its filter controls in the same snapshot."""
        candidates: list[dict[str, Any]] = []
        searches: list[dict[str, Any]] = []
        sources: list[str] = []
        total = unfiltered = 0
        with self._connect(filters=True) as connection:
            if connection is not None:
                connection.execute("BEGIN")
                candidates, total, offset = self._page(
                    connection,
                    "candidate",
                    offset,
                    limit,
                    source,
                    status,
                    has_note,
                    query,
                    clamp=True,
                )
                sources = self._sources(connection, "candidate")
                searches = self._items(connection, "search")
                unfiltered = total
                if source or status or has_note or query.strip():
                    (unfiltered,) = connection.execute(
                        "SELECT COUNT(*) FROM review WHERE kind = 'candidate'"
                    ).fetchone()
        return {
            "candidates": candidates,
            "total_candidates": total,
            "unfiltered_candidates": unfiltered,
            "sources": sources,
            "offset": offset,
            "limit": limit,
            "searches": searches,
        }

    def export_backup(self) -> dict[str, Any]:
        """Return every saved candidate and search in chronological order."""
        candidates: list[dict[str, Any]] = []
        searches: list[dict[str, Any]] = []
        with self._connect() as connection:
            if connection is not None:
                rows = connection.execute(
                    "SELECT id, kind, payload, status, note FROM review"
                    " ORDER BY rowid ASC"
                )
                for id_, kind, payload, st, note in rows:
                    entry = {
                        **json.loads(payload),
                        "id": id_,
                        "status": st,
                        "note": note,
                    }
                    if kind == "candidate":
                        candidates.append(entry)
                    elif kind == "search":
                        searches.append(entry)
        return {
            "schema": BACKUP_SCHEMA,
            "candidates": candidates,
            "searches": searches,
        }

    @staticmethod
    def _validate_backup_entry(
        entry: Any, kind: str
    ) -> tuple[str, str, str, str, str, str, str]:
        if not isinstance(entry, Mapping):
            raise ValueError("backup entry must be an object")
        id_ = entry.get("id")
        if not isinstance(id_, str) or not id_ or len(id_) > MAX_ID_CHARS:
            raise ValueError("invalid backup entry id")
        st = entry.get("status", "unreviewed")
        if not isinstance(st, str) or st not in STATUSES:
            raise ValueError("invalid backup entry status")
        note = entry.get("note", "")
        if not isinstance(note, str) or len(note) > MAX_NOTE_CHARS:
            raise ValueError("invalid backup entry note")
        if kind == "candidate":
            if (
                not isinstance(entry.get("source_id"), str)
                or not isinstance(entry.get("result"), Mapping)
                or not isinstance(entry.get("provenance"), Mapping)
                or not isinstance(entry.get("query"), (Mapping, str))
                or not isinstance(entry.get("snapshot_id", ""), str)
                or not isinstance(entry.get("reference_only", False), bool)
            ):
                raise ValueError("invalid candidate backup entry")
        else:
            if (
                not isinstance(entry.get("sources"), list)
                or not isinstance(entry.get("options"), Mapping)
                or not isinstance(entry.get("settings"), Mapping)
                or not isinstance(entry.get("query"), Mapping)
            ):
                raise ValueError("invalid search backup entry")
        payload = {k: v for k, v in entry.items() if k not in ("id", "status", "note")}
        return (
            id_,
            kind,
            _json(payload),
            st,
            note,
            ReviewStore._source_id(payload),
            ReviewStore._terms(payload),
        )

    def import_backup(self, data: Any, *, mode: str = "merge") -> dict[str, int]:
        """Validate and import a review backup archive atomically."""
        if mode not in ("merge", "replace"):
            raise ValueError("invalid import mode")
        if not isinstance(data, Mapping) or data.get("schema") != BACKUP_SCHEMA:
            raise ValueError("invalid review backup schema")
        raw_candidates = data.get("candidates")
        raw_searches = data.get("searches")
        if not isinstance(raw_candidates, list) or not isinstance(raw_searches, list):
            raise ValueError("invalid backup lists")
        if len(raw_candidates) + len(raw_searches) > MAX_BACKUP_ITEMS:
            raise ValueError("review backup exceeds item limit")

        rows = [
            *(
                self._validate_backup_entry(item, "candidate")
                for item in raw_candidates
            ),
            *(self._validate_backup_entry(item, "search") for item in raw_searches),
        ]
        added_candidates = 0
        skipped_candidates = 0
        added_searches = 0
        skipped_searches = 0
        with self._connect(write=True) as connection:
            assert connection is not None
            if mode == "replace":
                connection.execute("DELETE FROM review")
            for row in rows:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO review"
                    " (id, kind, payload, status, note, source_id, search_terms)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
                inserted = cursor.rowcount == 1
                if row[1] == "candidate":
                    if inserted:
                        added_candidates += 1
                    else:
                        skipped_candidates += 1
                else:
                    if inserted:
                        added_searches += 1
                    else:
                        skipped_searches += 1
        return {
            "added_candidates": added_candidates,
            "skipped_candidates": skipped_candidates,
            "added_searches": added_searches,
            "skipped_searches": skipped_searches,
        }

    def update(self, id_: str, status: str, note: str) -> bool:
        with self._connect() as connection:
            return (
                connection is not None
                and connection.execute(
                    "UPDATE review SET status = ?, note = ?"
                    " WHERE id = ? AND kind = 'candidate'",
                    (status, note, id_),
                ).rowcount
                == 1
            )

    def remove(self, id_: str) -> bool:
        with self._connect() as connection:
            return (
                connection is not None
                and connection.execute(
                    "DELETE FROM review WHERE id = ?", (id_,)
                ).rowcount
                == 1
            )
