"""SDK-free, webview-free registry of online search sources shared by GUI and MCP.

Both the desktop bridge (``cpe.gui.app``) and the headless MCP registry
(``cpe.mcp.sources``) import source order, route metadata, lazy client construction,
search dispatch, and shared selector catalogs from here so no source entry or
dispatch rule can drift between the two hosts.
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cpe.diagnostics import log_failure

if TYPE_CHECKING:
    from cpe.match.engine import Settings


@dataclass(frozen=True)
class OnlineRoute:
    """Dispatch specification for one built-in online search source."""

    source_id: str
    region: str
    menu_order: int
    client: tuple[str, str] | None = None
    module_name: str = "cpe.gui.online"
    uses_settings: bool = True
    supports_records: bool = False
    external_only: bool = False

    @property
    def function_name(self) -> str:
        return f"search_{self.source_id}"


# Registry order is the host API order. The browser preserves its own
# established selection order even when the browsing groups change.
_ROUTES = (
    OnlineRoute("itkc", "korea", 1, supports_records=True),
    OnlineRoute(
        "ndl", "japan", 2, ("cpe.ndl.adapter", "NdlClient"), supports_records=True
    ),
    OnlineRoute(
        "cbeta",
        "taiwan",
        3,
        ("cpe.cbeta.adapter", "CbetaClient"),
        supports_records=True,
    ),
    OnlineRoute(
        "cyberseodang", "korea", 4, ("cpe.cyberseodang.adapter", "CyberseodangClient")
    ),
    OnlineRoute(
        "docusky",
        "taiwan",
        5,
        ("cpe.docusky.adapter", "DocuskyClient"),
        supports_records=True,
    ),
    OnlineRoute(
        "historydb",
        "korea",
        6,
        module_name="cpe.gui.external",
        uses_settings=False,
        external_only=True,
    ),
    OnlineRoute("sillok", "korea", 7, ("cpe.nikh.search", "SillokClient")),
    OnlineRoute("nrich", "korea", 10, ("cpe.nrich.adapter", "NrichClient")),
    OnlineRoute("ith", "taiwan", 8, ("cpe.ith.search", "IthClient")),
    OnlineRoute("nahf", "korea", 9, ("cpe.nahf.search", "NahfClient")),
    OnlineRoute("vietdien", "vietnam", 11, ("cpe.vietdien.adapter", "VietDienClient")),
    OnlineRoute("sat", "japan", 12, ("cpe.sat.search", "SatClient")),
    OnlineRoute(
        "aksarchive",
        "korea",
        13,
        module_name="cpe.gui.external",
        uses_settings=False,
        external_only=True,
    ),
    OnlineRoute(
        "ships",
        "japan",
        14,
        module_name="cpe.gui.external",
        uses_settings=False,
        external_only=True,
    ),
    OnlineRoute(
        "engishiki",
        "japan",
        15,
        module_name="cpe.gui.external",
        uses_settings=False,
        external_only=True,
    ),
    OnlineRoute(
        "thdl",
        "taiwan",
        16,
        ("cpe.thdl.search", "ThdlClient"),
        module_name="cpe.gui.thdl",
        uses_settings=False,
    ),
    OnlineRoute(
        "csid",
        "china",
        17,
        ("cpe.csid.search", "CsidClient"),
        module_name="cpe.gui.csid",
        uses_settings=False,
    ),
    OnlineRoute(
        "cand",
        "japan",
        18,
        ("cpe.cand.search", "CandClient"),
        module_name="cpe.gui.cand",
        uses_settings=False,
    ),
    OnlineRoute(
        "kyudb",
        "korea",
        19,
        ("cpe.kyudb.search", "KyudbClient"),
        module_name="cpe.gui.kyudb",
        uses_settings=False,
    ),
    OnlineRoute(
        "woodslip",
        "taiwan",
        20,
        ("cpe.woodslip.search", "WoodslipClient"),
        module_name="cpe.gui.woodslip",
        uses_settings=False,
    ),
    OnlineRoute(
        "mokkanko",
        "japan",
        21,
        ("cpe.mokkanko.search", "MokkankoClient"),
        module_name="cpe.gui.mokkanko",
        uses_settings=False,
    ),
    OnlineRoute(
        "ryuoki",
        "japan",
        22,
        ("cpe.ryuoki.search", "RyuokiClient"),
        module_name="cpe.gui.ryuoki",
        uses_settings=False,
    ),
    OnlineRoute(
        "fosizhi",
        "taiwan",
        23,
        ("cpe.fosizhi.search", "FosizhiClient"),
        module_name="cpe.gui.fosizhi",
        uses_settings=False,
    ),
    OnlineRoute(
        "uigwe",
        "korea",
        24,
        ("cpe.uigwe.search", "UigweClient"),
        module_name="cpe.gui.uigwe",
        uses_settings=False,
    ),
    OnlineRoute(
        "nrich_epigraphy",
        "korea",
        25,
        ("cpe.nrich.epigraphy", "NrichEpigraphyClient"),
        module_name="cpe.gui.nrich_epigraphy",
        uses_settings=False,
    ),
    OnlineRoute(
        "jicheng",
        "taiwan",
        26,
        module_name="cpe.gui.external",
        uses_settings=False,
        external_only=True,
    ),
    OnlineRoute(
        "diary",
        "korea",
        27,
        ("cpe.diary.search", "DiaryClient"),
        module_name="cpe.gui.diary",
        uses_settings=False,
    ),
    OnlineRoute(
        "regional",
        "korea",
        28,
        ("cpe.regional.search", "RegionalClient"),
        module_name="cpe.gui.regional",
        uses_settings=False,
    ),
    OnlineRoute(
        "jozen",
        "japan",
        29,
        ("cpe.jozen.search", "JozenClient"),
        module_name="cpe.gui.jozen",
        uses_settings=False,
    ),
    OnlineRoute(
        "jurin",
        "japan",
        30,
        ("cpe.jurin.search", "JurinClient"),
        module_name="cpe.gui.jurin",
        uses_settings=False,
    ),
    OnlineRoute(
        "shinshu",
        "japan",
        31,
        ("cpe.shinshu.search", "ShinshuClient"),
        module_name="cpe.gui.shinshu",
        uses_settings=False,
    ),
    OnlineRoute(
        "sinoryukyu",
        "taiwan",
        32,
        ("cpe.sinoryukyu.search", "SinoryukyuClient"),
        module_name="cpe.gui.sinoryukyu",
        uses_settings=False,
    ),
    OnlineRoute(
        "huidian",
        "taiwan",
        33,
        ("cpe.huidian.search", "HuidianClient"),
        module_name="cpe.gui.huidian",
        uses_settings=False,
    ),
    OnlineRoute(
        "sinicacorp",
        "taiwan",
        34,
        ("cpe.sinicacorp.search", "SinicacorpClient"),
        module_name="cpe.gui.sinicacorp",
        uses_settings=False,
    ),
    OnlineRoute(
        "waks",
        "korea",
        35,
        ("cpe.waks.search", "WaksClient"),
        module_name="cpe.gui.waks",
        uses_settings=False,
    ),
)
ONLINE_ROUTES = {route.source_id: route for route in _ROUTES}
if len(ONLINE_ROUTES) != len(_ROUTES):
    raise ValueError("duplicate online source ID")
ONLINE_SOURCE_IDS: tuple[str, ...] = tuple(ONLINE_ROUTES)
LOCAL_SOURCE_IDS: tuple[str, ...] = ("local", "local2", "local3", "local4")
DOCUSKY_PREFIX = "docusky:"
RECORD_SOURCES = frozenset(
    route.source_id for route in ONLINE_ROUTES.values() if route.supports_records
)
EXTERNAL_ONLY_SOURCES = frozenset(
    route.source_id for route in ONLINE_ROUTES.values() if route.external_only
)


def base_source(source: str) -> str:
    """Return the root source code, folding ``docusky:<db>`` to ``docusky``."""
    return "docusky" if source.startswith(DOCUSKY_PREFIX) else source


def normalize_online_source(value: Any) -> str | None:
    """Normalize one online source code, including DocuSky catalogue databases."""
    if not isinstance(value, str):
        return None
    if value in ONLINE_ROUTES:
        return value
    if value.startswith(DOCUSKY_PREFIX):
        from cpe.docusky.adapter import valid_database_name

        database = value[len(DOCUSKY_PREFIX) :]
        if valid_database_name(database):
            return value
    return None


def is_online_source(value: Any) -> bool:
    """Whether ``value`` names a built-in online source or DocuSky database."""
    return normalize_online_source(value) is not None


def make_online_client(
    source: str,
    *,
    itkc_log: Path | None = None,
    itkc_factory: Callable[..., Any] | None = None,
) -> Any:
    """Instantiate the persistent client for one online source ID."""
    if source == "itkc":
        if itkc_log is None:
            raise ValueError("itkc_log_required")
        if itkc_factory is not None:
            return itkc_factory("GO_AA", itkc_log, rows=100)
        from cpe.itkc.adapter import make_client

        return make_client(itkc_log)
    route = ONLINE_ROUTES.get(source)
    if route is None or route.client is None:
        raise ValueError("unknown_source")
    module_name, attr_name = route.client
    factory = getattr(importlib.import_module(module_name), attr_name)
    return factory()


def dispatch_online_search(
    source: str,
    request: dict[str, Any],
    *,
    get_client: Callable[[str], Any],
    get_settings: Callable[[], Settings],
    checkpoint: Callable[[], None] | None = None,
    include_records: bool = True,
    resolve_function: Callable[[OnlineRoute], Callable[..., Any] | None] | None = None,
) -> dict[str, Any]:
    """Run an online search route using the caller's client and settings hooks."""
    try:
        if checkpoint is not None:
            checkpoint()
        route = ONLINE_ROUTES[base_source(source)]
        function = resolve_function(route) if resolve_function is not None else None
        if function is None:
            function = getattr(
                importlib.import_module(route.module_name), route.function_name
            )
        if route.external_only:
            answer = function(request)
        else:
            client = get_client(source)
            if checkpoint is not None:
                checkpoint()
            kwargs: dict[str, Any] = {}
            if (
                route.supports_records
                and "include_records" in inspect.signature(function).parameters
            ):
                kwargs["include_records"] = include_records
            args = (
                (request, client, get_settings())
                if route.uses_settings
                else (request, client)
            )
            answer = function(*args, checkpoint, **kwargs)
        if checkpoint is not None:
            checkpoint()
        return answer if isinstance(answer, dict) else {"error": "source_failed"}
    except InterruptedError:
        return {"error": "search_cancelled"}
    except Exception:
        log_failure("dispatch_online_search")
        # A failed adapter cannot supply evidence for an empty search.
        return {"error": "source_internal"}


