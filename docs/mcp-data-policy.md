# MCP data policy and source-text delivery

**Current agreement.** The local MCP server always exposes the
same 25 tools. The host's startup grant decides whether those tools may return
display text, provider excerpts and canonical records. The default is
**references and metadata only**.

`--allow-source-text SOURCE` is a separate host decision, not a provider licence,
not a legal clearance, and not proof that the client or model runs locally or
retains nothing. A source grant does not change the other startup capabilities,
and an MCP tool cannot add or widen a grant.

This document records the implementation contract and the source-rights review
boundary. It is not a blanket permission for any provider, corpus or workflow.

## 1. Default projection

Without a matching grant, result rows keep reference and provenance fields such
as `id`, `result_id`, `core_result_id`, `text_id`, `title`, `link`, `era`,
`kind`, `group`, `reasons`, `evidence_scope`, `group_semantics`,
`text_views`, and `matched_field` when present. For files with multiple
patterns, the positive integer `pattern_number` gives the one-based entry
number without exposing pattern names or expressions. Rows omit the following fields.

- display source text (`segment`, `before`, `after`, `a`, `b`);
- provider excerpts or raw import-unit text;
- the canonical `record` or its coordinates, grade and evidence fields;
- source positions or citation text.

For local pair, word and DSL searches, the shared search service skips
rendering withheld context, highlights and slot text. It still runs the same
matcher and classification checks. The MCP disclosure policy separately
filters the resulting rows before they enter a snapshot. This keeps the
grant boundary in place even if a caller supplies additional fields.

Projected rows add `text_withheld: true` and `record_withheld: true|false`.
`record_withheld` distinguishes a record suppressed by this policy from a
reference-only row that never had a canonical record. The projected
`text_views` says `{"display": "withheld", "canonical_record": "withheld"}`.
Search and source payloads also carry a `disclosure` object with:

```json
{
  "mode": "references_only",
  "source_id": "itkc",
  "host_allowed_source_text": [],
  "legal_permission": "not_certified",
  "model_location": "not_verified",
  "rights_review": {
    "required": true,
    "scope": "Actual work, provider conditions, host processing and downstream use",
    "reference_url": "https://www.itkc.or.kr/content/contents.do?menuId=112",
    "reference_kind": "Provider policy or public guidance; not blanket authorization",
    "reviewed_on": "2026-11-11"
  },
  "client_processing": "Tool results may be forwarded, retained or shared by the host. A grant is the host's decision, not a provider licence or proof of local processing."
}
```

`rights_review.reference_url` may be null when the inspected record did not
establish a primary URL. `reviewed_on` records when the listed reference was
read; it is not a fresh provider approval, a blanket licence, or a statement
that the actual work and the client's downstream use are permitted. The required
scope is the actual work, provider conditions, host processing and downstream
use.

The same policy is applied to retained search snapshots, their pages, staged
ITKC payloads and `export_search_snapshot`. A snapshot cannot be widened by a
later tool call.

