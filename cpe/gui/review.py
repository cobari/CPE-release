"""Local persistence for selected candidates and saved search conditions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import threading
import time
import weakref
from collections.abc import Generator, Iterator, Mapping
from contextlib import closing, contextmanager
from itertools import chain
from pathlib import Path
from typing import Any

from cpe.export.run_file import inputs_section
from cpe.gui import review_backup
from cpe.gui.service import Library
from cpe.local.paths import resolve_path
from cpe.match.engine import Settings
from cpe.normalize.options import options_from_mapping
from cpe.sources import LOCAL_SOURCE_IDS

STATUSES = ("unreviewed", "keep", "exclude")
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
BACKUP_SCHEMA = review_backup.SCHEMA
MAX_BACKUP_ITEMS = 10_000
_BackupRow = tuple[str, str, str, str, str, str, str, str, str]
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
    resolved: dict[Path, str] = {}
    for entry, text in zip(entries, library.texts, strict=True):
        path = text.local.path
        posix = resolved.get(path)
        if posix is None:
            try:
                posix = resolve_path(path).as_posix()
            except OSError:
                posix = path.as_posix()
            resolved[path] = posix
        entry["path"] = posix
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


def _reference_result(row: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: row[key] for key in REFERENCE_FIELDS if key in row}
    citation = result.pop("citation", None)
    if isinstance(citation, Mapping):
        cleaned = {
            key: value
            for key, value in citation.items()
            if isinstance(key, str) and isinstance(value, (str, int, float, bool))
        }
        if cleaned:
            result["citation"] = cleaned
    return result


def candidate(
    snapshot: Mapping[str, Any], row: dict[str, Any], *, local: bool
) -> dict[str, Any]:
    result = row if local else _reference_result(row)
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


def is_reference_only(item: Mapping[str, Any]) -> bool:
    """Default an absent reference flag to full text only for known local slots."""
    value = item.get("reference_only")
    if isinstance(value, bool):
        return value
    return item.get("source_id") not in LOCAL_SOURCE_IDS


def project_candidate(item: Mapping[str, Any]) -> dict[str, Any]:
    """Return a read copy enforcing reference-only fields without mutating storage."""
    reference_only = is_reference_only(item)
    projected = dict(item)
    projected["reference_only"] = reference_only
    if reference_only:
        raw_result = item.get("result")
        projected["result"] = (
            _reference_result(raw_result) if isinstance(raw_result, Mapping) else {}
        )
    return projected


def candidate_export_panel(item: Mapping[str, Any]) -> dict[str, Any]:
    """Project one saved candidate without modifying the restored notebook."""
    # Older backups can omit the snapshot ID and reference flag. Leave the
    # ID blank and infer a full row only for a known local slot.
    source = item["source_id"]
    reference_only = is_reference_only(item)
    result = item["result"]
    row = _reference_result(result) if reference_only else dict(result)
    row["review"] = {
        "id": item["id"],
        "status": item["status"],
        "note": item["note"],
        "reference_only": reference_only,
    }
    return {
        # Entries saved by the first versions have no provenance.
        **(item.get("provenance") or {}),
        "source_id": source,
        "snapshot_id": item.get("snapshot_id", ""),
        "query": item["query"],
        "rows": [row],
    }


def _saved_input(item: Mapping[str, Any], text_id: Any) -> dict[str, str]:
    """Project only the recorded path and source of one identified local text."""
    if (
        item.get("source_id") not in LOCAL_SOURCE_IDS
        or item.get("reference_only")
        or not isinstance(text_id, str)
        or not text_id.strip()
    ):
        return {}
    provenance = item.get("provenance")
    inputs = provenance.get("inputs") if isinstance(provenance, Mapping) else None
    if not isinstance(inputs, list):
        return {}
    matches = [
        entry
        for entry in inputs
        if isinstance(entry, Mapping) and entry.get("text_id") == text_id
    ]
    if len(matches) != 1:
        return {}
    return {
        key: value
        for key in ("path", "source")
        if isinstance(value := matches[0].get(key), str) and value.strip()
    }


def candidate_summary(item: dict[str, Any]) -> dict[str, Any]:
    """Strip heavy record/provenance payloads for paginated list rendering."""
    raw_result = item.get("result")
    reference_only = is_reference_only(item)
    if isinstance(raw_result, Mapping):
        filtered = _reference_result(raw_result) if reference_only else raw_result
        result = {
            key: filtered[key] for key in SUMMARY_RESULT_FIELDS if key in filtered
        }
    else:
        result = {}
    summary = {
        "id": item["id"],
        "source_id": item.get("source_id", ""),
        "query": item.get("query", {}),
        "reference_only": reference_only,
        "status": item.get("status", "unreviewed"),
        "note": item.get("note", ""),
        "result": result,
    }
    if saved_input := _saved_input(item, result.get("text_id")):
        summary["saved_input"] = saved_input
    return summary


_FTS_FRAGMENT_SEPARATOR = "\x1f"
# Some SQLite builds end FTS5 trigram tokenizing at the first NUL, so text
# after it would be missing from review_fts and NUL-free queries would miss
# the row. Indexed text maps NUL to the fragment separator; the exact instr
# checks in _page_where still decide every match. A database whose
# user_version is below this value may hold entries indexed before the
# mapping and is reindexed once by an FTS build.
_FTS_INDEX_VERSION = 1


def _fts_index_text(value: str) -> str:
    return value.replace("\x00", _FTS_FRAGMENT_SEPARATOR)


_SQLITE_TIMEOUT_SECONDS = 5.0
_SQLITE_BUSY_TIMEOUT_MS = 5_000


def _is_readonly_sqlite_error(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) == getattr(
        sqlite3, "SQLITE_READONLY", 8
    ):
        return True
    return "readonly" in str(error).lower()


def _detect_fts5_trigram() -> bool:
    """Return True when the local SQLite build supports FTS5 trigram tables."""
    try:
        with closing(sqlite3.connect(":memory:")) as connection:
            connection.execute(
                "CREATE VIRTUAL TABLE _probe USING fts5("
                "terms, note, tokenize='trigram case_sensitive 1')"
            )
    except sqlite3.Error:
        return False
    return True


_FTS5_TRIGRAM_SUPPORTED = _detect_fts5_trigram()


def _close_connection_box(box: list[sqlite3.Connection | None]) -> None:
    """Close the stored SQLite connection without retaining a cycle to ReviewStore."""
    connection = box[0]
    box[0] = None
    if connection is not None:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def _fts5_phrase(needle: str) -> str:
    return '"' + needle.replace('"', '""') + '"'


def is_damaged_error(error: BaseException) -> bool:
    """True when SQLite could read the file but not as a sound database."""
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(code, int) and code & 0xFF in (
        sqlite3.SQLITE_CORRUPT,
        sqlite3.SQLITE_NOTADB,
    )


class ReviewConflict(Exception):
    """The entry holds a status or note the caller has not shown."""

    def __init__(self, status: str, note: str) -> None:
        super().__init__("review entry changed")
        self.status = status
        self.note = note


class ReviewStore:
    """Atomic per-item writes shared by desktop windows using the same profile."""

    _REQUIRED_COLUMNS = frozenset(
        {"source_id", "search_terms", "note_folded", "fts_synced"}
    )
    _REQUIRED_INDEXES = frozenset(
        {"review_kind", "review_kind_source_status", "review_unsynced"}
    )
    _LEGACY_TRIGGERS = frozenset({"review_au_legacy_note", "review_au_legacy_payload"})

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn_box: list[sqlite3.Connection | None] = [None]
        self._connection: sqlite3.Connection | None = None
        self._connection_identity: tuple[int, int, int] | None = None
        self._filters_ready = False
        self._has_filter_columns = True
        self._fts_available = False
        # Fixed for the store's lifetime: the write-path schema recheck in
        # _connect must migrate toward the same trigger set every time.
        self._use_fts = _FTS5_TRIGRAM_SUPPORTED
        # schema_version seen when this connection last verified the schema;
        # None forces the next write to verify again.
        self._schema_version: int | None = None
        self._write_generation = 0
        self._notebook_cache: (
            tuple[tuple[int, int], tuple[str, ...], str, int] | None
        ) = None
        self._finalizer = weakref.finalize(self, _close_connection_box, self._conn_box)

    def __enter__(self) -> ReviewStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the persistent SQLite connection and clear cached metadata."""
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        connection = self._connection
        self._connection = None
        self._conn_box[0] = None
        self._connection_identity = None
        self._filters_ready = False
        self._has_filter_columns = True
        self._fts_available = False
        self._schema_version = None
        self._notebook_cache = None
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass

    def _note_local_write(self) -> None:
        self._write_generation += 1
        self._notebook_cache = None

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, int, int] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_dev, st.st_ino, st.st_ctime_ns if st.st_ino == 0 else 0)

    def _open_unlocked(self) -> sqlite3.Connection:
        # isolation_level=None keeps transactions explicit so read snapshots are
        # always closed before returning and never block concurrent windows.
        connection = sqlite3.connect(
            self.path,
            timeout=_SQLITE_TIMEOUT_SECONDS,
            check_same_thread=False,
            isolation_level=None,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
            connection.create_function("review_source", 1, self._legacy_source)
            connection.create_function("review_terms", 1, self._legacy_terms)
            connection.create_function("review_fold", 1, str.casefold)
        except BaseException:
            connection.close()
            raise
        self._connection = connection
        self._conn_box[0] = connection
        self._connection_identity = self._file_identity(self.path)
        self._filters_ready = False
        self._has_filter_columns = True
        self._fts_available = False
        self._schema_version = None
        self._notebook_cache = None
        return connection

    @contextmanager
    def _connect(
        self,
        *,
        write: bool = False,
        create: bool = False,
        filters: bool = False,
    ) -> Iterator[sqlite3.Connection | None]:
        with self._lock:
            identity = self._file_identity(self.path)
            if self._connection is not None and (
                identity is None or identity != self._connection_identity
            ):
                self._close_unlocked()
            if identity is None:
                if not (write and create):
                    self._notebook_cache = None
                    yield None
                    return
                self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = self._connection
            if connection is None:
                connection = self._open_unlocked()
            try:
                if (write and create) and not self._filters_ready:
                    self._filters_ready = self._ensure_schema(
                        connection, create_table=True, allow_readonly=False
                    )
                elif filters and not self._filters_ready:
                    self._filters_ready = self._ensure_schema(
                        connection, create_table=False, allow_readonly=not write
                    )
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                self._close_unlocked()
                raise
            if write:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    if self._filters_ready:
                        # Another window running a different SQLite build may
                        # have swapped the triggers since this store verified
                        # them. A non-FTS store would then fail to prepare
                        # UPDATE/DELETE on review; an FTS store would insert
                        # into review_fts over rowids orphaned meanwhile.
                        (version,) = connection.execute(
                            "PRAGMA schema_version"
                        ).fetchone()
                        if version != self._schema_version:
                            self._migrate_locked(connection, create_table=create)
                    yield connection
                    if connection.in_transaction:
                        connection.commit()
                except BaseException:
                    if connection.in_transaction:
                        connection.rollback()
                    self._notebook_cache = None
                    # A rolled-back migration leaves the cached version ahead
                    # of the file; forget it so the next write verifies again.
                    self._schema_version = None
                    raise
            else:
                try:
                    yield connection
                finally:
                    if connection.in_transaction:
                        connection.rollback()

    def _schema_ready(
        self, connection: sqlite3.Connection, *, use_fts: bool
    ) -> tuple[bool, set[str]]:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review)")}
        if not columns or not self._REQUIRED_COLUMNS.issubset(columns):
            return False, columns
        objects = {
            (row[0], row[1]): row[2] or ""
            for row in connection.execute(
                "SELECT type, name, sql FROM sqlite_master"
                " WHERE type IN ('table', 'index', 'trigger')"
            )
        }
        if not all(("index", name) in objects for name in self._REQUIRED_INDEXES):
            return False, columns
        if not all(("trigger", name) in objects for name in self._LEGACY_TRIGGERS):
            return False, columns
        # SQLite compiles every trigger body into each UPDATE or DELETE on
        # review even when the WHEN clause is false. A body naming review_fts
        # therefore makes update() and remove() fail to prepare on a build
        # without FTS5 trigram, so the trigger set must match this build.
        fts_triggers = [
            ("trigger", "review_ad_fts") in objects,
            *(
                "review_fts" in objects[("trigger", name)]
                for name in self._LEGACY_TRIGGERS
            ),
        ]
        if use_fts:
            if ("table", "review_fts") not in objects or not all(fts_triggers):
                return False, columns
            (index_version,) = connection.execute("PRAGMA user_version").fetchone()
            if index_version < _FTS_INDEX_VERSION:
                return False, columns
        elif any(fts_triggers):
            return False, columns
        return True, columns

    @staticmethod
    def _install_triggers(connection: sqlite3.Connection, *, use_fts: bool) -> None:
        connection.execute("DROP TRIGGER IF EXISTS review_ad_fts")
        connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_note")
        connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_payload")
        fts_delete = (
            "DELETE FROM review_fts WHERE rowid = NEW.rowid;" if use_fts else ""
        )
        if use_fts:
            connection.execute(
                "CREATE TRIGGER review_ad_fts AFTER DELETE ON review BEGIN"
                " DELETE FROM review_fts WHERE rowid = OLD.rowid;"
                " END"
            )
        # Older clients update note or payload without toggling fts_synced.
        # Clearing note_folded/fts_synced forces exact UDF fallback reads until
        # the row is next written by a current client.
        connection.execute(
            "CREATE TRIGGER review_au_legacy_note AFTER UPDATE OF note ON review"
            " WHEN NEW.fts_synced IS OLD.fts_synced BEGIN"
            " UPDATE review SET note_folded = NULL, fts_synced = 0"
            " WHERE rowid = NEW.rowid;"
            f" {fts_delete}"
            " END"
        )
        connection.execute(
            "CREATE TRIGGER review_au_legacy_payload AFTER UPDATE OF payload ON review"
            " WHEN NEW.fts_synced IS OLD.fts_synced BEGIN"
            " UPDATE review SET"
            " source_id = CASE WHEN NEW.source_id IS OLD.source_id"
            " THEN NULL ELSE source_id END,"
            " search_terms = CASE WHEN NEW.search_terms IS OLD.search_terms"
            " THEN NULL ELSE search_terms END,"
            " fts_synced = 0"
            " WHERE rowid = NEW.rowid;"
            f" {fts_delete}"
            " END"
        )

    def _ensure_schema(
        self,
        connection: sqlite3.Connection,
        *,
        create_table: bool,
        allow_readonly: bool = False,
    ) -> bool:
        # Read the version before checking so a change another window makes
        # after the check leaves the cached value behind the file, never ahead
        # of it; the write path in _connect then verifies again.
        (version,) = connection.execute("PRAGMA schema_version").fetchone()
        ready, columns = self._schema_ready(connection, use_fts=self._use_fts)
        if ready:
            self._has_filter_columns = True
            self._fts_available = self._use_fts
            self._schema_version = version
            return True
        if not columns and not create_table:
            raise sqlite3.OperationalError("no such table: review")
        # Take the writer lock before checking a second time. Another window
        # may have migrated while this connection waited to acquire it.
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._migrate_locked(connection, create_table=create_table)
            connection.commit()
        except sqlite3.OperationalError as error:
            if connection.in_transaction:
                connection.rollback()
            self._schema_version = None
            if allow_readonly and _is_readonly_sqlite_error(error):
                self._fts_available = False
                self._has_filter_columns = self._REQUIRED_COLUMNS.issubset(columns)
                return False
            raise
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            self._schema_version = None
            raise
        self._has_filter_columns = True
        return True

    def _migrate_locked(
        self, connection: sqlite3.Connection, *, create_table: bool
    ) -> None:
        """Bring the schema to this store's shape; the caller holds the write lock."""
        use_fts = self._use_fts
        ready, columns = self._schema_ready(connection, use_fts=use_fts)
        if ready:
            self._fts_available = use_fts
            (self._schema_version,) = connection.execute(
                "PRAGMA schema_version"
            ).fetchone()
            return
        if not columns:
            if not create_table:
                raise sqlite3.OperationalError("no such table: review")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS review (
                   id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
                   status TEXT NOT NULL DEFAULT 'unreviewed',
                   note TEXT NOT NULL DEFAULT '',
                   source_id TEXT,
                   search_terms TEXT,
                   note_folded TEXT,
                   fts_synced INTEGER NOT NULL DEFAULT 0
                )"""
            )
        else:
            needs_backfill = False
            if "source_id" not in columns:
                connection.execute("ALTER TABLE review ADD COLUMN source_id TEXT")
                needs_backfill = True
            if "search_terms" not in columns:
                connection.execute("ALTER TABLE review ADD COLUMN search_terms TEXT")
                needs_backfill = True
            if "note_folded" not in columns:
                connection.execute("ALTER TABLE review ADD COLUMN note_folded TEXT")
                needs_backfill = True
            if "fts_synced" not in columns:
                connection.execute(
                    "ALTER TABLE review ADD COLUMN fts_synced"
                    " INTEGER NOT NULL DEFAULT 0"
                )
                needs_backfill = True
            if needs_backfill:
                # Drop legacy triggers before backfilling so updating note_folded
                # and derived columns does not clear fts_synced.
                connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_note")
                connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_payload")
                connection.execute(
                    "UPDATE review SET"
                    " source_id = COALESCE(source_id, review_source(payload)),"
                    " search_terms = COALESCE(search_terms, review_terms(payload)),"
                    " note_folded = COALESCE(note_folded, review_fold(note))"
                    " WHERE source_id IS NULL OR search_terms IS NULL"
                    " OR note_folded IS NULL"
                )
        # SQLite indexes implicitly end in rowid. A kind-only prefix
        # preserves insertion order across different sources and statuses.
        connection.execute("CREATE INDEX IF NOT EXISTS review_kind ON review(kind)")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS review_kind_source_status"
            " ON review (kind, source_id, status)"
        )
        # Partial index keeps the unindexed-legacy UNION branch O(1) when
        # all rows are synced to review_fts.
        connection.execute(
            "CREATE INDEX IF NOT EXISTS review_unsynced"
            " ON review (kind) WHERE fts_synced <= 0"
        )
        fts_table_exists = (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table'"
                " AND name = 'review_fts'"
            ).fetchone()
            is not None
        )
        if use_fts:
            if fts_table_exists:
                # Rows deleted while review_ad_fts was absent (a build without
                # FTS5 trigram had the database) leave index entries behind.
                # A later insert reusing that rowid would hit FTS5's unique
                # rowid and fail.
                connection.execute(
                    "DELETE FROM review_fts"
                    " WHERE rowid NOT IN (SELECT rowid FROM review)"
                )
            else:
                connection.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS review_fts USING fts5("
                    "terms, note, tokenize='trigram case_sensitive 1')"
                )
            connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_note")
            connection.execute("DROP TRIGGER IF EXISTS review_au_legacy_payload")
            connection.execute(
                "UPDATE review SET"
                " source_id = COALESCE(source_id, review_source(payload)),"
                " search_terms = COALESCE(search_terms, review_terms(payload)),"
                " note_folded = COALESCE(note_folded, review_fold(note))"
                " WHERE source_id IS NULL OR search_terms IS NULL"
                " OR note_folded IS NULL"
            )
            (index_version,) = connection.execute("PRAGMA user_version").fetchone()
            if index_version < _FTS_INDEX_VERSION:
                # Entries indexed before NUL mapping may end at a NUL; queue
                # those rows for the reindex below. Canonical JSON stores NUL
                # in search_terms as the escape \u0000.
                connection.execute(
                    "UPDATE review SET fts_synced = 0 WHERE fts_synced > 0"
                    " AND (instr(note_folded, char(0)) > 0"
                    " OR instr(search_terms, '\\u0000') > 0"
                    " OR instr(search_terms, char(0)) > 0)"
                )
            # fts_synced <= 0 marks rows written without touching review_fts:
            # by older clients, by a build without FTS5 trigram, or before the
            # index existed. Their entries may be stale, so each is replaced;
            # a plain insert over a stale rowid fails.
            unsynced = connection.execute(
                "SELECT rowid, search_terms, note_folded FROM review"
                " WHERE fts_synced <= 0"
            ).fetchall()
            if unsynced:
                connection.executemany(
                    "DELETE FROM review_fts WHERE rowid = ?",
                    ((rowid,) for rowid, _, _ in unsynced),
                )
                connection.executemany(
                    "INSERT INTO review_fts (rowid, terms, note) VALUES (?, ?, ?)",
                    (
                        (
                            rowid,
                            self._fts_terms_from_fragments(json.loads(search_terms)),
                            _fts_index_text(note_folded or ""),
                        )
                        for rowid, search_terms, note_folded in unsynced
                    ),
                )
                connection.execute(
                    "UPDATE review SET fts_synced = 1 WHERE fts_synced <= 0"
                )
            self._install_triggers(connection, use_fts=True)
            if index_version < _FTS_INDEX_VERSION:
                connection.execute(f"PRAGMA user_version = {_FTS_INDEX_VERSION}")
        else:
            # review_fts itself stays: dropping a virtual table needs its
            # module, which this build lacks. Writes from this build leave
            # rows at fts_synced <= 0, so an FTS build reindexes them above.
            self._install_triggers(connection, use_fts=False)
        self._fts_available = use_fts
        (self._schema_version,) = connection.execute("PRAGMA schema_version").fetchone()
        self._note_local_write()

    def put(self, id_: str, kind: str, payload: dict[str, Any]) -> None:
        fragments = self._terms_list(payload)
        search_terms = _json(fragments)
        fts_terms = self._fts_terms_from_fragments(fragments)
        with self._connect(write=True, create=True, filters=True) as connection:
            assert connection is not None
            synced_value = 1 if self._fts_available else -1
            cursor = connection.execute(
                "INSERT OR IGNORE INTO review"
                " (id, kind, payload, source_id, search_terms,"
                "  note_folded, fts_synced)"
                " VALUES (?, ?, ?, ?, ?, '', ?)",
                (
                    id_,
                    kind,
                    _json(payload),
                    self._source_id(payload),
                    search_terms,
                    synced_value,
                ),
            )
            if cursor.rowcount == 1:
                if self._fts_available and cursor.lastrowid is not None:
                    connection.execute(
                        "INSERT INTO review_fts (rowid, terms, note) VALUES (?, ?, '')",
                        (cursor.lastrowid, fts_terms),
                    )
                self._note_local_write()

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
            return self._sources(
                connection, kind, has_filter_columns=self._has_filter_columns
            )

    @staticmethod
    def _sources(
        connection: sqlite3.Connection,
        kind: str,
        *,
        has_filter_columns: bool = True,
    ) -> list[str]:
        if not has_filter_columns:
            return [
                value
                for (value,) in connection.execute(
                    "SELECT DISTINCT review_source(payload) AS source FROM review"
                    " WHERE kind = ? AND review_source(payload) != ''"
                    " ORDER BY source",
                    (kind,),
                )
            ]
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
    def _terms_list(payload: Mapping[str, Any]) -> list[str]:
        fragments: list[str] = []
        source = ReviewStore._source_id(payload)
        if source:
            fragments.append(source)
        result = payload.get("result")
        if isinstance(result, Mapping):
            fields = (
                ("title", "text_id")
                if is_reference_only(payload)
                else ("title", "text_id", "segment")
            )
            for key in fields:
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
        return [fragment.casefold() for fragment in fragments]

    @classmethod
    def _terms(cls, payload: Mapping[str, Any]) -> str:
        return _json(cls._terms_list(payload))

    @staticmethod
    def _fts_terms_from_fragments(fragments: list[str]) -> str:
        return _fts_index_text(_FTS_FRAGMENT_SEPARATOR.join(fragments))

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
                connection,
                kind,
                offset,
                limit,
                source,
                status,
                has_note,
                query,
                fts_available=self._fts_available,
                has_filter_columns=self._has_filter_columns,
            )
            return entries, total

    @staticmethod
    def _page_where(
        kind: str,
        source: str,
        status: str,
        has_note: bool,
        needle: str,
        *,
        fts_available: bool,
        has_filter_columns: bool = True,
    ) -> tuple[str, list[Any]]:
        where = " FROM review WHERE kind = ?"
        args: list[Any] = [kind]
        if (
            needle
            and has_filter_columns
            and fts_available
            and len(needle) >= 3
            and "\x00" not in needle
        ):
            # Narrow candidate rowids through the FTS5 trigram index while also
            # including any rows not synced to review_fts (e.g. older clients).
            where += (
                " AND rowid IN ("
                "SELECT rowid FROM review_fts WHERE review_fts MATCH ?"
                " UNION SELECT rowid FROM review WHERE kind = ? AND fts_synced <= 0"
                ")"
            )
            args.extend((_fts5_phrase(needle), kind))
        if source:
            if has_filter_columns:
                where += (
                    " AND (source_id = ? OR"
                    " (source_id IS NULL AND review_source(payload) = ?))"
                )
                args.extend((source, source))
            else:
                where += " AND review_source(payload) = ?"
                args.append(source)
        if status:
            where += " AND status = ?"
            args.append(status)
        if has_note:
            where += " AND note != ''"
        if needle:
            if not has_filter_columns:
                note_clause = "(note != '' AND instr(review_fold(note), ?) > 0)"
                terms_clause = (
                    "EXISTS (SELECT 1 FROM json_each(review_terms(payload))"
                    " WHERE instr(value, ?) > 0)"
                )
                args.extend((needle, needle))
                where += f" AND ({note_clause} OR {terms_clause})"
                return where, args
            note_clause = (
                "(note != '' AND ("
                "(note_folded IS NOT NULL AND instr(note_folded, ?) > 0)"
                " OR (note_folded IS NULL AND instr(review_fold(note), ?) > 0)"
                "))"
            )
            args.extend((needle, needle))
            # JSON syntax and escape tokens are strictly ASCII; pure non-ASCII
            # needles cannot match across delimiters or inside escapes when
            # search_terms is canonical UTF-8 JSON.
            if all(ord(ch) >= 0x80 for ch in needle):
                terms_clause = (
                    "(search_terms IS NOT NULL AND instr(search_terms, ?) > 0)"
                    " OR (search_terms IS NULL AND EXISTS ("
                    "SELECT 1 FROM json_each(review_terms(payload))"
                    " WHERE instr(value, ?) > 0))"
                )
                args.extend((needle, needle))
            else:
                # Stored terms use canonical JSON. The escaped substring is a
                # necessary condition only, since separators or escapes can
                # otherwise false-match; json_each enforces exact fragments.
                terms_clause = (
                    "((search_terms IS NULL OR instr(search_terms, ?) > 0)"
                    " AND EXISTS (SELECT 1 FROM json_each("
                    " COALESCE(search_terms, review_terms(payload)))"
                    " WHERE instr(value, ?) > 0))"
                )
                args.extend((_json(needle)[1:-1], needle))
            where += f" AND ({note_clause} OR {terms_clause})"
        return where, args

    @classmethod
    def _page(
        cls,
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
        fts_available: bool = False,
        has_filter_columns: bool = True,
        known_total: int | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        needle = query.strip().casefold()
        where, args = cls._page_where(
            kind,
            source,
            status,
            has_note,
            needle,
            fts_available=fts_available,
            has_filter_columns=has_filter_columns,
        )
        matched = None
        if needle:
            matched = [
                row[0]
                for row in connection.execute(
                    "SELECT rowid" + where + " ORDER BY rowid DESC", args
                )
            ]
            total = len(matched)
        elif known_total is not None:
            total = known_total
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
                (data_version,) = connection.execute("PRAGMA data_version").fetchone()
                cache_key = (int(data_version), self._write_generation)
                cached = self._notebook_cache
                cache_hit = cached is not None and cached[0] == cache_key
                filtered = bool(source or status or has_note or query.strip())
                known_total = (
                    cached[3] if (cache_hit and not filtered and cached) else None
                )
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
                    fts_available=self._fts_available,
                    has_filter_columns=self._has_filter_columns,
                    known_total=known_total,
                )
                if cache_hit and cached is not None:
                    _, cached_sources, cached_searches_json, unfiltered = cached
                    sources = list(cached_sources)
                    searches = json.loads(cached_searches_json)
                else:
                    sources = self._sources(
                        connection,
                        "candidate",
                        has_filter_columns=self._has_filter_columns,
                    )
                    searches = self._items(connection, "search")
                    if filtered:
                        (unfiltered,) = connection.execute(
                            "SELECT COUNT(*) FROM review WHERE kind = 'candidate'"
                        ).fetchone()
                    else:
                        unfiltered = total
                    self._notebook_cache = (
                        cache_key,
                        tuple(sources),
                        _json(searches),
                        unfiltered,
                    )
        return {
            "candidates": candidates,
            "total_candidates": total,
            "unfiltered_candidates": unfiltered,
            "sources": sources,
            "offset": offset,
            "limit": limit,
            "searches": searches,
        }

    def _backup_entries(self) -> Generator[tuple[str, dict[str, Any]], None, None]:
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
                    # Older clients omitted provenance. Keep it explicitly
                    # unknown so those rows can pass the same restore checks.
                    if kind == "candidate":
                        entry.setdefault("provenance", {})
                    self._check_backup_entry(entry, kind)
                    yield kind, entry

    def prepare_backup(self) -> review_backup.Archive:
        """Freeze a restorable snapshot before opening the destination dialog."""
        with closing(self._backup_entries()) as entries:
            return review_backup.prepare(entries, max_items=MAX_BACKUP_ITEMS)

    def export_backup(self) -> dict[str, Any]:
        """Return every saved candidate and search in chronological order."""
        return self.prepare_backup().as_mapping()

    @staticmethod
    def _check_backup_entry(entry: Any, kind: str) -> tuple[str, str, str]:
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
        elif kind == "search":
            if (
                not isinstance(entry.get("sources"), list)
                or not isinstance(entry.get("options"), Mapping)
                or not isinstance(entry.get("settings"), Mapping)
                or not isinstance(entry.get("query"), Mapping)
            ):
                raise ValueError("invalid search backup entry")
        else:
            raise ValueError("invalid backup entry kind")
        return id_, st, note

    @staticmethod
    def _validate_backup_entry(entry: Any, kind: str) -> _BackupRow:
        id_, st, note = ReviewStore._check_backup_entry(entry, kind)
        payload = {k: v for k, v in entry.items() if k not in ("id", "status", "note")}
        fragments = ReviewStore._terms_list(payload)
        return (
            id_,
            kind,
            _json(payload),
            st,
            note,
            ReviewStore._source_id(payload),
            _json(fragments),
            note.casefold(),
            ReviewStore._fts_terms_from_fragments(fragments),
        )

    def _backup_rows(self, parts: Iterator[Any]) -> Iterator[_BackupRow]:
        total = 0
        for data in parts:
            if not isinstance(data, Mapping) or data.get("schema") != BACKUP_SCHEMA:
                raise ValueError("invalid review backup schema")
            candidates = data.get("candidates")
            searches = data.get("searches")
            if not isinstance(candidates, list) or not isinstance(searches, list):
                raise ValueError("invalid backup lists")
            count = len(candidates) + len(searches)
            total += count
            if count > MAX_BACKUP_ITEMS or total > review_backup.MAX_ARCHIVE_ITEMS:
                raise review_backup.BackupLimit("review backup exceeds item limit")
            yield from [
                *(
                    self._validate_backup_entry(item, "candidate")
                    for item in candidates
                ),
                *(self._validate_backup_entry(item, "search") for item in searches),
            ]

    def import_backup_file(self, path: Path, *, mode: str = "merge") -> dict[str, int]:
        with closing(review_backup.read_file(path)) as parts:
            return self._import_parts(parts, mode)

    def _damaged(self) -> bool:
        """Read every stored entry; a file that cannot give them is damaged."""
        try:
            with self._connect() as connection:
                if connection is not None:
                    for _ in connection.execute(
                        "SELECT id, kind, payload, status, note FROM review"
                    ):
                        pass
        except sqlite3.DatabaseError as error:
            return is_damaged_error(error)
        return False

    def restore_backup_file(
        self, path: Path, *, mode: str = "merge"
    ) -> tuple[dict[str, int], Path | None]:
        """Import a backup, first moving a damaged notebook aside.

        The damaged file is renamed, never deleted: part of it may still be
        recoverable. It goes back in place if the backup cannot be read.
        """
        if not self._damaged():
            return self.import_backup_file(path, mode=mode), None
        with self._lock:
            self._close_unlocked()
            aside = self.path.with_name(
                f"{self.path.stem}.damaged-{time.time_ns()}{self.path.suffix}"
            )
            moved: list[tuple[Path, Path]] = []
            try:
                for suffix in ("", "-wal", "-shm", "-journal"):
                    old = self.path.with_name(self.path.name + suffix)
                    if old.exists():
                        new = aside.with_name(aside.name + suffix)
                        old.rename(new)
                        moved.append((old, new))
                return self.import_backup_file(path, mode=mode), aside
            except BaseException:
                self._close_unlocked()
                for old, new in moved:
                    new.replace(old)
                raise

    def import_backup(self, data: Any, *, mode: str = "merge") -> dict[str, int]:
        return self._import_parts(review_backup.mapping_parts(data), mode)

    def _import_parts(self, parts: Iterator[Any], mode: str) -> dict[str, int]:
        """Check the first part before creating a DB and restore atomically."""
        if mode not in ("merge", "replace"):
            raise ValueError("invalid import mode")
        rows = self._backup_rows(parts)
        first = next(rows, None)
        added_candidates = 0
        skipped_candidates = 0
        differing_candidates = 0
        added_searches = 0
        skipped_searches = 0
        with self._connect(write=True, create=True, filters=True) as connection:
            assert connection is not None
            changed = False
            if mode == "replace":
                if connection.execute("DELETE FROM review").rowcount:
                    changed = True
                if self._fts_available:
                    connection.execute("DELETE FROM review_fts")
            synced_value = 1 if self._fts_available else -1
            for (
                id_,
                kind,
                payload_json,
                st,
                note,
                source_id,
                search_terms,
                note_folded,
                fts_terms,
            ) in chain(() if first is None else (first,), rows):
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO review"
                    " (id, kind, payload, status, note, source_id,"
                    "  search_terms, note_folded, fts_synced)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        id_,
                        kind,
                        payload_json,
                        st,
                        note,
                        source_id,
                        search_terms,
                        note_folded,
                        synced_value,
                    ),
                )
                inserted = cursor.rowcount == 1
                if inserted:
                    changed = True
                    if self._fts_available and cursor.lastrowid is not None:
                        connection.execute(
                            "INSERT INTO review_fts (rowid, terms, note)"
                            " VALUES (?, ?, ?)",
                            (cursor.lastrowid, fts_terms, _fts_index_text(note_folded)),
                        )
                if kind == "candidate":
                    if inserted:
                        added_candidates += 1
                    else:
                        skipped_candidates += 1
                        kept = connection.execute(
                            "SELECT status, note FROM review WHERE id = ?", (id_,)
                        ).fetchone()
                        if kept != (st, note):
                            differing_candidates += 1
                else:
                    if inserted:
                        added_searches += 1
                    else:
                        skipped_searches += 1
            if changed:
                self._note_local_write()
        return {
            "added_candidates": added_candidates,
            "skipped_candidates": skipped_candidates,
            "differing_candidates": differing_candidates,
            "added_searches": added_searches,
            "skipped_searches": skipped_searches,
        }

    def update(
        self,
        id_: str,
        status: str,
        note: str,
        expected: tuple[str, str] | None = None,
    ) -> bool:
        """Save a candidate's status and note.

        ``expected`` is the status and note the caller last showed. Another
        window may have saved the entry since; its values must not be replaced
        unseen, so ReviewConflict reports them and nothing is written.
        """
        with self._connect(write=True, create=False, filters=True) as connection:
            if connection is None:
                return False
            row = connection.execute(
                "SELECT rowid, payload, source_id, search_terms, note_folded,"
                " fts_synced, status, note"
                " FROM review WHERE id = ? AND kind = 'candidate'",
                (id_,),
            ).fetchone()
            if row is None:
                return False
            (
                rowid,
                payload_json,
                source_id,
                search_terms,
                indexed_note,
                fts_synced,
                *current,
            ) = row
            if expected is not None and tuple(current) not in (
                expected,
                (status, note),
            ):
                raise ReviewConflict(current[0], current[1])
            note_folded = note.casefold()
            # fts_synced <= 0 or a missing derived column marks a row whose
            # index entry may be absent or stale; it must be replaced even when
            # the note is unchanged, or a search keeps missing the row.
            index_current = (
                fts_synced > 0
                and search_terms is not None
                and indexed_note == note_folded
            )
            if source_id is None or search_terms is None:
                payload_obj = json.loads(payload_json)
                if source_id is None:
                    source_id = self._source_id(payload_obj)
                if search_terms is None:
                    search_terms = self._terms(payload_obj)
            # Toggling fts_synced distinguishes updates from this store from
            # older clients that leave fts_synced unchanged so legacy triggers
            # only fire for external writes.
            if self._fts_available:
                connection.execute(
                    "UPDATE review SET status = ?, note = ?, note_folded = ?,"
                    " source_id = ?, search_terms = ?,"
                    " fts_synced = CASE WHEN fts_synced = 1 THEN 2 ELSE 1 END"
                    " WHERE rowid = ?",
                    (status, note, note_folded, source_id, search_terms, rowid),
                )
                if not index_current:
                    connection.execute(
                        "DELETE FROM review_fts WHERE rowid = ?", (rowid,)
                    )
                    connection.execute(
                        "INSERT INTO review_fts (rowid, terms, note) VALUES (?, ?, ?)",
                        (
                            rowid,
                            self._fts_terms_from_fragments(json.loads(search_terms)),
                            _fts_index_text(note_folded),
                        ),
                    )
            else:
                connection.execute(
                    "UPDATE review SET status = ?, note = ?, note_folded = ?,"
                    " source_id = ?, search_terms = ?,"
                    " fts_synced = CASE WHEN fts_synced = -1 THEN -2 ELSE -1 END"
                    " WHERE rowid = ?",
                    (status, note, note_folded, source_id, search_terms, rowid),
                )
            self._note_local_write()
            return True

    def remove(self, id_: str) -> bool:
        with self._connect(write=True, create=False, filters=True) as connection:
            if connection is None:
                return False
            removed = (
                connection.execute("DELETE FROM review WHERE id = ?", (id_,)).rowcount
                == 1
            )
            if removed:
                self._note_local_write()
            return removed
