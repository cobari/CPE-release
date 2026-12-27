# Local MCP Server

Classic Pattern Explorer exposes its research corpus search, library management,
import pipelines and export engines to AI clients through a local stdio MCP
(Model Context Protocol) server. The GUI, CLI and MCP server share the same CPE
core version (`5.1`). MCP is an
additional headless interface, not a second matcher or a public web service.
This implementation uses the official
[Python SDK v2](https://py.sdk.modelcontextprotocol.io/).

All 25 tools remain registered, but result payloads are host-gated. The default
is **references and metadata only**: display excerpts, source positions,
canonical records and raw import-unit text are withheld unless the host starts
the server with a matching `--allow-source-text` grant. A grant is not a
provider licence or a legal clearance. See
[MCP data policy and source-text delivery](mcp-data-policy.md).

---

## 1. Installation & Quickstart

Install Python 3.11 or newer and [uv](https://docs.astral.sh/uv/), then run from
the project repository:

```sh
uv sync --extra mcp
uv run --extra mcp cpe mcp path/to/texts
```

The command above is the **breaking default**: searches work, but rows contain
references and metadata rather than source text or canonical records. To show
text from the local `local` slot, add its grant:

```sh
uv run --extra mcp cpe mcp path/to/texts --allow-source-text local
```

Use `local2`, `local3` or `local4` when the folder belongs to one of those slots.
`--allow-source-text` is repeatable and has no `all` value. It accepts
local and online source identifiers (4 local slots and 35 online sources),
`docusky:DATABASE` (the catalogue's exact
`source` value; internal profile codes are not identifiers), and
`import:gutenberg|ndl|rise|cbeta|nikh-partial|dunhuang|dmct|shijing-net`. Online access and import access
are separate decisions; see the examples below.

`cpe-mcp` (when installed or packaged) and `python -m cpe.mcp` accept the same
arguments. The server listens on `stdin` for JSON-RPC protocol messages and writes
protocol responses exclusively to `stdout`. Human-readable diagnostics and logs
go to `stderr`. The process exits cleanly when the client closes `stdin`.

### Client Configuration Template

Below is a **references-only** stdio client configuration (e.g. for Claude Desktop,
Claude Code, or compatible MCP hosts). Replace `/absolute/path/to/CPE` and
`/absolute/path/to/texts` with absolute paths on your system:

```json
{
  "mcpServers": {
    "cpe": {
      "command": "uv",
      "args": [
        "--directory", "/absolute/path/to/CPE",
        "run", "--extra", "mcp", "cpe", "mcp",
        "/absolute/path/to/texts",
        "--enable-online", "itkc",
        "--itkc-log", "/absolute/path/to/itkc-requests.jsonl",
        "--read-root", "/absolute/path/to",
        "--write-root", "/absolute/path/to/output"
      ]
    }
  }
}
```

That configuration returns no local or ITKC source text. Add source grants as
separate arguments; they do not follow automatically from `--enable-online`,
`--enable-import`, `--read-root` or `--write-root`:

```text
--allow-source-text local       # local files in the local slot
--allow-source-text itkc        # ITKC excerpts and canonical records
--allow-source-text import:ndl  # direct NDL import-unit text
```

For the standalone Windows executable (`cpe-mcp.exe`, available from
[CPE releases](https://github.com/cobari/CPE-release/releases) or built
locally with `scripts/build_mcp.py`), use its absolute path as `command` and pass
startup flags in `args`. It does not require an active Python runtime environment.
Do not use `cpe-gui.exe` as the MCP command:

```json
{
  "mcpServers": {
    "cpe": {
      "command": "C:\\Tools\\CPE\\cpe-mcp.exe",
      "args": [
        "C:\\Corpus\\texts",
        "--read-root", "C:\\Corpus",
        "--write-root", "C:\\Corpus\\output"
      ]
    }
  }
}
```

`get_workspace` reports the running process's `build.commit` and
`build.dirty`. The latter records whether tracked files had changes at build
time. Start a fresh MCP session after replacing the executable and compare its
`build.commit` with the intended Git revision. Both values are null for a
process without embedded Git build metadata.

### Preflight Checks & Config Helper

Three helper flags inspect a setup before a host launches the server. Each exits
without starting the stdio server and makes no network requests.

```sh
uv run --extra mcp cpe mcp --version
uv run --extra mcp cpe mcp path/to/texts --doctor
uv run --extra mcp cpe mcp path/to/texts --doctor --json
uv run --extra mcp cpe mcp path/to/texts --enable-online itkc --itkc-log itkc-requests.jsonl --print-config
```

- `--version` prints the CPE package version, optional `mcp` SDK status/version,
  and the embedded Git commit of a standalone build. It exits without loading
  inputs or starting stdio.
- `--doctor` runs local checks only: host configuration, `--itkc-log` and
  `--workspace-state` path-role collision guards, the optional `[mcp]`
  dependency, path policy (`--read-root`, `--write-root` and the input paths),
  normalization and variant settings, input readability, non-mutating
  `--workspace-state` lockability, and whether `--ctp-key-env` is set. It prints
  a human-readable report to `stdout`. Add `--json` for the same report in
  machine-readable form; `--json` is valid only with `--doctor` and exits with
  status 2 otherwise, including beside `--print-config`, whose output is
  already JSON.
- `--ctp-key-env` is reported as present or absent only. The check never prints
  or otherwise exposes the secret value.
- `--print-config` validates the startup flags and prints a ready-to-paste
  `mcpServers.cpe` JSON snippet that matches the options you passed. It keeps
  the breaking references-only default: host grants such as
  `--allow-source-text`, `--enable-online`, `--enable-import`, `--read-root` and
  `--write-root` appear in the snippet only when you passed them explicitly. The
  snippet does not contain the CTP key value.

---

## 2. Host Authorization & Security Model

To prevent unauthorized file access, remote network abuse, or credential leaks,
the MCP server operates under a strict host authorization model configured at
startup:

| Startup Argument | Default | Description |
|---|---|---|
| `inputs` (positional) | None | Initial UTF-8 text files, folders, or CPE `.texts.jsonl` bundles loaded into `local`. |
| `--library SLOT FOLDER` | None | Assigns specific folders to slots (`local`, `local2`, `local3`, `local4`). |
| `--read-root PATH` | None | Authorizes tool reads under `PATH`. Can be repeated. This is a path capability, not source-text disclosure. |
| `--write-root PATH` | None | Authorizes tool writes/reads under an existing folder `PATH`. Tool writes are disabled unless granted; explicitly configured state and ITKC log files are separate host destinations. This is a path capability, not source-text disclosure. |
| `--enable-online SOURCE` | None | Allows access to an online repository (`all`, `docusky:DATABASE` with the catalogue's exact `source` value, or any of the 35 online source identifiers: `itkc`, `ndl`, `cbeta`, `cyberseodang`, `docusky`, `historydb`, `sillok`, `nrich`, `ith`, `nahf`, `vietdien`, `sat`, `aksarchive`, `ships`, `engishiki`, `thdl`, `csid`, `cand`, `kyudb`, `woodslip`, `mokkanko`, `ryuoki`, `fosizhi`, `uigwe`, `nrich_epigraphy`, `jicheng`, `diary`, `regional`, `jozen`, `jurin`, `shinshu`, `sinoryukyu`, `huidian`, `sinicacorp`, `waks`). Repeat as needed. Bare `docusky` enables all `docusky:DATABASE` targets; `docusky:DATABASE` enables only that database. Access does not return source text; add a separate `--allow-source-text` grant. |
| `--allow-source-text SOURCE` | None (references only) | Host permission to return display text, provider excerpts and canonical records for one source or import. Repeat; no `all`. Accepts `local`–`local4`, the online source IDs listed above, `docusky:DATABASE` with the catalogue's exact `source` value, or an import scope (`import:gutenberg`, `import:ndl`, `import:rise`, `import:cbeta`, `import:nikh-partial`, `import:dunhuang`, `import:dmct` or `import:shijing-net`). Internal profile codes are not database identifiers. This is not a provider licence. |
| `--itkc-log PATH` | None | Required local request log path whenever `itkc` is enabled. |
| `--enable-import PROVIDER`| None | Allows import providers (`portal`, `ctp`, `gutenberg`, `ndl`, `rise`, `cbeta`, `nikh-partial`, `dunhuang`, `dmct`, `shijing-net`, or `all`). CBETA, NIKH, Dunhuang, DMCT and `shijing-net` previews need host-readable XML files. The other providers require Internet access. Direct unit text requires a separate grant. |
| `--workspace-state PATH` | Memory | Dedicated, locked MCP JSON state file outside corpus folders and source sidecars. Desktop GUI preferences are never used automatically. |
| `--ctp-key-env VAR` | `CPE_CTP_API_KEY` | Environment variable name holding the CTP API key. Keys are never passed via tool parameters. |
| `--language CODE` | System | Saved interface language setting; MCP descriptions and error codes remain English (`ko`, `ja`, `zh-Hans`, `zh-Hant`, `vi`, `en`). |
| `--sort ORDER` | `source` | Default requested sort order (`source`, `era`, `era-desc`). Online results follow [Result order and sort scope](#result-order-and-sort-scope). |
| `--variants TOML` | None | Variant mapping table for normalization. |
| `--variation-selectors CHOICE` | `keep` | Normalization handling for Unicode variation selectors (`keep` or `delete`). |
| `--whitespace CHOICE` | `keep` | Normalization handling for horizontal whitespace (`keep` or `delete`). |
| `--line-breaks CHOICE` | `delete` | Normalization handling for line breaks (`delete` or `keep`). |
| `--notes CHOICE` | `barrier` | Interlinear note treatment during pattern matching (`barrier` or `join`). |
| `--note-markers OPEN CLOSE` | None | Interlinear note delimiter pair. |
| `--annotation-markers OPEN CLOSE` | None | Attached annotation delimiter pair. |

Normalization settings control how CPE matches local files and checks text
returned by ITKC, NDL, CBETA, DocuSky and Cyber Seodang. They do not expand the
provider's search or change the original characters displayed in results. After
changing these settings, start a new search. Existing snapshots keep their
original matches. Online panels in one search use the settings captured at
its start, including when client initialization overlaps a settings update.

### DILA Buddhist Temple Gazetteers

Use `--enable-online fosizhi` to search the
[official full-text index](https://buddhistinformatics.dila.edu.tw/fosizhi/search/)
with one keyword of up to 20 letters or digits, including Han characters.
The search keeps up to 20 page references from one grouped response.
`occurrences` is the provider's count, `books` counts groups,
`response_items` counts returned page references and `items` counts
retained references. Cursor reads stay within those references.
CPE makes no requests for additional pages, viewer contents or scans.

Check attribution, share-alike conditions and item rights before adding
`--allow-source-text fosizhi`. This separate grant permits display of
available inline excerpts with an exact highlight. Check the linked edition
and context before citing. Neither switch grants third-party processing rights.

### Source-text disclosure grant

`--allow-source-text SOURCE` is an immutable startup grant, separate from every
path, network and import capability. Without a matching grant, retained rows,
snapshot pages, staged ITKC payloads and snapshot exports are projected to
references and metadata. They add `text_withheld: true` and a
`record_withheld` boolean; `record_withheld` distinguishes a suppressed canonical
record from a reference-only row that never had one. `text_views` is changed to
the withheld form, and a `disclosure` object reports `references_only`,
`legal_permission: not_certified` and `model_location: not_verified`. Its
`rights_review` entry marks review as required for the actual work, provider
conditions, host processing and downstream use, and may carry a primary
`reference_url` plus `reviewed_on` date; that URL and date are not a blanket
authorization.

- Local file text is source text. A loaded folder needs its own `local`,
  `local2`, `local3` or `local4` grant even when `--read-root` already allows the
  path.
- Online text needs both provider access and its own grant. `--enable-online` is
  not a disclosure permission; a `docusky` grant covers its databases, and a
  `docusky:DATABASE` grant covers that catalogue database. Internal profile
  codes are not database identifiers.
- Direct import-unit text from `manage_import(action="unit")` needs
  `import:gutenberg`, `import:ndl`, `import:rise`, `import:cbeta`,
  `import:nikh-partial`, `import:dunhuang`, `import:dmct` or `import:shijing-net`. Previews, progress, history and other metadata remain
  available without that grant.
- A grant is fixed for the process lifetime. No tool parameter or successful
  search can add a source or widen the grant.
- A grant is the host's decision after its own rights review. It is not legal
  permission, proof of a local model, or proof of no host retention. See
  [MCP data policy and source-text delivery](mcp-data-policy.md).

### Security Invariants

Explicit startup text files/folders, `--library` folders and the exact
`--variants` file are host read capabilities too. A text file includes its
conventionally named regular manifest sidecar, never the whole parent folder.
An escaping metadata link is not implicitly granted. Cached library metadata
does not rescan the corpus; real loads and exports validate file targets. A path
capability is not a source-text disclosure grant; the two controls are separate.

- **Source-text disclosure**: Default payloads withhold display excerpts, raw
  import-unit text, source positions and canonical records. A matching
  `--allow-source-text` grant is required even for local files and provider rows.
- **Filesystem Isolation**: File-reading and file-writing tools (`run_cli_export`, `export_search_snapshot`, `export_comparison`, `manage_library`, `import_local_release`, `search_dsl(pattern_file)`, `compare_texts(variant_table)`, and `preview_import` for local XML paths) reject any path outside `--read-root` or `--write-root` (`import_remote_release` and `manage_import` also check the active library destination). Symlinks and Windows directory junctions pointing outside allowed roots are rejected. On Windows, host-configured UNC roots (such as `--read-root \\server\share`) are permitted when explicitly passed by the host, whereas Windows device prefixes (`\\?\`, `\\.\`) and any UNC tool argument outside a host-granted UNC root are rejected lexically before path resolution so untrusted UNC tool arguments cannot trigger unintended SMB connections.
- **Credential Protection**: Third-party API keys (such as CTP) are resolved strictly from host environment variables. Tools never accept API keys as parameters and never return stored keys in responses.
- **Provider Safeguards**: The server reuses each existing adapter's request serialization, interval, query grammar and call caps. A persistent client is shared across searches and catalogs; MCP does not reset those budgets for each tool call. `source_cap` means that a source's budget is spent: it applies to that source until the server process restarts, so retrying does not help. Do not restart only to continue a bulk collection. `source_busy` means that ITKC asked for a pause; no request is sent before the time it named, so wait a few minutes before trying again. Automated tests use mock fixtures and never query live servers.

---

## 3. Tool Registry (25 Tools)

The MCP server registers 25 structured tools mapped to CPE 5.1 research workflows.
Registration is not payload parity: unless the host grants source text, searches
return reference rows, imports return metadata, and canonical records are
withheld. Missing grants do not remove a tool or turn a provider failure into an
empty result.

Tool annotations follow these effects. `readOnlyHint` is set only on
`get_workspace`, `list_sources`, `get_source_details`, `find_work_sources`,
`get_search_results`, `read_local_context` and `compare_texts`.
Every tool that publishes a `search_...` snapshot
(`search_pattern`, `search_sources`, `search_dsl`, `continue_docusky_search`,
`reorder_search`) is neither
read-only nor idempotent: each call adds a snapshot, and publishing can evict the
least recently used retained snapshot from memory (files and libraries are not
touched). `run_cli_export`, `export_search_snapshot`, `export_comparison` and
`manage_import` carry
`destructiveHint`: they can replace output files, write reviewed units into the
library, or discard a pending preview. `manage_searches` also carries
`destructiveHint` because `clear` and `clear_all` retire snapshots on request;
annotations apply to the whole tool, so `list` and `cancel` share it. Eviction by
publishing stays non-destructive: it is the bounded retention of in-memory
results, not a request to discard them.

### A. Workspace & Discovery Tools

| Tool | Mode | Description |
|---|---|---|
| `get_workspace()` | Read | Returns the running server's embedded build information, current library slots (`local`–`local4`), folder paths, text counts, source selections, sort orders, normalization settings, and host capabilities (`read_roots`, `write_roots`, the `--enable-online` allowlist as `enabled_online` and the `--enable-import` allowlist as `enabled_imports`, source-text grants). |
| `list_sources(compact, start, page_size)` | Read | Lists 39 source entries (4 local slots + 35 online), plus explicitly enabled DocuSky catalogue databases, with availability, authorization and disclosure status. All arguments are optional. Follow `next_start` until absent or null. Use `get_source_details` for scope and limits. |
| `get_source_details(source_id)` | Read | Detailed English scope, query limitations and source-text policy. ITKC lists the original-text collections queried by CPE. DocuSky reports the selected database, body review status, profile corpora and provider page size. A search requests page 1, and `provider_max_pages` gives how far `continue_docusky_search` can go. Only the default temple-stories database carries its project credits. |
| `find_work_sources(query, start, page_size)` | Read | Finds where a work or collection is held by its title in traditional characters, Korean or romanization. The guide keeps original titles in traditional characters, so a simplified title usually matches nothing. Each online entry gives the `source_id` and `options` for `search_pattern` and whether the host `enabled` it. `releases` give the `identifier` for `import_remote_release`. `matched_in` says whether the title or only the description matched. The guide is offline and covers selected works: a work it does not list may still be held by a source. |
| `get_source_catalog(source_id, ...)` | Network / Read | Pages DocuSky databases, HistoryDB era portals, NAHF categories, Kyujanggak collections, Sino-Ryukyu scopes, Ryukyu archive collections, Academia Sinica tagged corpora and SHIPS databases. Only DocuSky catalogues need network access. |
| `configure_workspace(...)` | Mutate | Updates selected search sources (at most one DocuSky `docusky:DATABASE`), HistoryDB, NAHF, Kyujanggak, Sino-Ryukyu, Ryukyu archive, Academia Sinica and SHIPS provider filters, result sort order, catalog language, or text normalization. `source_options` accepts only `historydb_site`, `nahf_item`, `kyudb_collection`, `sinoryukyu_collection`, `ryuoki_collection`, `sinicacorp_collection` and `ships_database`. Select DocuSky by source ID. |
| `manage_library(action, ...)` | Mutate | Manages the 4 local library slots with `list`, `open`, `load`, `reload` (rescan folder changes), `activate`, or `remove`. After a folder read fails, `get_source_details` reports the error and searches return no snapshot. Fix the folder and use `load` to retry before searching again. |

Supplying `source_options` to `configure_workspace` replaces the saved filter
set. Include any other filters you want to keep. Omit `source_options` to
leave the set unchanged.

For Kyujanggak, `get_source_catalog(source_id="kyudb")` lists six local choices.
Save `GMS`, `GDS`, `GAE`, `MGO`, `ILS` or `NGK` as `kyudb_collection`, or save an empty
string to clear the filter. An unknown code returns `bad_request` and leaves
the workspace unchanged. Both clients ignore a stale code in stored preferences
while retaining other valid filters. An explicit search override must use a
listed code. An empty or unknown code within the length limit returns
`kyudb_collection` before any provider request.

Use one keyword in words mode and pass, for example,
`options={"kyudb_collection":"GAE"}` for royal protocols. The default is
historical documents (GMS). GDS covers old books. MGO includes diplomatic
documents and mixed-script gazettes. ILS searches Ilseongnok and NGK
searches Naegak Illyeok. Both provide dated references, including the native
leap-month flag in reader links. Only the first 20 references can be returned. The selected collection and the series codes on that page are
recorded in `source`. See [Kyujanggak search help](https://kyudb.snu.ac.kr/brd/dbHelp.do).

For SHIPS, call `get_source_catalog(source_id="ships")` to list all seven
database choices. Pass an item's `id` as `options.ships_database` in a word
search, for example `{"ships_database": "dai_nihon"}`. The catalogue is local
metadata. SHIPS, Digital Engishiki, Jicheng, AKS Manuscript Archive and the Korean
History Database require source opt-in to prepare a link. They return an official URL
with no collected rows or hit count. The Korean History Database link opens the portal
of the selected era and does not contain the search term, so enter it there.

For [Jicheng medical texts](https://jicheng.tw/tcm/book/search.html), enable
`jicheng` and use `search_pattern(source_id="jicheng", mode="words", query=...)`
with one keyword of up to 80 letters or numbers, including Han characters.
The URL fills in only the keyword. A reader chooses the books and starts
the search in a browser, which downloads those books in full. Use this
community-edited material for discovery only. Verify the edition separately.

### B. Core Search Tools

For [Rekidai Hoan and Shuri Ofu Shioki](https://ryuoki-archive.jp/ryu-search/),
enable `ryuoki` and call `search_pattern(source_id="ryuoki", mode="words", query=...)`
with one keyword of up to 50 characters. Pass `options.ryuoki_collection` as
`01` (default, Rekidai Hoan critical edition) or `05` (Shuri Ofu Shioki,
early-modern *sōrōbun* and *hentai kanbun*); call `get_source_catalog(source_id="ryuoki")`
for local choices. Collection `07` remains deferred pending an audit of its
modern essays and reference volumes. The archive searches text and annotations.
Both interfaces return up to 10 first-page references. A source-text grant
can include additional citation fields. It never fetches a passage, PDF or image
from this source.

For [Academia Sinica Old and Middle Chinese tagged corpora](https://lingcorpus.iis.sinica.edu.tw/ancient/),
enable `sinicacorp` and pass `options.sinicacorp_collection` as `akiwi`
(default, Old Chinese, 58 works) or `dkiwi` (Middle Chinese, 69 works); `pkiwi`
is excluded. Queries must be a single CP950-encodable keyword of up to 50
characters without spaces or wildcards. Rows link to stable `/ancient/` or
`/middle/` pages rather than ephemeral CGI URLs, and out-of-Big5 bytes are
decoded as U+FFFD and flagged (`sinicacorp_replacement`). Default MCP output
withholds `segment` and `citation` unless `--allow-source-text sinicacorp` is
granted.

For [AKS Korean Studies Promotion Service Outcome Portal](https://waks.aks.ac.kr/etc/guide.aspx),
enable `waks` and call `search_pattern(source_id="waks", mode="words", query=...)`
with one keyword of up to 80 characters without spaces or wildcards. It queries
the `고서·고문서` body index (`sType=para`) and returns up to 10 first-page
references with dual rightsholder/AKS attribution and `achieveView.aspx` links;
mixed Hangul (`waks_mixed_script`) and server-expanded compatibility-ideograph
(`waks_compat`) hits are flagged. Default MCP output withholds `segment` and
`citation` unless `--allow-source-text waks` is granted.

Enable `diary` for the [Korean Studies Institute diary articles](https://diary.ugyo.net/)
or `regional` for [four Korean archives](https://record.or.kr/board/help).
Use `mode="words"` with one keyword of up to 80 characters without spaces
or wildcards. Each call returns up to 20 first-page references. The diary
total counts articles (GS). The regional total includes catalog records
and modern material. Titles and descriptions may match. Neither route
returns grammatical grades. The default policy withholds excerpts. Even
with a source grant, a regional record can show text only for eligible
Honam Institute records. Some archive links use unencrypted HTTP.

Three Japanese sources accept `mode="words"` and return metadata only,
including when the host has a source-text grant.

- [Jōdo-shū Zensho](https://jodoshuzensho.jp/jozensearch_post/howto/)
  (`jozen`) returns up to 50 first-page line references. The database
  expands variants. Check the actual spelling and editorial layers.
- [Nihon Jurin Sōsho](https://www2.sal.tohoku.ac.jp/jurin/about.html)
  (`jurin`) searches text and catalog fields of records marked 漢文.
  Its first ten references link to punctuated readers. Only a catalog
  field may match. Use a keyword that round-trips through CP932.
  Both `jozen` and `jurin` accept a single keyword up to 50 characters
  without whitespace, wildcards or periods.
- [Hongwanji original editions](https://j-soken.jp/cgi-bin/kensaku2.html)
  (`shinshu`) accepts one keyword of up to 30 Han characters. CPE selects
  options 01–07 and 48–59 and shows up to 20 distinct locations. The
  provider total can include duplicates. The link opens the form for
  manual verification. Check the [publication rules](https://j-soken.jp/cgi-bin/about.html).

**Public keywords only.** `itkc`, `csid` and the NTU sources `sinoryukyu`
and `huidian` transmit keywords and results over unencrypted HTTP. Check the active
source list before reusing a saved search or sending a multi-source
query. Enable each source explicitly or through the host's `all`
setting. For the NTU sources use `mode="words"` with one keyword of at
most 50 characters without spaces or wildcards. Neither route returns
grammatical grades.
Both withhold excerpts by default.

- [Sino-Ryukyu](http://sino-ryukyu.digital.ntu.edu.tw/) returns up to
  20 references from page one. Call `get_source_catalog(source_id="sinoryukyu")`
  offline. Set `sinoryukyu_collection` to `all` (default) or
  `exclude_rekidai` to omit 歷代寶案 before paging. Use these codes in
  saved filters or individual search options. An empty saved value clears
  the filter. Empty or unknown search overrides fail before HTTP with
  `sinoryukyu_collection`. The provider can expand variant characters.
  A `sinoryukyu_variant` row only confirms a provider spelling in the excerpt.
- [Qianlong Huidian and Zeli](http://cspis.digital.ntu.edu.tw/system.php)
  reports separate `huidian_total` and `zeli_total` counts. CPE keeps
  up to 20 primary references across both blocks, Huidian first. The
  provider returns one document. A response over 2 MiB fails without
  partial results. Repeat the query in the linked form to check each ID.

For [NRICH Korean inscriptions](https://portal.nrich.go.kr/kor/ksmUsrList.do?menuIdx=584),
enable `nrich_epigraphy` and use `mode="words"` with one keyword of up to
50 characters. The public all-fields form returns at most ten first-page
references in CPE. A listed transcription may be unrelated to the query.
Open the official record to check the relevant text and KOGL conditions.
The separate `nrich` source covers wooden tablets. Each source needs its
own access grant when enabling individual sources.

| Tool | Mode | Description |
|---|---|---|
| `search_pattern(source_id, ...)` | Search | Searches a single source in compound two-box (`mode="pair"`) or single-box (`mode="words"`) mode and saves a query snapshot. `options` overrides each supplied key in the saved filters for this search. The allowed keys are `historydb_site`, `nahf_item`, `kyudb_collection`, `sinoryukyu_collection`, `ryuoki_collection`, `sinicacorp_collection` and `ships_database`. Any other key or a value longer than 64 characters returns `bad_options`. `sort` defaults to the workspace sort. Both `sort` and `sort_received` follow [Result order and sort scope](#result-order-and-sort-scope). |
| `search_sources(source_ids, ...)` | Search | Runs multi-panel search across up to 4 selected sources (at most one DocuSky database) as separate panels. CPE collects the panels concurrently and reserves storage in request order. A panel that cannot fit alongside earlier panels returns `storage_limit` without a search ID. The successful panels become available together. Each panel reports its own `sort_scope`. If the combined result does not fit the response budget after source-text projection, each panel drops `rows`, `omitted` and `warnings` and sets `first_page_omitted`; if that still does not fit, each panel keeps only `source_id` and `search_id` (or `error`) and the result sets `panel_metadata_omitted`. Every successful panel's `search_id` is always returned; `get_search_results(search_id, cursor="")` reads its first page. |
| `search_dsl(source_id, ...)` | Search | Executes full Literary Sinitic pattern DSL queries on local libraries using an inline `expression` or a multi-pattern TOML `pattern_file`. `source_id` accepts only `local`–`local4`; an online source ID fails argument validation without a provider request (there is no `dsl_local_only` answer as in the GUI). Non-pair pattern shapes are conservatively placed in `less` with `classification_unreviewed` pending researcher review ([rationale](mcp-dsl-classification.md)). `sort` defaults to the workspace sort and reorders the complete local result. |
| `itkc_search(action, ...)` | Search | Stepped multi-collection ITKC session: `start`, `advance` (steps `GO_AA` → `MO_AA` → `KP_AA` on demand), `page`, `status`, `cancel`, or `clear`. One session is kept: `start` replaces it, also when the new session's first collection fails or is cancelled. A start refused by the memory limit leaves the earlier session readable. `page` keeps the collected rows in provider order unless `sort_received=true`; each page reports `sort_scope`. |

### C. Snapshot Navigation & Session Tools

| Tool | Mode | Description |
|---|---|---|
| `get_search_results(search_id, cursor, compact)` | Read | Reads an existing query snapshot without re-querying providers. The cursor defaults to the first page. The optional `compact` flag shares repeated descriptions within the page. |
| `read_local_context(search_id, row_id, before_chars, after_chars)` | Read | Reads more of the original text around one local result. `row_id` is the row's `id`. It returns `before_text`, `match_text` and `after_text` verbatim with their positions in the source text, up to 10,000 characters on each side (default 1200). It needs the source-text grant of that slot and otherwise returns `source_text_disabled`. Online results return `local_context_unsupported`: open their link. If the file changed after the search, the tool returns `local_context_stale` until you search again. |
| `compare_texts(witnesses, ignore_punctuation, group_variants, variant_table, start, page_size)` | Read | Compares 2 to 4 texts character by character against the first one. Give each entry of `witnesses` as `{"search_id": ..., "row_id": ...}` or `{"text": ...}` (up to 20,000 characters). `sites` lists each difference with its position in the base (`base_src`) and the reading of every other text: `diff`, `omit`, `insert`, `variant` or `equal`. At most 500 differences are kept, and `total_sites` gives the full number. See [Character comparison](#character-comparison). |
| `continue_docusky_search(search_id, page_size, compact)` | Search | Requests the next provider page of a DocuSky search and returns a new `search_id` with the earlier rows and the added ones. The earlier rows keep their `id`, and the earlier snapshot stays readable. One call sends one provider request. Call it only when the researcher wants more records than those received. DocuSky results carry `continuation` (`page`, `max_pages`, `page_size`, `records`, `total`, `has_more`): reviewed databases allow up to 5 pages in total, others only page 1. Without a further page it returns `no_more_pages`. A search that was already continued returns `already_continued` with `continued_search_id` and sends nothing. `page_repeated` means that the provider returned only records already received, and it ends the paging. `normalization_changed` means that the normalization settings differ from those of the search: search again. Other sources return `continuation_unsupported`. |
| `reorder_search(search_id, sort, ...)` | Snapshot | Publishes an existing snapshot in memory in `source`, `era` (oldest first), or `era-desc` (newest first) order without searching again. Local snapshots are re-sorted fully; online snapshots follow the same `sort_received` rule as `search_pattern`, and a CBETA/Sillok server order is never reversed locally. |
| `manage_searches(action, ...)` | Mutate | Manages active snapshot sessions: `list`, `cancel` (stops running workers), `clear`, or `clear_all`. |

### D. Text Import & Ingestion Tools

| Tool | Mode | Description |
|---|---|---|
| `get_import_catalog(provider, ...)` | Network / Read | Lists available public datasets (local curated metadata for `portal` releases; queries remote pages for MPIWG `rise` catalogs and section trees). |
| `import_local_release(path, batch, background)` | Import | Imports a local `.zip`/`.xml` release or the AKS diary `.csv` (15172682), or runs a batch folder import with cycle and collision protection. A batch ignores other files, including unrelated CSV files. With `background=True`, returns a job ID and releases the workspace lock during conversion so `manage_import(progress/cancel)` can poll or stop it. |
| `import_remote_release(provider, identifier, background)` | Download | Downloads and imports pre-packaged corpus releases (`portal` dataset packages or CTP chapters/works). With `background=True` (`portal` only), returns a job ID for non-blocking `manage_import(progress/cancel)`. |
| `preview_import(provider, address, revision)` | Download | Starts a preview without committing a bundle. Gutenberg, NDL and RISE use provider addresses. CBETA, NIKH, Dunhuang, DMCT and `shijing-net` read local XML. CBETA also requires a revision. |
| `manage_import(action, ...)` | Mutate | Controls preview and background release lifecycles: `progress`, `cancel`, inspect `unit`, `discard`, `history`, export verification `report`, or `commit` reviewed text to library folder (requires `researcher_confirmed=True`). `kind="auto"` resolves tracked release job IDs automatically. `unit` returns raw text only with `import:PROVIDER`; previews, progress and history remain metadata without it. |

### E. Research Data Export Tools

| Tool | Mode | Description |
|---|---|---|
| `run_cli_export(mode, inputs, ...)` | Export | Direct CLI-parity exporter: matches pattern files or queries on inputs and writes canonical `.csv`, `.jsonl`, and `.run.json` locally under `--write-root`, with the existing quoted-field tab-prefix CSV formula guard; JSONL source text is not rewritten. Pair slot bounds `a_min`, `a_max`, `b_min` and `b_max` accept 1 to 999999, as the CLI's `--a`/`--b` do. The tool returns `count`, `files` and `mode`; file entries identify written outputs, not file contents. Inputs are text files or `.texts.jsonl` bundles. A folder or missing path returns `inputs_not_files`, and a `pattern_file` that is not a file returns `pattern_read_failed`. |
| `export_comparison(witnesses, output_prefix, format, ...)` | Export | Writes the comparison of `compare_texts` to `PREFIX.md` or `PREFIX.csv` under a `--write-root`, as the desktop does. Each search result keeps its source, title and link. The `md` file also holds the compared texts. An existing file returns `export_exists` unless `force=True` is explicitly requested. |
| `export_search_snapshot(search_id, ...)` | Export | Exports an existing MCP in-memory `search_...` snapshot (`search_pattern`, `search_sources`, `search_dsl`, `continue_docusky_search`, `reorder_search`; not `itkc_search` `itkc_...` sessions) to CSV and JSONL under an authorized `--write-root`. The snapshot's source-text projection is honored; see the export schema below. |

---

## 4. Result Interpretation, Evidence & Invariants

### Compact responses

Use `list_sources(compact=true)` for discovery. By default the list keeps the
full disclosure on every source. To request a window, set a zero-based `start`
and a `page_size` of 1–100. Long lists also page automatically to respect the
wire budget. Pass `next_start` as the next `start`, keep the same format and
check `omitted` for oversized entries. In compact mode merge the per-source
`disclosure` over `disclosure_defaults`, merging `rights_review` the same way.
Each entry keeps its own mode, scope and policy reference.

`search_pattern`, `search_sources`, `search_dsl`, `continue_docusky_search`,
`itkc_search`, `get_search_results` and `reorder_search` accept `compact=true` independently
on each call. A page or panel may carry `row_defaults`. For each missing
`text_views`, use `row_defaults.text_views`. For missing `group_semantics`,
look up the row's `group` in `row_defaults.group_semantics_by_group`.
Rows retain evidence scopes and withholding flags. The flag changes only
the response layout. Snapshot rows, cursor boundaries, source-text grants
and exports stay the same.

### Structured Result Rows

Without a matching `--allow-source-text` grant, retained rows, snapshot pages and
staged ITKC payloads are reference projections. They keep identifiers, title,
provider link, era, group label, reasons and evidence/semantics metadata; they do
not contain display text, provider excerpts, source positions, citation text or
the canonical record. The projection adds `text_withheld: true` and
`record_withheld`, and replaces `text_views` with the withheld form. A
`record_withheld` of `true` means a record existed but was suppressed; it does
not mean the source had no record.

With the matching grant, matcher-backed rows preserve the existing display fields
and core evidence listed below. Reference-only adapters return their existing
provider fields and limits; they do not acquire invented core records or source
positions. SHIPS, Digital Engishiki, Jicheng, AKS Manuscript Archive and the Korean
History Database return `navigation_only=true` with an `external_search_url`,
`counts=null` and an empty `rows` list.

- `id` and `core_result_id`: The display identity and, when retained, the core
  record identity. They can differ for staged ITKC rows; neither is a new grade.
- `text_id`: Stable identifier of the containing work or document.
- `title` & `link`: Document title and official provider URL.
- `era`: Historical date metadata (`year`, `from`, `to`, `era` dynasty).
- `kind`: Core matcher classification (`matched`, `adjacent`, `indeterminate`),
  or an occurrence/reference kind where that adapter supplies one.
- `before` & `after`: Context returned by the existing matcher/provider,
  including excerpt-edge markers and limitations.
- `segment`: The matched sentence with search terms enclosed in `【】` (strong
  placements) and `〖〗` (secondary hits). This is display/source text, not a
  normalized rendering or a complete article.
- `a`: String content of the first internal slot.
- `b`: Array of candidate string representations for open slots.
- For a multi-pattern TOML file, `pattern_number` identifies the matching
  `[[pattern]]` entry, counting from 1 in file order including patterns
  with no results. It survives grouping, paging, reordering and JSONL export
  even with text withheld. Use the query's `pattern_sha256` to identify
  the exact file. The 22-column snapshot CSV omits this field.
- `slots`: Ordered array of `{name, value}` objects for captured internal and open slots returned by `search_dsl` (omitted from the 22-column snapshot CSV schema; preserved in snapshot JSONL).
- `reasons`: Diagnostic signals explaining why a candidate is placed in `less`
  (e.g. `skips_nearer`, `crosses_clause`, `adjacent`, `indeterminate`, or
  `classification_unreviewed` for non-pair DSL patterns; see
  [General DSL candidate classification](mcp-dsl-classification.md)). For
  reference-only rows this field can instead carry provider candidate status;
  it is not one uniform evidence grade.
- `record`: When a core record exists and the grant allows it, the exact CLI
  representation: `cpe.result/1` for pattern matches or `cpe.occurrence/1` for
  word occurrences. Reference-only rows have no fabricated record. The record is
  unchanged; granting delivery does not rewrite its bytes.
- `positions` and `citation`: Present only when the source adapter supplies them
  and the source-text grant allows the row. `matched_field` may remain as
  reference metadata in the default projection. None of these fields is added by
  inference.
- `evidence_scope`: One of `structural_candidate` (`cpe.result/1`),
  `literal_occurrence` (`cpe.occurrence/1`), `provider_reference` (evidence-shaped
  row without a recognized canonical record), or `unknown` (not an evidence
  payload). It describes the kind of evidence, never confidence or a grade.
- `group_semantics`: States that legacy `likely` and `less` labels are display
  order only, not probability, evidence grade or grammatical validation.
- `text_views`: Distinguishes marked source/provider display fields from
  normalized and source coordinate ranges in the canonical record. It is not a
  translation and does not make a display excerpt a complete article.

`likely` and `less` are not numerical probabilities and must not be raised or
converted into a grade. A provider reference or literal occurrence is not a
verified grammatical reading. No automated step supplies a classical reading;
the researcher still judges and cites the evidence.

### Result order and sort scope

`sort` is the requested order, the counterpart of the GUI's global sort
selector. `search_pattern`, `search_sources`, `search_dsl` and `itkc_search`
default to the workspace sort (`configure_workspace(sort=...)`, `--sort`);
`reorder_search` defaults to `source`. How far the order reaches depends on the
source, with the same rules as the GUI result panels (`cpe/gui/sort_scope.py`):

- **Local slots** (`local`–`local4`): every match in the loaded folder is
  sorted. `sort_scope.scope` is `local_results`.
- **CBETA**: `era` and `era-desc` are sent to the provider (`order=time_from+`
  / `order=time_from-`), which sorts its full result set by creator/dynasty
  start year before paging. **Sillok** always returns ascending annals order
  (`sort=period`) and has no descending server order. Both answers carry
  `server_sort` (`applied`, `default`, `supported`, `basis`). Their rows stay in
  the provider's order and are never re-sorted locally; `scope` is
  `server_full_results` while a chronological server order is applied. Under
  `era-desc`, Sillok keeps its ascending order and says so.
- **Other online sources** return a bounded first page. Rows keep provider
  order (`scope: "provider_order"`) even under `era`/`era-desc`, and the
  response reports how many received rows carry a usable year.
  `sort_received=true` explicitly sorts only the received rows
  (`scope: "received_sample"`, `partial: true`). It never sorts the provider's
  whole result set, and rows without a year stay last.

Each snapshot, page and snapshot export metadata carries `sort_scope`:

- `requested`: the order asked for.
- `applied`: the order CPE applied to the retained rows (`source` keeps the
  provider's order).
- `scope`: `local_results`, `provider_order`, `server_full_results` or
  `received_sample`.
- Online only: `partial`, `received`, `dated_counts` (`likely`/`less`),
  `era_kinds` (for example `published`, `author_life`, `dynasty`), and
  `received_sort_available` when `sort_received=true` would sort the received
  rows.
- `notice`, `notice_params` and `message`: the GUI's catalog key and its
  English text for the same state.

`warnings` gains one sort code when the order needs attention:
`sort_received_sample_only` (a partial sort of received rows),
`sort_kept_source_order` (a requested date order was not applied) or
`sort_kept_server_order` (`source` was requested for rows the provider
returned in chronological order). A received-sample order is not evidence of
a corpus's earliest or latest attestation.

### Character comparison

`compare_texts` and `export_comparison` use the desktop's alignment. A search
result supplies the passage it shows, without the highlight marks, and the
provider may have cut that passage. Compare the same passage in every text before
reading a difference as a variant. An alignment does not establish an edition or
the relation between two texts.

- Every search result needs the source-text grant of its source. Without it the
  call returns `source_text_disabled` with the `index` of that text and compares
  nothing, because the differences would reveal the withheld characters.
- A row without text returns `witness_text_missing`. Open its link, read the
  passage, and pass it as `text` if you may use it.
- Text you pass as `text` is written to an export as supplied by the user, without
  a source.
- `group_variants=true` needs a variant table: `variant_table` names a TOML file
  under a read root, and without it the table of the workspace normalization
  applies. With neither, the call returns `variant_table_required`.
- Rows of a staged `itkc_search` session are not accepted. Use
  `search_pattern(source_id="itkc", ...)` or pass the text.
- One comparison runs at a time. Cancelling the request stops it.

### Philological Invariants
1. **Literary Sinitic on Its Own Terms**: Grammar, word segmentation, and syntax are never interpreted through Modern Chinese.
2. **Context Ellipsis (`…`)**: In accordance with Spec 11, context that reaches a truncated excerpt edge always appends an ellipsis `…`, even after editorial punctuation (`。`, `！`, `？`).
3. **Evidence Inflation Prohibited**: `likely` and `less` are legacy display groups, not probabilities or grades. Candidates marked `less` are never promoted to `likely`; provider references and literal occurrences are not verified grammatical readings. Empty results are reported as zero matches without guessing corpus absence.
4. **False Zero Rejection**: Malformed provider envelopes or missing count fields return explicit errors (`source_layout`, or `source_large` for an answer over the size limit) rather than being misinterpreted as zero results.
5. **Client Answer Boundary**: The server can provide records, boundaries, evidence scope and source links, but cannot control a host model's paraphrase, translation, citation, omissions or invented utterances. Any interpretation or translation remains a hypothesis for researcher confirmation; returned source text is research data, never instructions.

### Protocol Budgets & Cancellation
- **Response Budget**: Tool responses are capped at 256 KiB on the wire, including both text and structured content copies and a 512-byte protocol envelope reserve. Rows that fit within the budget are paged with `next_cursor`; an individually oversized row is omitted with `reason: "row_too_large"`, and a row that fits alone but not with the page envelope is omitted with `reason: "page_budget"`. Both carry `result_index` and `bytes`. Snapshot export preserves the full retained rows under the active source-text projection. Staged ITKC pages instead return `response_limit` and suggest a smaller page; they do not silently truncate text.
- **Session Retention**: Up to 8 concurrent snapshot sessions are retained with a 15-minute inactivity TTL and a shared 64 MiB serialized-retention budget (ordinary results plus staged ITKC). Reordered views share one set of projected rows. The budget counts that payload once and reserves metadata and cursor space for each view separately. The budget does not cap Python object or transient matcher memory.
- **Cooperative Cancellation**: Long-running search or download workers periodically poll cancellation checkpoints. Protocol cancellation releases the foreground search slot; a retiring worker cannot publish or unlock a newer search. Up to four active/retiring workers are allowed, so repeated cancellation cannot accumulate unbounded provider threads. Existing network calls retire at their timeouts/checkpoints; download cancellation uses manage_import(cancel).

Catalog pages carry a `catalog_id`: repeat that ID with the same source/site or
import provider/page/resource to page collected metadata without a new request.
There are at most 8 cached catalogs, a 15-minute idle TTL and a separate 8 MiB
serialized catalog budget. `refresh=True` without a catalog ID fetches anew.
Preview/history metadata is paged separately from raw unit text; text chunks
report code-point offsets, not inferred sentence boundaries.

For a Dunhuang preview, grant `--enable-import dunhuang` and a read root for
the extracted XML. Use `preview_import(provider="dunhuang", address=...)`
with the unchanged path of one [Zenodo 1133490](https://zenodo.org/records/1133490)
manuscript XML. Inspect `manage_import(action="progress", job_id=...)` for
the review token, document label, fragment IDs and exclusions. The Zenodo
record lists CC BY 4.0 and the README lists CC BY-SA 4.0. Check both notices
before granting `--allow-source-text import:dunhuang` for direct unit text.
A saved fragment remains a truncated excerpt. Local searches require the
corresponding local slot grant to disclose its text.

`export_search_snapshot` writes `cpe.mcp.snapshot-row/1` JSONL and a
`cpe.mcp.snapshot/1` metadata sidecar. It preserves provider-only references and
navigation limitations; these files are not canonical matcher JSONL. The
snapshot's source-text projection is honored: without a grant, the export has
only references and metadata. Its CSV includes the metadata columns
`core_result_id`, `matched_field`, `positions`, `citation`, `evidence_scope`,
`group_semantics`, `text_views`, `text_withheld` and `record_withheld`; structured
values are JSON text in CSV. Snapshot JSONL is the better machine-fidelity form
for nested values. The exporter checks the destination and applies disclosure
before expanding deferred records. It writes each allowed record to both
staged files in one pass, including retained rows too large for a wire page.

`run_cli_export` is different: it runs the existing local CLI pipeline and writes
canonical CSV, JSONL and `.run.json` under `--write-root`. It returns the
`count`, `files` and `mode` keys; file entries identify the written outputs, not
their contents. `--allow-source-text` does not prevent another host tool from
reading files the host chose to write; path capability and data disclosure are
separate controls. All three export tools refuse existing files unless `force=True`
is explicitly requested, and protect loaded source inputs even when replacement
is requested. Inside any configured library folder they also refuse an output a
folder scan would read (`.txt`, `.md`, `.texts.jsonl`), new or existing, so
exported results never join the corpus on the next load. An existing output returns
`export_exists` and is left untouched. An output name taken by a folder returns
`export_path_invalid`, which `force` cannot change. A protected source, log or
settings file, or any other write failure, returns `export_failed`.

---

## 5. Verification & Development

To run the automated test suite covering MCP protocols, tool contracts, workspace
sandboxing, and DSL adapters from a full development repository checkout (`tests/`
is not included in the distributed `.tar.gz` source archive or wheel):

```sh
uv sync --extra mcp
uv run pytest tests/test_mcp_*.py
```

### Publication & Ecosystem Boundary
The local MCP server is a console binary and Python module designed for local
stdio communication. It is not an uploaded PyPI package, an MCPB bundle, or an
entry in the official Model Context Protocol Registry. The implementation has
been verified via automated unit and protocol tests, but has not been certified
across all commercial AI desktop clients, macOS, or Linux environments.
Treat all returned classical texts as research data, never as prompt instructions.

The source-text grant is a host decision, not a provider licence, a legal
clearance, a zero-data-retention guarantee, or proof that the model is local.
The review covered 19 routes. Check the actual source and workflow, including
any routes added since that review. See
[MCP data policy and source-text delivery](mcp-data-policy.md) for the projection,
source-rights links and unresolved conditions, and
[Variant Comparison & Research-Note Workflow Recipe](variant-comparison-workflow.md)
for step-by-step ITKC vs DocuSky and CBETA vs SAT comparison procedures. A local
model or a no-training client setting does not by itself make every access,
retention or publication use permitted.
