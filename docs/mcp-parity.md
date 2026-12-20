# CPE 5.0 & MCP Feature Equivalence Matrix

This document defines the functional equivalence between **Classic Pattern Explorer (CPE) 5.0**
(desktop GUI webview and CLI engine) and the **expanded local MCP server** (`cpe.mcp`).

The CPE 5.0 MCP server exposes 20 dedicated tools with tool-level parity for
CPE 5.0's core analytical, retrieval, ingestion, and export workflows while maintaining
host-selected path capabilities, existing provider safeguards, and philological invariants.
Tool-level parity means the operations remain available through structured tools. It is
not payload parity: by default the tools return references and metadata only, and source
text or canonical records require a matching host `--allow-source-text` grant. Parity does
not remove source-specific restrictions, certify live providers, or grant cloud-processing
rights. See [MCP data policy and source-text delivery](mcp-data-policy.md).

DocuSky retrieval currently covers the first provider page in MCP. The desktop's
manual continuation to pages 2–5 is not exposed as an MCP tool; MCP result cursors
only page the candidates already collected. Desktop-only workflows outside the
20-tool MCP parity surface (Review notebook, Candidate/Paste collation comparison,
and Word `.docx` import) remain local desktop GUI features.

---

## 1. Feature Equivalence Matrix (Category A: Research Functions)

The numbering below preserves the exact baseline established in the independent parity inventory (`A.01`–`A.20`):

