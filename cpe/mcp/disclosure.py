"""Host-selected source-text disclosure, separate from provider access rights."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Iterator, Mapping, Sized
from typing import Any, cast

from cpe.export.evidence import annotate_row, evidence_labels
from cpe.export.evidence import copy_json_value as _copy_value
from cpe.local.import_providers import PREVIEW_PROVIDERS
from cpe.mcp.sources import LOCAL_SOURCE_IDS, valid_source

IMPORT_SCOPES = frozenset(f"import:{provider}" for provider in PREVIEW_PROVIDERS)
_REFERENCE_FIELDS = frozenset(
    {
        "id",
        "result_id",
        "core_result_id",
        "text_id",
        "title",
        "link",
        "era",
        "kind",
        "group",
        "reasons",
        "evidence_scope",
        "group_semantics",
        "text_views",
        "matched_field",
    }
)
_IMMUTABLE_SCALARS = (str, int, float, bool, type(None))


def compact_evidence(projected: dict[str, Any]) -> dict[str, Any]:
    """Lift repeated descriptions only on an already projected, private page."""
    for panel in projected.get("results", ()):
        compact_evidence(panel)
    rows = projected.get("rows")
    if not rows or len(rows) < 2:
        return projected
    # Keep any exceptional annotation on its own row. An unknown group or
    # missing description cannot acquire the meaning of a different row.
    defaults: dict[str, Any] = {}
    views = rows[0].get("text_views")
    if views and all(row.get("text_views") == views for row in rows):
        defaults["text_views"] = views
        for row in rows:
            del row["text_views"]
    semantics: dict[str, Any] = {}
    for row in rows:
        group = row.get("group")
        meaning = row.get("group_semantics")
        if (
            group not in ("likely", "less")
            or not meaning
            or semantics.setdefault(group, meaning) != meaning
        ):
            break
    else:
        if len(semantics) < len(rows):
            defaults["group_semantics_by_group"] = semantics
            for row in rows:
                del row["group_semantics"]
    if defaults:
        projected["row_defaults"] = defaults
    return projected


_TERMS = {
    "itkc": "https://www.itkc.or.kr/content/contents.do?menuId=112",
    "ndl": "https://lab.ndl.go.jp/service/tsugidigi/tsugidigi_en/#terms-of-use",
    "cbeta": "https://cbeta.org/copyright",
    "dunhuang": "https://zenodo.org/records/1133490",
    "dmct": "https://database-of-medieval-chinese-texts.be/",
    "shijing-net": "https://gitlab.huma-num.fr/chi-know-po/shijing-net",
    "cyberseodang": "https://db.cyberseodang.or.kr/front/about/AboutCopyright.do",
    "docusky": "https://hackmd.io/@DocuSky/rJqemuiFQ",
    "historydb": "https://www.history.go.kr/contents/contentsPage.do?groupId=000000000571&menuId=000000000572&pageId=000000000213",
    "sillok": "https://www.history.go.kr/contents/contentsPage.do?groupId=000000000571&menuId=000000000572&pageId=000000000213",
    "nrich": "https://portal.nrich.go.kr/kor/page.do?menuIdx=138",
    "ith": "https://taicool.ith.sinica.edu.tw/",
    "nahf": "https://contents.nahf.or.kr/info.do?type=copyright",
    "vietdien": "https://www.viet-dien.com/ai",
    "sat": "https://21dzk.l.u-tokyo.ac.jp/SAT/termsofuse.html",
    "aksarchive": "https://archive.aks.ac.kr/index.do",
    "ships": "https://www.hi.u-tokyo.ac.jp/db/",
    "engishiki": "https://khirin-t.rekihaku.ac.jp/engishiki/",
    "jicheng": "https://jicheng.tw/tcm/copyright.html",
    "thdl": "https://thdl.ntu.edu.tw/index.html",
    "csid": "https://libweb.zju.edu.cn/2016/1014/c55987a2245977/page.htm",
    "cand": "https://tool.hankeidou.jp/privacy_policy/",
    "kyudb": "https://kyudb.snu.ac.kr/brd/dbHelp.do",
    "woodslip": "https://wcd-ihp.ascdc.sinica.edu.tw/woodslip/terms.html",
    "mokkanko": "https://mokkanko.nabunken.go.jp/ja/?c=help",
    "ryuoki": "https://ryuoki-archive.jp/about/",
    "uigwe": "https://www.museum.go.kr/MUSEUM/contents/M3304000000.do",
    "fosizhi": "https://buddhistinformatics.dila.edu.tw/fosizhi/",
    "nrich_epigraphy": "https://www.nrich.go.kr/kor/copyright.do?menuIdx=888",
    "sinoryukyu": "http://sino-ryukyu.digital.ntu.edu.tw/",
    "huidian": "http://cspis.digital.ntu.edu.tw/system.php",
    "jozen": "https://jodoshuzensho.jp/jozensearch_post/intro/",
    "jurin": "https://www2.sal.tohoku.ac.jp/jurin/about.html",
    "shinshu": "https://j-soken.jp/cgi-bin/about.html",
    "diary": "https://diary.ugyo.net/",
    "regional": "https://record.or.kr/board/help",
    "sinicacorp": (
        "https://lingcorpus.iis.sinica.edu.tw/kiwi/akiwi/"
        "ancient_mandarin_chinese_c_copyright.html"
    ),
    "waks": "https://waks.aks.ac.kr/etc/guide.aspx",
}
# The day each entry of _TERMS was reviewed. Every entry needs its own date: a
# shared default would report a later source as part of the first review.
_REVIEW_DATES = {
    **dict.fromkeys(
        (
            "itkc",
            "ndl",
            "cbeta",
            "cyberseodang",
            "docusky",
            "sillok",
            "nrich",
            "ith",
            "nahf",
            "vietdien",
            "sat",
            "ships",
            "thdl",
            "csid",
            "cand",
        ),
        "2026-11-11",
    ),
    "engishiki": "2026-11-17",
    "jicheng": "2026-12-20",
    "woodslip": "2026-12-11",
    "mokkanko": "2026-12-13",
    "kyudb": "2026-12-20",
    "ryuoki": "2026-12-20",
    "uigwe": "2026-12-20",
    "dunhuang": "2026-12-20",
    "dmct": "2026-12-23",
    "shijing-net": "2026-12-22",
    "fosizhi": "2026-12-20",
    "nrich_epigraphy": "2026-12-20",
    "sinoryukyu": "2026-12-20",
    "huidian": "2026-12-20",
    "jozen": "2026-12-20",
    "jurin": "2026-12-20",
    "shinshu": "2026-12-20",
    "diary": "2026-12-20",
    "regional": "2026-12-20",
    "sinicacorp": "2026-12-22",
    "waks": "2026-12-22",
    "aksarchive": "2026-12-23",
    "historydb": "2026-12-24",
}


class _LazyDisclosedRows:
    """Sized lazy row wrapper applying disclosure projection per yielded row."""

    def __init__(
        self,
        rows: Iterable[dict[str, Any]],
        policy: DisclosurePolicy,
        scope: str,
        owned_rows: bool,
    ) -> None:
        self._rows = rows
        self._policy = policy
        self._scope = scope
        self._owned_rows = owned_rows

    def __len__(self) -> int:
        return len(self._rows)  # type: ignore[arg-type]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        policy = self._policy
        scope = self._scope
        owned = self._owned_rows
        for row in self._rows:
            yield policy.row(row, scope, owned=owned)


class DisclosurePolicy:
    """An immutable startup grant; tools cannot widen it or certify a licence."""

    def __init__(self, allowed: Iterable[str] = ()) -> None:
        values = frozenset(allowed)
        if any(not isinstance(value, str) or not self.valid(value) for value in values):
            raise ValueError("unknown --allow-source-text scope")
        self._allowed = values

    @staticmethod
    def valid(scope: str) -> bool:
        return (
            scope in LOCAL_SOURCE_IDS or scope in IMPORT_SCOPES or valid_source(scope)
        )

    def allows(self, scope: str) -> bool:
        if not isinstance(scope, str):
            return False
        return scope in self._allowed or (
            scope.startswith("docusky:") and "docusky" in self._allowed
        )

    def disclosure_defaults(self) -> dict[str, Any]:
        """Host-wide terms that can be transmitted once per source list."""
        return {
            "host_allowed_source_text": sorted(self._allowed),
            "legal_permission": "not_certified",
            "model_location": "not_verified",
            "rights_review": {
                "required": True,
                "scope": (
                    "Actual work, provider conditions, host processing "
                    "and downstream use"
                ),
                "reference_kind": (
                    "Provider policy or public guidance; not blanket authorization"
                ),
            },
            "client_processing": (
                "Tool results may be forwarded, retained or shared by the host. "
                "A grant is the host's decision, not a provider licence or proof "
                "of local processing."
            ),
        }

    def describe(self, scope: str = "", *, compact: bool = False) -> dict[str, Any]:
        base = (
            scope.split(":", 1)[1]
            if scope.startswith("import:")
            else scope.split(":", 1)[0]
        )
        description = {} if compact else self.disclosure_defaults()
        description.update(
            mode="source_text" if self.allows(scope) else "references_only",
            source_id=scope,
        )
        description.setdefault("rights_review", {}).update(
            reference_url=_TERMS.get(base),
            reviewed_on=_REVIEW_DATES.get(base),
        )
        return description

    def row(
        self, row: dict[str, Any], scope: str, *, owned: bool = False
    ) -> dict[str, Any]:
        """Project one result row for ``scope``.

        ``owned`` means no one else holds ``row``: the result may then reuse it
        and its values instead of copying them, and later redaction may change
        them in place. Passing it for a row that a snapshot or session still
        holds lets a client response rewrite the stored evidence.
        """
        if self.allows(scope):
            return row if owned else copy.deepcopy(row)
        result = {
            key: value if owned else _copy_value(value)
            for key, value in row.items()
            if key in _REFERENCE_FIELDS
        }
        number = row.get("pattern_number")
        if type(number) is int and number > 0:
            result["pattern_number"] = number
        result["text_withheld"] = True
        result["record_withheld"] = "record" in row or bool(row.get("record_withheld"))
        result["text_views"] = {"display": "withheld", "canonical_record": "withheld"}
        return result

    def search_row(
        self,
        row: dict[str, Any],
        scope: str,
        group: str,
        *,
        matcher_scope: str = "",
    ) -> dict[str, Any]:
        """Label a newly matched row without copying fields the host withholds."""
        if self.allows(scope):
            return annotate_row(row, group)
        projected = self.row(row, scope)
        projected.update(evidence_labels(row, group, matcher_scope=matcher_scope))
        if matcher_scope:
            projected["record_withheld"] = True
        return projected

    def search(
        self, payload: dict[str, Any], scope: str = "", *, owned_rows: bool = False
    ) -> dict[str, Any]:
        """Project collected rows, including nested panels, without new I/O.

        Unlike ``present()``, ``search(..., owned_rows=True)`` never mutates
        input rows or nested values: allowed rows are referenced directly and
        withheld rows are returned as fresh shallow filtered dicts.
        """
        scope = self._scope(payload, scope)
        result: dict[str, Any] = {}
        for key, value in payload.items():
            if key in ("rows", "likely", "less"):
                if isinstance(value, (list, tuple)):
                    result[key] = [
                        self.row(row, scope, owned=owned_rows) for row in value
                    ]
                    continue
                if (
                    isinstance(value, Sized)
                    and isinstance(value, Iterable)
                    and not isinstance(value, (str, bytes, Mapping))
                ):
                    result[key] = _LazyDisclosedRows(value, self, scope, owned_rows)
                    continue
            if key == "results" and isinstance(value, list):
                result[key] = [
                    self.search(panel, panel.get("source_id", "")) for panel in value
                ]
            else:
                result[key] = _copy_value(value)
        if any(field in result for field in ("rows", "likely", "less", "search_id")):
            result["disclosure"] = self.describe(scope)
        return result

    def source(self, payload: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in payload.items():
            if key == "sources" and isinstance(value, list):
                result[key] = [self.source(source) for source in value]
            else:
                result[key] = _copy_value(value)
        if isinstance(result.get("id"), str) and self.valid(result["id"]):
            result["disclosure"] = self.describe(result["id"])
        return result

    def import_metadata(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Withhold RISE source slices in preview and saved provenance trees.

        RISE details.slices contains source before/after context, not just IDs.
        Receipts preserve those details, so filtering only search rows or the
        current preview leaves a second source-text channel through history.
        """
        return cast(dict[str, Any], self._project_value(payload))

    def _redact_details(self, mapping: dict[str, Any]) -> None:
        details = mapping.get("details")
        if (
            isinstance(details, dict)
            and "slices" in details
            and not self.allows("import:rise")
        ):
            slices = details.pop("slices")
            details["source_slices_withheld"] = True
            if isinstance(slices, list):
                details["source_slices_count"] = len(slices)
            details["source_text_scope"] = "import:rise"

    def _scope(self, payload: dict[str, Any], scope: str) -> str:
        """The disclosure scope of a search payload when the caller names none.

        Falls back, in order, to the query's source_id, a provider name that is
        itself a valid scope (display names are not), and the scope an earlier
        projection recorded. ``search`` and ``present`` must agree here, or the
        same snapshot is withheld by one and disclosed by the other.
        """
        query = payload.get("query")
        source = payload.get("source")
        if not scope and isinstance(query, dict):
            scope = query.get("source_id", "")
        if not scope and isinstance(source, dict):
            candidate = source.get("name", "")
            scope = (
                candidate
                if isinstance(candidate, str) and self.valid(candidate)
                else ""
            )
        if not scope and isinstance(payload.get("disclosure"), dict):
            scope = payload["disclosure"].get("source_id", "")
        return scope

    def _project_value(self, value: Any) -> Any:
        """Copy ``value``; at every depth, RISE slices are withheld without a grant."""
        if isinstance(value, _IMMUTABLE_SCALARS):
            return value
        if isinstance(value, list):
            return [self._project_value(item) for item in value]
        if not isinstance(value, dict):
            return _copy_value(value)
        result = {key: self._project_value(item) for key, item in value.items()}
        self._redact_details(result)
        return result

    def present(
        self, payload: dict[str, Any], scope: str = "", *, owned_rows: bool = False
    ) -> dict[str, Any]:
        """Project search rows, source disclosure and import metadata in one pass.

        ``owned_rows`` passes ``owned`` to ``row`` for the rows of ``payload`` and
        of its ``results`` panels; everything else is still copied.
        """
        effective_scope = self._scope(payload, scope)
        result: dict[str, Any] = {}
        for key, value in payload.items():
            if key in ("rows", "likely", "less") and isinstance(value, (list, tuple)):
                rows = []
                for row in value:
                    projected_row = self.row(row, effective_scope, owned=owned_rows)
                    if "details" in projected_row:
                        self._redact_details(projected_row)
                    rows.append(projected_row)
                result[key] = rows
            elif key == "results" and isinstance(value, list):
                result[key] = [
                    self.present(
                        panel, panel.get("source_id", ""), owned_rows=owned_rows
                    )
                    for panel in value
                ]
            elif key == "sources" and isinstance(value, list):
                result[key] = [self.present(item) for item in value]
            else:
                result[key] = self._project_value(value)

        self._redact_details(result)
        if any(field in result for field in ("rows", "likely", "less", "search_id")):
            result["disclosure"] = self.describe(effective_scope)
        if isinstance(result.get("id"), str) and self.valid(result["id"]):
            result["disclosure"] = self.describe(result["id"])
        return result