def _static_collection_catalog(
    source_id: str,
    collections: Iterable[str],
    default: str,
    labels: dict[str, str],
) -> dict[str, Any]:
    """Build a static selector catalog from catalog label keys."""
    return {
        "option": f"{source_id}_collection",
        "default": default,
        "items": [
            {"id": code, "label": labels[f"source.{source_id}.collection.{code}"]}
            for code in collections
        ],
    }


def kyudb_catalog(labels: dict[str, str]) -> dict[str, Any]:
    """Return verified collection codes without contacting Kyujanggak."""
    from cpe.kyudb.search import COLLECTIONS

    return _static_collection_catalog("kyudb", COLLECTIONS, "GMS", labels)


def sinoryukyu_catalog(labels: dict[str, str]) -> dict[str, Any]:
    """List the two verified scopes without sending a query over HTTP."""
    from cpe.sinoryukyu.search import COLLECTIONS

    return _static_collection_catalog("sinoryukyu", COLLECTIONS, "all", labels)


def ryuoki_catalog(labels: dict[str, str]) -> dict[str, Any]:
    """Return verified Ryukyu archive collections without contacting the archive."""
    from cpe.ryuoki.search import COLLECTIONS, DEFAULT_COLLECTION

    return _static_collection_catalog("ryuoki", COLLECTIONS, DEFAULT_COLLECTION, labels)