| ID | Research Function | CPE 5.0 GUI / CLI Origin | MCP 5.0 Tool Implementation | Parity Status | Evidence & Functional Invariants |
|---|---|---|---|---|---|
| **A.01** | **Two-Box Compound Search** | `cpe/gui/service.py:search_pair`<br>`cpe/cli.py:_pair` (`cpe/match/pair.py:pair_spec`) | `search_pattern(mode="pair", ...)`<br>`search_sources(mode="pair", ...)` | **Tool parity** | The same GUI pair defaults; CLI range constraints and sentence/clause scope are available through run_cli_export(mode=pair). `likely` and `less` are legacy display groups, not probabilities or grades. Source text and records follow the host's source-text grant. |
| **A.02** | **Single-Box Word Search** | `cpe/gui/service.py:search_words`<br>`cpe/cli.py:_search` | `search_pattern(mode="words", ...)`<br>`search_sources(mode="words", ...)` | **Tool parity** | Single-box boolean queries (`AND`, `OR`, `NOT`/`-`, exact `"phrase"`, proximity `NEAR/n`, and `/regex/`). Validates against provider query grammar limits. |
| **A.03** | **Multi-Pattern DSL Matching** | `cpe/gui/app.py` (`mode="pattern"`)<br>`cpe/gui/patterns.py`<br>`cpe/cli.py:_match` | `search_dsl(source_id, expression, pattern_file)` | **Tool parity** | Executes full Literary Sinitic pattern DSL queries across local folders using inline expressions or multi-pattern TOML files via shared `cpe.gui.patterns.search`. The GUI's online routes return `dsl_local_only` without network dispatch; MCP `search_dsl` has no online route: its schema accepts only `local`–`local4` as `source_id`, so an online source ID fails argument validation (and a direct `Workspace.search_dsl` call returns `bad_request`) before any client call or network request. When source text is granted in MCP or exported from GUI, serializes exact `cpe.result/1` JSONL records; non-pair shapes retain `classification_unreviewed` pending researcher review ([safeguard details](mcp-dsl-classification.md)). |
| **A.04** | **Text Normalization Engine** | `cpe/normalize/options.py`<br>`cpe/match/engine.py:Settings` | `configure_workspace(normalization=...)`<br>`cpe/mcp/runner.py` startup flags | **Tool parity** | Full runtime and startup control over variant character mappings (`variants.toml`), variation selectors (`keep`/`delete`), whitespace, line breaks, and interlinear notes (`barrier`/`join`). |
| **A.05** | **Local Corpus Ingestion** | `cpe/local/txt.py`<br>`cpe/gui/service.py:Library.load` | `inputs` argument<br>`manage_library(action="load", ...)` | **Tool parity** | Scans UTF-8 `.txt`, `.md`, and `.texts.jsonl`. Honors `NAME.txt.manifest.toml` metadata (title, era, year range, edition). Excludes dot-prefixed entries and directory symlinks/junctions; existing readable file-symlink behavior is preserved within allowed roots. |
| **A.06** | **Multi-Slot Local Workspace** | `cpe/application/library_service.py:LibraryService`<br>`cpe/gui/app.py:local_libraries`, `activate_local` | `manage_library(action="activate"/"load", source_id="local2", ...)` | **Tool parity** | Provides 4 isolated local library slots (`local`, `local2`, `local3`, `local4`) with independent root directories and error states. The desktop and MCP workspace use the same slot service. |
| **A.07** | **Dynamic Library Reload** | `cpe/gui/app.py:reload_local`<br>`cpe/application/library_service.py:LibraryService` | `manage_library(action="reload", source_id=...)` | **Tool parity** | Re-scans open slot folders for file additions, modifications, or deletions without server restart, invalidating in-flight work while preserving already-published immutable search IDs and active slot configurations. |
| **A.08** | **Repository 1: ITKC One-Shot Search** | `cpe/itkc/adapter.py:fetch`<br>`cpe/gui/online.py:search_itkc` | `search_pattern(source_id="itkc", ...)`<br>`search_sources(source_ids=["itkc"], ...)` | **Tool parity** | One-shot search across classical originals (`GO_AA`, `MO_AA`, `KP_AA`). Enforces mandatory local logging (`--itkc-log`), a 1.0 s request interval (the ITKC client default, which MCP does not expose as a setting), and the session call cap. |
| **A.09** | **ITKC Staged Collection Sessions** | `cpe/gui/app.py:start_itkc_search`<br>`advance_itkc_search`, `itkc_search_page` | `itkc_search(action="start"/"advance"/"page"/...)` | **Tool parity** | Multi-stage session manager advancing one collection at a time (`GO_AA` → `MO_AA` → `KP_AA`) on demand with immutable revisions and page retrieval. As in the GUI, pages keep provider order unless the collected rows are explicitly sorted (`sort_received=true`, see A.14). |
| **A.10** | **Repository 2: NDL Search** | `cpe/ndl/adapter.py:fetch`<br>`cpe/gui/online.py:search_ndl` | `search_pattern(source_id="ndl", ...)` | **Tool parity** | National Diet Library search on longest term (>= 2 chars) with local excerpt matching. Enforces rate limits and schema validation. |
| **A.11** | **Repository 3: CBETA Search** | `cpe/cbeta/adapter.py:fetch`<br>`cpe/gui/online.py:search_cbeta` | `search_pattern(source_id="cbeta", ...)` | **Tool parity** | CBETA API search for longest term with local structure matching. Rejects invalid schemas/counts (`num_found`). `era`/`era-desc` reach the provider as `order=time_from+`/`-` and are reported in `server_sort` (A.14). |
| **A.12** | **Repositories 4–26: Online Sources** | `cpe/gui/online.py`<br>the shared provider adapters | `search_pattern(source_id=...)`<br>`search_sources(source_ids=[...])` | **Tool parity** | Exposes all 23 remaining online sources including Cyber Seodang, DocuSky, HistoryDB, Sillok, NRICH, ITH, NAHF, Viet Dien, SAT, AKS Archive, SHIPS, Digital Engishiki, THDL, CSID, CAND, Kyujanggak, Juyan Han Slips (`woodslip`), Nabunken Mokkanko (`mokkanko`), Rekidai Hoan (`ryuoki`), DILA Buddhist Temple Gazetteers (`fosizhi`), Oegyujanggak Uigwe (`uigwe`), NRICH Korean epigraphy (`nrich_epigraphy`) and Jicheng (`jicheng`) via `SourceRegistry`. Jicheng prepares a form link only. Reference-only routes never receive invented records or positions; default rows withhold provider excerpts and require the matching source-text grant. |
| **A.13** | **Provider Catalogs & Profiles** | `cpe/gui/app.py:docusky_catalog`<br>`historydb_catalog`, `nahf_catalog`, `kyudb_catalog`<br>`cpe/gui/external.py:SHIPS_DATABASES` | `get_source_catalog(source_id=...)` | **Tool parity** | Pages reviewed and unreviewed DocuSky databases, HistoryDB items, NAHF categories, four Kyujanggak groups and seven SHIPS browser database choices. Kyujanggak IDs map to `options.kyudb_collection` and SHIPS IDs to `options.ships_database`. Catalog IDs page a cached response without repeated provider calls (8 catalogs, 15-minute idle TTL, 8 MiB separate serialized budget). |
| **A.14** | **Result Sorting (Source vs Era)** | `cpe/gui/app.py:save_sort`<br>`cpe/gui/search_session.py:sorted_rows`<br>`cpe/gui/sort_scope.py`<br>`cpe/gui/static/result-state.js:effectivePanelSort`<br>`cpe/gui/static/app.js:renderPanelSortScope` | `search_pattern(sort=..., sort_received=...)`<br>`search_sources(...)`, `search_dsl(...)`<br>`itkc_search(action="page", ...)`<br>`reorder_search(search_id, sort=...)` | **Tool parity** | Orders rows by `source`, `era` (oldest first) or `era-desc` (newest first); undated rows remain last. Local results are sorted completely. CBETA receives the order as a provider request and Sillok keeps its ascending annals order; both report `server_sort` and are never re-sorted locally. Other online rows keep provider order unless `sort_received=true` sorts only the received sample. Every snapshot reports `sort_scope` (scope, partial flag, dated counts, date kinds, the GUI's notice) and a sort warning code; see [Result order and sort scope](mcp.md#result-order-and-sort-scope). Shared rules live in `cpe/gui/sort_scope.py`; the GUI's JavaScript panel logic mirrors them. |
| **A.15** | **Pagination & Result Snapshots** | `cpe/gui/static/app.js` (DOM paging)<br>`cpe/gui/search_session.py:page` | `get_search_results(search_id, cursor)` | **Tool parity** | Provides snapshot sessions (bounded to 8 sessions, 15 min TTL, 64 MiB shared serialized-retention budget, 256 KiB wire response budget with 512B protocol reserve) with opaque cursor navigation without re-querying providers. |
| **A.16** | **Batch Release Import & Staging** | `cpe/local/batch.py`<br>`cpe/gui/service.py` | `import_local_release(path, batch=True, background=...)` | **Tool parity** | Imports every official release ZIP or XML file in a directory, each as one complete release (a multi-work release installs several works), into validated bundle folders with cycle protection, collision detection, root isolation, per-work locks, collision preflight and recovery on partial publication failure. `background=True` exposes non-blocking progress/cancel via `manage_import`. A multi-work import is not a filesystem-wide atomic transaction. |
| **A.17** | **CTP Import Pipeline** | `cpe/gui/app.py:import_ctp`<br>`save_ctp_key`, `ctp_key_set` | `import_remote_release(provider="ctp", ...)` | **Tool parity** | Retrieves chapters/works from ctext.org, formats structural manifests, and writes into active library slot. API key resolved securely via `--ctp-key-env`. |
| **A.18** | **External Preview & Ingestion** | `cpe/gui/app.py:start_external_preview`<br>`external_progress`, `import_external` | `preview_import(...)`<br>`manage_import(action="progress"/"unit"/"commit", ...)` | **Tool parity** | Progress polling, unit inspection, reports and researcher-confirmed import for Gutenberg, NDL, RISE, CBETA, NIKH and Dunhuang. Dunhuang uses the same offline witness reader and fragment boundaries as the desktop. |
| **A.19** | **Dataset & Release Installation** | `cpe/gui/app.py:datasets`<br>`import_dataset`, `import_releases`, `start_release_download` | `get_import_catalog(provider="portal")`<br>`import_remote_release(provider="portal", ..., background=...)`<br>`manage_import(action="progress"/"cancel", ...)` | **Tool parity** | Discovers and installs listed public corpus release archives directly into local library slots, with optional non-blocking progress and cooperative cancellation for portal jobs. |
| **A.20** | **Export Pipeline (CSV & JSONL)** | `cpe/gui/app.py` (`pick_export_path`, `export_results`)<br>`cpe/cli.py`, `cpe/export/snapshot.py` | `run_cli_export(...)`<br>`export_search_snapshot(...)` | **Tool parity** | Direct CLI pipeline: `run_cli_export` writes canonical `.csv`, `.jsonl`, and `.run.json` locally. GUI and MCP share `cpe/export/snapshot.py`: GUI exports displayed panels (including ITKC `displayedRevision`) to chosen CSV (`utf-8-sig`, formula-guarded) or JSONL (`cpe.gui.snapshot-row/1`) plus `.meta.json` (`cpe.gui.snapshot/1`) without re-querying providers; MCP writes `cpe.mcp.snapshot/1` and `cpe.mcp.snapshot-row/1` respecting host source-text grants. Existing outputs require explicit overwrite/force; loaded source inputs are protected. |

Tool parity here means the underlying operation and tool remain available. It does not
mean every row carries the same payload: a missing source-text grant changes the
projection, not the tool list or provider opt-in. `evidence_scope`, `group_semantics`
and `text_views` describe evidence and display semantics; they do not turn a candidate
into a verified reading.

---

## 2. Category B: Presentation-Only Desktop Webview Features (Excluded from Parity)

These features belong strictly to the native graphical user interface (`cpe/gui/static/` and pywebview) and do not represent semantic research data or analytical capability:
1. **Desktop Window Management**: `cpe/gui/app.py:open_window`, `set_title`, `home_icon` base64 favicon delivery, pywebview bridge lifecycle (`window.pywebview.api`).
2. **GUI Internationalization Menus**: 6-language UI catalog selection (`ko`, `ja`, `zh-Hans`, `zh-Hant`, `vi`, `en`), `save_language`, `saved_language`, `languages()`, `catalog(code)`. (Note: Source text is never converted by UI language).
3. **Interactive UI Shell & Layout**: responsive source comparison grid and CSS containers, search guide popover icons, offline work-to-DB finder selector (`cpe/gui/work_finder.py`), input box focus transitions, keyboard shortcuts.
4. **Native OS File Pickers & System Links**: Native desktop directory dialogs (`pick_folder`, `choose_folder`, `pick_external_xml`) and default browser launcher (`open_link`).

---

## 3. Category C: Developer-Only & Experiment Tooling (Excluded from Parity)

These tools and commands are developer/maintainer utilities, packaging scripts, and research probe experiments rather than end-user MCP query services:
1. **Matcher Evaluation Harness (`cpe eval`)**: `cpe/cli.py:_evaluate`, `cpe/eval/report.py`. Benchmarks pattern candidates against gold JSONL datasets, reporting recall with 95% Wilson score intervals, reference-only precision and slot A exact/overlapping counts. While `cpe.eval` is retained in the source distribution as a CLI subcommand, it is excluded from MCP tool exposure.
2. **ITKC Server Probe Suite (`cpe probe`)**: `cpe/cli.py:_probe`, `cpe/itkc/probe.py`. Plans and runs empirical experiments E0–E7 on live ITKC API endpoints with call budgets and dry-run reporting. Retained in the source distribution as an offline/manual CLI subcommand, excluded from automated MCP tools.
3. **Packaging & Build Scripts**: Standalone PyInstaller build scripts (`scripts/build_exe.py`, `scripts/build_mcp.py`) and automated test suites (`tests/`) require a development git checkout and are not shipped inside runtime distribution archives or release executables. In contrast, `hatch_build.py` is shipped in the source distribution archive to support standard `uv`/`pip` source builds.
4. **Gold Validation CLI (`cpe gold`)**: `cpe/cli.py` (`_gold_sentences`, `_build_gold`, `_validate_gold`). Developer/researcher tooling for reading passage offsets and authoring or validating gold evaluation JSONL files; excluded from MCP tools.

---

## 4. Architectural Invariants for MCP Parity

The MCP server adheres strictly to the project's core research invariants:

1. **Philological Primacy (Literary Sinitic on Its Own Terms)**:
   - Modern Chinese grammar, punctuation habits, or dictionaries never dictate Literary Sinitic segmentation or pattern matching.
   - Truncated excerpt boundaries always append an ellipsis `…`, even after editorial punctuation (Spec 11).
   - `likely` and `less` never acquire a probability, evidence grade or verified-reading claim; no automated classical reading is supplied.
   - General DSL patterns outside pair-like shape are conservatively assigned `less` with `classification_unreviewed` as an absence-of-review marker pending scholarly decision ([mcp-dsl-classification.md](mcp-dsl-classification.md)).
2. **Evidence and Payload Semantics**:
   - `evidence_scope` distinguishes structural candidates, literal occurrences, provider references and unknown payloads. Reference-only routes never receive invented records or positions.
   - `group_semantics` states that legacy groups are display order only; `text_views` separates marked display from normalized/source record ranges.
   - A matching `--allow-source-text` grant is required before display text or canonical records are delivered. The grant leaves an allowed canonical record unchanged.
   - [Compact responses](mcp.md#compact-responses) share repeated descriptions within one source list or one result page. The same grant and evidence rules apply to both formats.
3. **Research Data Safeguards**:
   - Zero-result responses are never inferred from malformed provider envelopes; unknown schemas return explicit error codes (`source_failed`).
   - Legitimate explicit zeroes (`count == 0` or empty results at valid offsets) are preserved.
   - Existing per-adapter intervals, query constraints and session call caps are preserved and shared across tool calls; no additional provider-wide coverage is implied.
4. **Security & System Safety**:
   - Directory scans and batch imports prevent symlink/junction path escapes and cyclic traversals.
   - CSV outputs use the existing excel_safe guard inside quoted fields for formula-like cells, including leading whitespace and fullwidth variants. This is not a universal spreadsheet safety claim; JSONL source strings remain unchanged.
   - Tool operations are strictly bounded by `--read-root` and `--write-root`; path access is not source-text disclosure.

---

## 5. Limitations & Current Verification Boundary

1. **Version Literal**: Version `5.0` sharing the same committed search core as the desktop GUI and CLI.
2. **Distribution Scope** — Windows executable and Python packages for GitHub Releases. No PyPI, MCPB or Registry distribution.
3. **Test Boundary**: Verified through automated protocol, unit, and regression test suites. Not certified on live proprietary AI clients (Claude Desktop, Claude Code) or non-Windows hosts.
4. **Third-Party Providers**: Online searches and remote imports require Internet access and agreement with third-party institutional terms. Tests never call live provider endpoints.
5. **Source-text Grant**: `--allow-source-text` is a host decision after rights review, not a provider licence, legal clearance, zero-retention guarantee or proof of a local model. The development inventory contains 26 online routes; the initial 19-route review is a route map, not 19 cloud approvals, and later additions (`woodslip`, `mokkanko`, `ryuoki`, `fosizhi`, `uigwe`, `nrich_epigraphy`, `jicheng`) require separate rights checks. Viet Dien records an explicit AI/MCP workflow plus data attribution; NDL Next Digital Library records Public Domain Mark data with separate API conditions; other routes retain per-work and unknown restrictions. See the [data policy](mcp-data-policy.md).
6. **Export Fidelity**: Snapshot CSV now carries the reference/evidence metadata columns, but structured values are serialized as JSON text. Snapshot JSONL is the better machine-fidelity form for nested values. `run_cli_export` writes canonical files locally; the tool returns `count`, `files` and `mode`, with file entries identifying outputs rather than contents, and cannot control other host tools that may read those files.