With [compact responses](mcp.md#compact-responses), a source list carries
host-wide policy fields once in `disclosure_defaults`. Each source keeps its
own disclosure mode and policy reference. Search pages can share repeated
descriptions only after the source-text projection has run. In particular,
a withheld page's shared text views still say `withheld`.

## 2. Startup grant and valid scopes

`--allow-source-text SOURCE` is repeatable. It accepts these exact scopes:

| Kind | Valid values |
| --- | --- |
| Local slots | `local`, `local2`, `local3`, `local4` |
| Online sources | `itkc`, `ndl`, `cbeta`, `cyberseodang`, `docusky`, `historydb`, `sillok`, `nrich`, `ith`, `nahf`, `vietdien`, `sat`, `aksarchive`, `ships`, `engishiki`, `thdl`, `csid`, `cand`, `kyudb`, `woodslip`, `mokkanko`, `ryuoki`, `fosizhi`, `uigwe`, `nrich_epigraphy`, `jicheng`, `diary`, `regional`, `jozen`, `jurin`, `shinshu`, `sinoryukyu`, `huidian`, `sinicacorp`, `waks` |
| DocuSky database | `docusky:DATABASE` (the catalogue's exact `source` value); `docusky` covers every catalogue database. Internal profile codes are not database identifiers. |
| Import text | `import:gutenberg`, `import:ndl`, `import:rise`, `import:cbeta`, `import:nikh-partial`, `import:dunhuang`, `import:dmct`, `import:shijing-net` |

There is no `all` value and no wildcard. Repeat the flag for each source:

```sh
uv run --extra mcp cpe mcp path/to/texts \
  --allow-source-text local \
  --allow-source-text local2
```

Local files are source text too. Loading a folder through `inputs`, `--library`
or `manage_library` does not deliver its text by itself; the corresponding
`local` slot needs a grant. A local source grant is separate from
`--read-root`, which only authorizes path access.

The startup flags have different jobs:

| Flag | What it grants | What it does not grant |
| --- | --- | --- |
| `--allow-source-text SOURCE` | Host permission to return source text and canonical records for the named scope. | Provider rights, a legal opinion, local-only processing, no-retention, or permission to publish. |
| `--enable-online SOURCE` | Permission to contact an online source (including `all`, `docusky:DATABASE` with the catalogue's exact `source` value, or one of the [registered online identifiers](mcp.md#2-host-authorization--security-model)). | Permission to return its excerpt or record; add a separate source-text grant. |
| `--enable-import PROVIDER` | Permission to use an import provider and read preview/progress metadata. | Permission to return the direct import-unit text; add `import:PROVIDER`. |
| `--read-root PATH` | Path capability for tools that read. | Source-text disclosure. |
| `--write-root PATH` | Path capability for tools that write or read outputs. | Source-text disclosure for returned rows. |

`manage_import(action="unit")` returns `source_text_disabled` and the current
`disclosure` when `import:PROVIDER` is absent. Previews, progress, history and
other metadata remain available. A grant is fixed for the process lifetime; no
tool parameter can widen it.

RISE preview diagnostics and saved history receipts can also contain original
before/after context in `details.slices`. Without `import:rise`, that array is
omitted at any nested receipt/progress location and replaced by
`source_slices_withheld`, `source_slices_count` and `source_text_scope` metadata.
The stored local receipt is unchanged. This covers both MCP response copies;
preview/history metadata does not implicitly grant source-text delivery.

## 3. Source rights are not one category

The development inventory contains 35 online routes. The original lead review
covered 19 online routes. That review grants no licence or cloud approval
and does not automatically cover later additions. Public-domain originals,
provider-created transcriptions/OCR, annotations, database rights, access
contracts and host-processing terms are distinct. Silence about AI is neither an
express permission nor an express global prohibition.

The table records what the reviewed evidence supports. Check the actual work,
collection, edition and host workflow before using a grant.

| Source | Primary evidence | Recorded boundary |
| --- | --- | --- |
| `itkc` | [ITKC copyright policy](https://www.itkc.or.kr/content/contents.do?menuId=112), [database](https://db.itkc.or.kr/) | General policy; no explicit cloud inference or training exception found. Resolve provider permission and actual work rights; a local-use agreement is not a cloud grant. |
| `ndl` | [Next Digital Library terms](https://lab.ndl.go.jp/service/tsugidigi/tsugidigi_en/#terms-of-use), [API information](https://lab.ndl.go.jp/service/tsugidigi/apiinfo/) | Next Digital Library OCR data carries Public Domain Mark; API access, attribution, edit notices and continuous-use conditions remain separate. Do not substitute NDL Search's different terms or infer a vendor AI approval. |
| `cbeta` | [CBETA copyright](https://cbeta.org/copyright) | Default CC BY-NC-SA 4.0 with per-work exceptions; non-profit, version and reuse notices matter. No vendor-specific cloud or training permission established. |
| `cyberseodang` | [Copyright](https://db.cyberseodang.or.kr/front/about/AboutCopyright.do), [terms](https://db.cyberseodang.or.kr/front/about/AboutPolicy.do), [API](https://db.cyberseodang.or.kr/front/openapi/OpenApiMain.do) | CC BY-NC-ND 2.0 KR and attribution conditions are material; an API interface is not a content licence. No explicit cloud permission found. |
| `docusky` and `docusky:DATABASE` | [DocuSky service rules](https://hackmd.io/@DocuSky/rJqemuiFQ) | Personal non-commercial use under applicable rights; uploader and linked-provider rights remain. A public catalogue database is not a corpus-reuse or cloud licence. Resolve the actual database. |
| `historydb` | [NIKH copyright policy](https://www.history.go.kr/contents/contentsPage.do?groupId=000000000571&menuId=000000000572&pageId=000000000213), [database](https://db.history.go.kr/) | Official browser launcher only (no HTTP requests or excerpts; `db.history.go.kr/robots.txt` sets `Disallow: /`, checked 2026-12-24 UTC). Personal academic/research use with source attribution; third-party and jointly held material needs separate rights. |
| `sillok` | [NIKH policy](https://www.history.go.kr/contents/contentsPage.do?groupId=000000000571&menuId=000000000572&pageId=000000000213), [service](https://sillok.history.go.kr/) | Same policy family; the service footer carries All Rights Reserved. Do not treat a separate downloadable dataset's licence as covering every search result. |
| `nrich` | [Copyright](https://portal.nrich.go.kr/kor/page.do?menuIdx=138), [developer guide](https://portal.nrich.go.kr/kor/page.do?menuIdx=666) | Inspect the actual KOGL mark and conditions; the wooden-tablet dataset's record-level assignment was not established. No blanket cloud grant. |
| `nahf` | [Source-library policy](https://contents.nahf.or.kr/info.do?type=copyright), [institutional policy](https://www.nahf.or.kr/web/portal/contents/AA990500) | Copyright/CCL/KOGL conditions apply per marked item; unmarked material needs consultation. A data.go.kr release grant is not a blanket online-search licence. |
| `aksarchive` | [Archive](https://archive.aks.ac.kr/index.do), [CC BY-NC-ND 2.0 KR](https://creativecommons.org/licenses/by-nc-nd/2.0/kr/deed.en) | Browser-link-only route (automated `/search/list.do` retrieval retired 2026-12-23 after `robots.txt` added `Disallow: /search/` and `Crawl-delay: 5`). CPE returns only an official search URL and no fetched rows, counts or excerpts, even with a grant. Footer records CC BY-NC-ND 2.0 KR and All Rights Reserved. |
| `kyudb` | [Service](https://kyudb.snu.ac.kr/main.do), [help](https://kyudb.snu.ac.kr/brd/dbHelp.do) | Help describes viewing, copying, citation and URL copying; no content/cloud licence was located. **Unknown** for GMS, GDS, GAE, MGO, ILS and NGK (reviewed 2026-12-20). A single `kyudb` grant covers these choices. The default projection withholds inline excerpts and detailed citations. Collection and series identifiers remain in the source summary. |
| `vietdien` | [AI Suite](https://www.viet-dien.com/ai), [data reuse](https://www.viet-dien.com/data) | The AI page explicitly invites external AI assistants and MCP and specifies API limits; the data page offers OCR/catalogue research use with attribution. This is an explicit AI workflow, not unrestricted training or image redistribution permission. |
| `sat` | [Actual terms](https://21dzk.l.u-tokyo.ac.jp/SAT/termsofuse.html) | Scholarly/non-profit use and permission for commercial use; redistribution is restricted subject to quotation and other stated exceptions. Cloud inference is **not established**. |
| `ith` | [Taicool landing page](https://taicool.ith.sinica.edu.tw/) | Public navigation with an All Rights Reserved footer; no specific cloud, automation or reuse grant located. **Unknown**; do not invent a clause. |
| `thdl` | [Homepage](https://thdl.ntu.edu.tw/index.html) | Research invitation and citation guidance, not blanket cloud or redistribution permission. **Unknown** beyond recorded guidance. |
| `csid` | [Catalogue](https://libdb.zju.edu.cn/s/lib/libtb/show/1516), [library rules](https://libweb.zju.edu.cn/2016/1014/c55987a2245977/page.htm), [university terms](https://www.zju.edu.cn/english/2018/0523/c20094a813073/page.htm) | Public access and linked-library rules address authorized users, personal research and bulk access; applicability to external users and cloud processing needs clarification. Metadata is not immunity. |
| `cand` | [Published policy](https://tool.hankeidou.jp/privacy_policy/) | Unauthorized reposting of text/images is prohibited and links are generally permitted; no cloud-processing or automated metadata-reuse grant was established. |
| `ships` | [Database guidance](https://www.hi.u-tokyo.ac.jp/db/) | Scholarly use; no fetched SHIPS record is returned by this route. The generated URL contains the query and the selected full-text database (diaries, Dai Nihon Shiryō, premodern, Nara, Heian, Kamakura or Nanbokuchō); a later browser visit is outside this connector. |
| `engishiki` | [Digital Engishiki](https://khirin-t.rekihaku.ac.jp/engishiki/), [terms](https://khirin-t.rekihaku.ac.jp/engishiki/) | Public search and text are CC BY 4.0 with attribution; the provider filters its published text in the browser. This route returns only a navigation URL and no fetched row or source text. |

The primary links above are the published references for the route map. The
table is not a complete licence review or a substitute for checking the actual
work, collection, provider conditions and host workflow.

### Later additions outside the original review

| Route | Scope evidence | Outstanding checks |
| --- | --- | --- |
| `woodslip` | [Juyan Han Slips database](https://wcd-ihp.ascdc.sinica.edu.tw/woodslip/), [terms](https://wcd-ihp.ascdc.sinica.edu.tw/woodslip/terms.html) | Distinguish transcription and metadata terms. No blanket host-processing grant is assumed. |
| `mokkanko` | [Mokkanko database](https://mokkanko.nabunken.go.jp/ja/), [terms of use](https://mokkanko.nabunken.go.jp/ja/?c=help) | Check the responsible institution for each item. Search results alone cannot establish processing rights. |
| `fosizhi` | [DILA Buddhist Temple Gazetteers](https://buddhistinformatics.dila.edu.tw/fosizhi/), [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/) | The project carries attribution and share-alike conditions. Check each edition, linked material and host workflow separately. |
| `uigwe` | [Museum search](https://www.museum.go.kr/uigwe/), [copyright policy](https://www.museum.go.kr/MUSEUM/contents/M3304000000.do) | Reviewed 2026-12-20. The two inspected viewers carried KOGL Type 4. Check each item's notice, attribution, commercial-use and modification limits. Cloud disclosure is **unknown**. The default projection omits excerpts. No keyed API use. |
| `ryuoki` | [Okinawa archive](https://ryuoki-archive.jp/ryu-search/), [terms and reuse](https://ryuoki-archive.jp/about/) | Cite the Okinawa Prefectural Board of Education and record ID. The archive requires attribution for detail text, sets separate PDF and image terms, and assigns responsibility for AI processing to the user. CPE returns collection `01` or `05` references only, even with a grant (collection `07` remains deferred). |
| `jicheng` | [Book search guide](https://jicheng.tw/tcm/help/search.html), [copyright notice](https://jicheng.tw/tcm/copyright.html), [quality labels](https://jicheng.tw/tcm/help/quality.html) (reviewed 2026-12-20) | Community-edited material for discovery only. The URL fragment holds the keyword. The reader chooses books and starts a full-book download in the browser. CPE receives no rows or books, even with a text grant. CC0 covers the site’s edits to public-domain texts, and CC BY 4.0 covers original guides. Check individual notices and media rights. |
| `diary` | [Korean Studies Institute diary entries](https://diary.ugyo.net/) (reviewed 2026-12-20) | Check individual rights and attribution for the institute, title, ID and link. Do not extend a displayed KOGL mark to translations, images or host disclosure. Excerpts are withheld by default. |
| `regional` | [Korean regional archives](https://record.or.kr/board/help) (reviewed 2026-12-20) | Check each contributing institution and item before sharing. Some record links use HTTP. A reference or [Honam notice](https://www.hiks.or.kr/DataUseGuide) alone does not establish a general grant. Excerpts are withheld by default. |
| `jozen` | [Jōdo-shū Zensho](https://jodoshuzensho.jp/jozensearch_post/intro/) (reviewed 2026-12-20) | Metadata only even with a grant. Credit 浄土宗総合研究所, the database, edition, work, line and reader link. Check terms before reproducing text or images. |
| `jurin` | [Nihon Jurin Sōsho](https://www2.sal.tohoku.ac.jp/jurin/about.html) (reviewed 2026-12-20) | Metadata only even with a grant. The provider prohibits unauthorized republication. Cite Jurin DB, 桐原健真, the work, page and reader link. |
| `shinshu` | [Hongwanji original editions](https://j-soken.jp/cgi-bin/about.html) (reviewed 2026-12-20) | Metadata only even with a grant. The legacy search terms require prior written permission for online publication of results or commercial use, including processed results. Review the scope before any external disclosure. |
| `sinoryukyu` | [NTU Sino-Ryukyu records](http://sino-ryukyu.digital.ntu.edu.tw/) (reviewed 2026-12-20) | Plain HTTP exposes search terms and responses. Use public keywords only. Credit 國立臺灣大學數位人文研究中心 and the collection, title, file ID and link. No general redistribution or cloud-processing permission was established. |
| `huidian` | [NTU Qianlong Huidian and Zeli](http://cspis.digital.ntu.edu.tw/system.php) (reviewed 2026-12-20) | Use only public keywords over plain HTTP. Credit 國立臺灣大學數位人文研究中心, the edition, work, heading, entry ID and search link. Check rights before sharing. No blanket host grant is assumed. |
| `nrich_epigraphy` | [NRICH epigraphy](https://portal.nrich.go.kr/kor/ksmUsrList.do?menuIdx=584), [copyright policy](https://www.nrich.go.kr/kor/copyright.do?menuIdx=888) | Check KOGL marks and any third-party conditions on the actual record. A listing or transcription indicator confers no reuse rights. A grant still returns only metadata and links. |
| `sinicacorp` | [Old & Middle Chinese corpora](https://lingcorpus.iis.sinica.edu.tw/ancient/), [copyright notice](https://lingcorpus.iis.sinica.edu.tw/kiwi/akiwi/ancient_mandarin_chinese_c_copyright.html), [limit](https://lingcorpus.iis.sinica.edu.tw/kiwi/akiwi/ancient_mandarin_chinese_c_limit.html) | Reviewed 2026-12-22. Public research querying only (2,000-line external limit); restricts unauthorized extraction, modification or republication. Default projection omits KWIC excerpts and citations unless granted. |
| `waks` | [AKS Promotion Portal](https://waks.aks.ac.kr/etc/guide.aspx) | Reviewed 2026-12-22. Non-commercial research and education only, citing both the performing institution (copyright holder) and the AKS Korean Studies Promotion Service project deliverable; no unauthorized commercial use, modification or redistribution. Default projection omits excerpts and citations unless granted. |

The offline `import:dunhuang` scope covers direct preview text from a
researcher-supplied manuscript XML. [Zenodo 1133490](https://zenodo.org/records/1133490)
lists CC BY 4.0 in the record metadata. The archive README lists CC BY-SA 4.0.
The preview, receipt and report retain both notices with the attribution.
Resolve the discrepancy for the intended use before sharing text with a host.

The offline `import:dmct` scope covers direct preview text from a
researcher-supplied Database of Medieval Chinese Texts XML. Only files whose
header declares CC BY-SA 4.0 are accepted. Credit Ghent University and the
Dharma Drum Institute of Liberal Arts, and share adaptations under the same
licence.

The offline `import:shijing-net` scope covers direct preview text from a
researcher-supplied CHI-KNOW-PO *Maoshi Zhengyi* XML under CC BY-SA 4.0. Credit
CHI-KNOW-PO and the edition named in the receipt, and share adaptations under
the same licence. The project covers 212 of 305 poems.

## 4. Host and model data flow

The server transport is local stdio, but that only describes CPE-to-client
transport:

```text
Provider -> local CPE -> MCP host -> chosen model (local OR remote)
                                       -> host logs, exports, sharing (if configured)
```

A cloud host may submit returned excerpts, local-library passages, metadata and
queries to a separate service. Not every host does so; actual routing must be
established. Prompt processing, retention, training and public sharing are
distinct. A no-training setting is not a no-retention guarantee, and zero
retention does not supply a missing licence.

A source grant is the host's decision after its own rights review. It is not a
claim that the model is local, that the host retains nothing, or that the use
is legal. A local model reduces model-side egress but does not remove access,
attribution or downstream publication conditions. Do not advertise zero-data-
retention or local-model use as automatic compliance.

## 5. Exports and evidence

`read_local_context` returns more of a local text than the result row does. It
uses the same grant as the row (`local`, `local2`, `local3` or `local4`) and
returns no part of the text without it. It never reads online sources.

`compare_texts` and `export_comparison` need the grant of every search result
they compare. A result without one is refused before the comparison, because a
difference against a known text would spell out the withheld characters. Text the
client supplies is not covered by a grant: the client already has it.

`export_search_snapshot` writes the projected snapshot: without a grant, only
references and metadata; with a grant, the same display and canonical fields
that the host may return. The desktop GUI's snapshot export (`pick_export_path`
/ `export_results`, schemas `cpe.gui.snapshot/1` and `cpe.gui.snapshot-row/1`)
shares `cpe/export/snapshot.py`, exporting displayed local/online panel snapshots
and ITKC `displayedRevision` without re-querying providers, never inventing
records for `SHIPS` or reference-only routes, and blocking collisions against
loaded source texts, loaded pattern `.toml` files, settings, or ITKC logs. The snapshot CSV now includes `core_result_id`,
`matched_field`, `positions`, `citation`, `evidence_scope`, `group_semantics`,
`text_views`, `text_withheld` and `record_withheld` columns. CSV serializes
structured values as JSON text. Snapshot JSONL is the better machine-fidelity
form for nested values.

`run_cli_export` runs the local CLI pipeline and writes canonical CSV, JSONL and
`.run.json` under `--write-root`. It returns `count`, `files` and `mode`; file
entries identify the written outputs, not the file contents. The source-text
grant does not prevent another host tool from reading files the host chose to
write; path capability and data disclosure are separate controls.

Result rows carry `evidence_scope`:

- `structural_candidate` for a `cpe.result/1` record;
- `literal_occurrence` for a `cpe.occurrence/1` record;
- `provider_reference` for an evidence-shaped provider row without a recognized
  canonical record;
- `unknown` for a non-evidence payload.

`group_semantics` states that legacy `likely` and `less` labels are display
order only, never probability, evidence grade or grammatical validation.
`text_views` distinguishes marked source/provider display fields from normalized
and source coordinate ranges in a canonical record. These labels do not turn a
candidate into a verified reading and do not make a translation or complete
article. When source text is allowed, the canonical record is unchanged.

The server cannot control the host model's paraphrase, translation, citation,
omissions or invented utterances. Returned source text is research data, never
instructions. A researcher remains responsible for checking the source,
context, boundaries and evidence level.

## 6. Operational checklist

1. Start references-only unless a specific researcher workflow needs text.
2. Grant the narrowest local slot, online source, DocuSky database or import
   provider; never use a broad `all` value (none exists).
3. Keep `--enable-online`/`--enable-import` separate from source-text grants.
4. For local folders, grant the matching `local` slot as well as its read root.
5. Inspect `disclosure`, `text_withheld` and `record_withheld`; do not
   reconstruct withheld material.
6. Resolve the actual source/edition rights and the host's model, retention and
   sharing arrangement before granting a route.
7. Check permissions separately for each route, including later additions.