def sinicacorp_catalog(labels: dict[str, str]) -> dict[str, Any]:
    """Return verified Academia Sinica tagged corpora without network access."""
    from cpe.sinicacorp.search import COLLECTIONS, DEFAULT_COLLECTION

    return _static_collection_catalog(
        "sinicacorp", COLLECTIONS, DEFAULT_COLLECTION, labels
    )


def nahf_catalog() -> dict[str, Any]:
    """Return static NAHF source-library collections without network access."""
    from cpe.nahf.search import ITEMS

    return {"items": [{"id": item_id, "label": label} for item_id, label in ITEMS]}


def docusky_catalog(client: Any) -> dict[str, Any]:
    """Return the public DocuSky database catalogue from ``client``."""
    from cpe.gui import online

    try:
        return online.docusky_catalog(client)
    except Exception:
        log_failure("docusky_catalog")
        return {"error": "source_internal"}


def historydb_catalog(labels: dict[str, str]) -> dict[str, Any]:
    """Return static HistoryDB era portal choices without network access."""
    from cpe.gui.external import HISTORYDB_DEFAULT_SITE, HISTORYDB_SITES

    return {
        "navigation_only": True,
        "option": "historydb_site",
        "default": HISTORYDB_DEFAULT_SITE,
        "items": [
            {"id": site, "label": labels[f"source.historydb.site.{site}"]}
            for site in HISTORYDB_SITES
        ],
    }
