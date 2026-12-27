"""SDK-free access to the online search sources used by the desktop window.

The registry is a host-side dispatcher, not another matcher.  It keeps the clients
for the registered online sources and delegates every search to the same function
the GUI calls, so source-specific restrictions, error codes and provenance stay in one
place.  MCP transport code is deliberately absent: callers may use this module from
a CLI, a test or an MCP application service without importing the SDK.

The registry has no local library.  ``LOCAL_SOURCE_IDS`` is exported for hosts that
combine a local service with this online registry; local searches remain the job of
``cpe.gui.service``/``cpe.mcp.service``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from threading import RLock
from typing import Any, cast

from cpe.diagnostics import log_failure
from cpe.docusky import adapter as docusky
from cpe.gui import external as gui_external
from cpe.itkc.client import ITKCClient
from cpe.match.engine import Settings
from cpe.sources import (
    DOCUSKY_PREFIX as _DOCUSKY_PREFIX,
)
from cpe.sources import (
    EXTERNAL_ONLY_SOURCES,
    ONLINE_SOURCE_IDS,
    base_source,
    dispatch_online_search,
    is_online_source,
    make_online_client,
    normalize_online_source,
)
from cpe.sources import (
    LOCAL_SOURCE_IDS as LOCAL_SOURCE_IDS,
)
from cpe.sources import (
    docusky_catalog as shared_docusky_catalog,
)
from cpe.sources import (
    historydb_catalog as shared_historydb_catalog,
)
from cpe.sources import (
    kyudb_catalog as shared_kyudb_catalog,
)
from cpe.sources import (
    nahf_catalog as shared_nahf_catalog,
)
from cpe.sources import (
    ryuoki_catalog as shared_ryuoki_catalog,
)
from cpe.sources import (
    sinicacorp_catalog as shared_sinicacorp_catalog,
)
from cpe.sources import (
    sinoryukyu_catalog as shared_sinoryukyu_catalog,
)

# Shared with cpe.gui.app via cpe.sources so GUI/MCP source order cannot diverge.
SOURCE_IDS = ONLINE_SOURCE_IDS
valid_source = is_online_source
source_code = normalize_online_source


@lru_cache(maxsize=1)
def english_catalog() -> dict[str, str]:
    """Read the UI source labels without importing the window bridge."""
    path = Path(__file__).resolve().parents[1] / "gui" / "i18n" / "en.json"
    return cast(dict[str, str], json.loads(path.read_text(encoding="utf-8")))


def docusky_details(source_id: str) -> dict[str, Any]:
    """Describe the selected adapter profile and the MCP retrieval boundary.

    The temple project's credits apply only to that database. See
    docs/research/docusky-connection.md, Scope and authority.
    """
    profile = docusky.profile_for_source(source_id)
    scope = f"DocuSky database {profile.database}."
    usage = (
        "Personal, non-commercial research under the provider's terms. "
        "Check the selected corpus rights."
    )
    if profile == docusky.TEMPLE:
        scope += (
            " Selected stories from 普陀洛迦新志 and 清涼山志. Coverage is partial."
        )
        usage += (
            " Compiled by 曹德啓 with data from 中華佛學研究所."
            " Platform provided by 臺灣大學數位人文研究中心."
        )
    provided = (
        "CPE checks the supported body layers of this reviewed profile."
        if profile.reviewed
        else "Unreviewed body layers. Text may include unmarked editorial material."
    )
    limits = (
        f"A search requests page 1, up to {profile.page_size} records. "
        "One positive literal is sent. Cursors page the collected candidates. "
        + (
            "continue_docusky_search requests one more page per call, "
            f"up to {docusky.MAX_MANUAL_PAGES} pages in total."
            if profile.reviewed
            else "An unreviewed database is limited to page 1."
        )
    )
    return {
        "database": profile.database,
        "reviewed": profile.reviewed,
        "corpora": sorted(profile.corpora),
        "project_url": profile.project_url,
        "provider_page_size": profile.page_size,
        "provider_max_pages": docusky.MAX_MANUAL_PAGES if profile.reviewed else 1,
        "scope": scope,
        "provided": provided,
        "limits": limits,
        "usage": usage,
        "note": " ".join((scope, provided, limits, usage)),
    }


def _validate_enabled(entries: Iterable[str]) -> tuple[str, ...]:
    enabled: list[str] = []
    for source in entries or ():
        if source_code(source) is None:
            raise ValueError("enabled_online contains an unknown source")
        if source not in enabled:
            enabled.append(source)
    return tuple(enabled)


class SourceRegistry:
    """Persistent clients and GUI-equivalent dispatch for the online sources.

    ``enabled_online`` is an explicit allowlist.  The base name ``docusky`` opens
    every catalogue database; an entry such as ``docusky:宋會要輯稿`` opens only
    that database.  No client is constructed and no provider request is made by
    the constructor.  An injected ``clients`` mapping wins over the lazy default
    factory; for DocuSky, ``clients['docusky']`` is the shared client and an exact
    ``clients['docusky:<database>']`` entry, when present, is used for that database.
    """

    source_ids = SOURCE_IDS

    def __init__(
        self,
        settings: Settings,
        *,
        enabled_online: Iterable[str] = (),
        itkc_log: Path | None = None,
        clients: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(settings, Settings):
            raise ValueError("settings must be a cpe.match.engine.Settings")
        if clients is not None and not isinstance(clients, Mapping):
            raise ValueError("clients must be a mapping")
        enabled = _validate_enabled(enabled_online)
        injected: dict[str, Any] = {}
        if clients is not None:
            for source, client in clients.items():
                if source_code(source) is None:
                    raise ValueError("clients contains an unknown source")
                injected[source] = client
        self._settings = settings
        self._enabled = frozenset(enabled)
        self._itkc_log = itkc_log
        self._clients = injected
        self._client_lock = RLock()

    # ------------------------------------------------------------------ source
    @property
    def settings(self) -> Settings:
        """The matcher/normalization settings used by every delegated search."""
        return self._settings

    @settings.setter
    def settings(self, value: Settings) -> None:
        if not isinstance(value, Settings):
            raise ValueError("settings must be a cpe.match.engine.Settings")
        self._settings = value

    def valid_source(self, source_id: Any) -> bool:
        """Whether this value names an online source or a DocuSky database."""
        return valid_source(source_id)

    @property
    def enabled_online(self) -> tuple[str, ...]:
        """The host allowlist entries, sorted (``docusky:<database>`` included)."""
        return tuple(sorted(self._enabled))

    def enabled(self, source_id: str) -> bool:
        """Whether the host allowlist opens this source or DocuSky database."""
        source = source_code(source_id)
        if source is None:
            return False
        if source in self._enabled:
            return True
        return source.startswith(_DOCUSKY_PREFIX) and "docusky" in self._enabled

    def client(self, source_id: str) -> Any:
        """Return the persistent client for one source, creating it once.

        External-only sources return ``None``. A disabled or unknown source
        and an ITKC request without a log or injected client raise ``ValueError``.
        This method never starts a provider request.
        """
        source = source_code(source_id)
        if source is None:
            if source_id in LOCAL_SOURCE_IDS:
                raise ValueError("unimplemented_source")
            raise ValueError("unknown_source")
        if not self.enabled(source):
            raise ValueError("source_disabled")
        if source in EXTERNAL_ONLY_SOURCES:
            return None
        if source == "itkc" and not self._has_itkc():
            raise ValueError("itkc_log_required")

        exact = (
            source
            if source in self._clients and self._clients[source] is not None
            else None
        )
        key = exact or base_source(source)
        with self._client_lock:
            if key in self._clients and self._clients[key] is not None:
                return self._clients[key]
            client = self._make_client(key)
            self._clients[key] = client
            return client

    def _has_itkc(self) -> bool:
        return self._clients.get("itkc") is not None or self._itkc_log is not None

    def _make_client(self, source: str) -> Any:
        return make_online_client(
            source, itkc_log=self._itkc_log, itkc_factory=ITKCClient
        )

    # ------------------------------------------------------------------ search
    def search(
        self,
        request: dict[str, Any],
        checkpoint: Callable[[], None] | None = None,
        include_records: bool = True,
        *,
        settings: Settings | None = None,
    ) -> dict[str, Any]:
        """Run the GUI-equivalent search for one enabled source.

        The request dictionary is passed through unchanged, so DocuSky profile
        names and selectors such as the HistoryDB ``site`` and the NAHF ``item``
        keep their GUI meaning.  Sources in ``EXTERNAL_ONLY_SOURCES`` return a
        browser address and no rows.  Only sources in ``cpe.sources``
        ``RECORD_SOURCES`` may add a ``record`` field; the others ignore
        ``include_records``.
        """
        if not isinstance(request, dict):
            return {"error": "bad_request"}
        requested = request.get("source")
        source = source_code(requested)
        if source is None:
            return {
                "error": (
                    "unimplemented_source"
                    if requested in LOCAL_SOURCE_IDS
                    else "bad_request"
                )
            }
        if not self.enabled(source):
            return {"error": "source_disabled"}
        if checkpoint is not None and not callable(checkpoint):
            return {"error": "bad_request"}
        if source == "itkc" and not self._has_itkc():
            return {"error": "itkc_log_required"}

        # Client acquisition can outlive a settings change. Preserve the
        # operation's normalization for both matching and its recorded query.
        captured = self._settings if settings is None else settings
        return dispatch_online_search(
            source,
            request,
            get_client=self.client,
            get_settings=lambda: captured,
            checkpoint=checkpoint,
            include_records=include_records,
        )

    # ----------------------------------------------------------------- catalog
    def catalog(self, source_id: str, site: str = "") -> dict[str, Any]:
        """Return the source's selector catalog with the GUI's existing mapping.

        DocuSky uses the same client method (and therefore the same cap) as the
        window. HistoryDB, NAHF, SHIPS, Kyujanggak, Sino-Ryukyu, Ryuoki and
        Sinicacorp are static.
        An unenabled network catalog is refused before client creation.
        """
        del site
        source = source_code(source_id)
        if source is None:
            if source_id in LOCAL_SOURCE_IDS:
                return {"error": "unimplemented_source"}
            return {"error": "unknown_source"}
        base = base_source(source)
        if base == "nahf":
            return shared_nahf_catalog()
        if base == "kyudb":
            return shared_kyudb_catalog(english_catalog())
        if base == "sinoryukyu":
            return shared_sinoryukyu_catalog(english_catalog())
        if base == "ryuoki":
            return shared_ryuoki_catalog(english_catalog())
        if base == "sinicacorp":
            return shared_sinicacorp_catalog(english_catalog())
        if base == "historydb":
            return shared_historydb_catalog(english_catalog())
        if base == "ships":
            labels = english_catalog()
            return {
                "navigation_only": True,
                "option": "ships_database",
                "items": [
                    {
                        "id": database,
                        "label": labels[f"source.ships.database.{database}"],
                    }
                    for database in gui_external.SHIPS_DATABASES
                ],
            }
        if base != "docusky":
            return {"error": "unimplemented_source"}
        if source != "docusky":
            if not self.enabled(source):
                return {"error": "source_disabled"}
            client_source = source
        elif "docusky" in self._enabled:
            client_source = "docusky"
        else:
            client_source = next(
                (
                    item
                    for item in sorted(self._enabled)
                    if item.startswith(_DOCUSKY_PREFIX)
                ),
                "",
            )
        if not client_source:
            return {"error": "source_disabled"}
        try:
            return shared_docusky_catalog(self.client(client_source))
        except Exception:
            log_failure("catalog")
            return {"error": "source_internal"}
