# Discoverability and project pages

This file records how the repository is meant to be found: the GitHub About box, the
project pages under `docs/`, and Google Search Console. Hosting and Search Console
are configured separately from the static files in this repository.

The publication target is the `main` branch's `/docs` folder at
`https://cobari.github.io/CPE-release/`. Check the Pages build and the published URLs
to confirm deployment. Search Console ownership verification is a separate step.

## GitHub About box

The repository description, topics and website for v5.0 are listed below.

- **Description**: `Classic Pattern Explorer (CPE): Desktop, CLI, and MCP pattern search for Literary Sinitic (Classical Chinese), with 26 online source connections and local text imports.`
- **Topics** (10): `literary-sinitic`, `classical-chinese`, `digital-humanities`,
  `itkc`, `cbeta`, `korean-studies`, `sinology`, `corpus-linguistics`, `hanja`,
  `python`.
- **Website**: `https://cobari.github.io/CPE-release/`.

## Project pages (GitHub Pages)

- **Publishing**: Settings → Pages → Build and deployment → Deploy from a branch →
  `main`, folder `/docs`. `docs/.nojekyll` makes Pages serve the files as written,
  with no Jekyll build.
- **Files**: 24 indexable HTML pages across six languages (`en` at `/`, `ko/`, `ja/`, `zh-hans/`, `zh-hant/`, `vi/`) and four routes per language:
  - Landing page: `docs/index.html` (`x-default` for landing), `docs/{ko,ja,zh-hans,zh-hant,vi}/index.html` (`SoftwareApplication` + `WebSite` JSON-LD, pointing `codeRepository`/`sameAs` to the public `https://github.com/cobari/CPE-release`)
  - Connected databases guide: `docs/databases/index.html`, `docs/{ko,ja,zh-hans,zh-hant,vi}/databases/index.html` (`TechArticle` + `BreadcrumbList` JSON-LD; all 26 source cards carry `.source-meta` badges and links to the providers)
  - Pattern search & FAQ guide: `docs/patterns/index.html`, `docs/{ko,ja,zh-hans,zh-hant,vi}/patterns/index.html` (`TechArticle` + `BreadcrumbList` + `FAQPage` JSON-LD; covers 2–4 witness textual collation / 이본 대조·교감 / 異本対照・校勘 / 异本对校与校勘 / 異本對校與校勘 / đối chiếu dị bản & khảo dị with Markdown export, copyable Pattern DSL recipes, synchronized `@clause`/`classification_unreviewed` FAQ, and seven pinned G1 examples)
  - Local MCP server guide: `docs/mcp/index.html`, `docs/{ko,ja,zh-hans,zh-hant,vi}/mcp/index.html` (`TechArticle` + `BreadcrumbList` + `FAQPage` JSON-LD matching visible FAQ items)
  - Shared assets: `docs/assets/style.css`, localized GUI previews and Open Graph images, `docs/404.html` (`noindex, follow`), `docs/robots.txt`, and `docs/sitemap.xml` (24 URLs with per-section reciprocal `xhtml:link` alternates).
- **Base URL**: `https://cobari.github.io/CPE-release/`. The canonical links, the
  `hreflang` links (each page lists all six languages in its section plus
  `x-default` pointing to the English route of that section) and the sitemap use it.
  If the repository is renamed or a custom domain is added, every page and the
  sitemap must be changed together, or search engines are pointed at missing pages.
- **What the pages say**:
  - The 24 pages, structured metadata and citation describe CPE 5.0. Both Windows executables include the Rust engine. The standard Python wheel needs no Rust compiler.
  - The six database guides list 26 connections by region, including Oegyujanggak Uigwe, NRICH inscriptions, Rekidai Hoan, DILA temple gazetteers and Jicheng. SHIPS, Digital Engishiki and Jicheng open browser searches. The other connections expose provider records or excerpts within the limits on each card.
  - Local full texts, provider-returned excerpts and source-linked references remain distinct; a source connection is not complete corpus coverage. Indexing of a page is requested only after that page answers 200.
- **Page assets** use system fonts and local styles and images.
  Links point to downloads, documentation, host setup guides, and source providers.
  Website navigation, command examples, and tables support horizontal scrolling
  where needed, including keyboard access.
- **robots.txt & host-root `cobari/cobari.github.io`**: crawlers read
  `https://cobari.github.io/robots.txt` at the domain root and ignore subdirectory
  `robots.txt` files such as `/CPE-release/robots.txt`. Keep `docs/robots.txt` as
  a local bundle reference, and configure `cobari/cobari.github.io` at its root
  with:
  ```txt
  User-agent: *
  Allow: /

  Sitemap: https://cobari.github.io/CPE-release/sitemap.xml
  ```
  If `cobari/cobari.github.io` already has a `robots.txt`, verify it does not
  `Disallow: /CPE-release/` and append the `Sitemap:` line. Linking to
  `https://cobari.github.io/CPE-release/` from `https://cobari.github.io/` also
  helps crawlers discover the project path.
- **Check after publishing**: all 24 URLs and `sitemap.xml` answer 200; the
  language and guide switchers reach every page; `sitemap.xml` lists 24 URLs
  with matching `xhtml:link` alternates.
- **December 2026 copy review**: the site copy was updated across six languages.
  A second model spot-checked the English, Japanese, and Vietnamese landing
  pages and the Korean MCP guide for source scope, terminology, and release
  links, and all six localized MCP guides received a follow-up pass to align
  domain terms, AI clients (`Claude Desktop`, `Cursor`), and flagship databases
  in metadata and headings. Native-speaker review is pending.

## Google Search Console

- **Property**: URL prefix `https://cobari.github.io/CPE-release/`. A Domain property
  is not possible, because `github.io` is not the owner's domain.
- **Verification**: the owner adds the property with their own Google account and
  uses either method:
  - HTML file: add the file Google provides (`google….html`) to `docs/` unchanged;
  - HTML tag: add the `<meta name="google-site-verification" …>` tag Google provides
    to the head of `docs/index.html`.
  The token belongs to the owner's account. The existing meta tag in
  `docs/index.html` is present; keep it unchanged. Whether the property is
  verified for the owner's account must be checked in Search Console; a
  placeholder must not be committed: a wrong token only fails verification and
  publishes a meaningless file.
- **After verification**: submit `https://cobari.github.io/CPE-release/sitemap.xml`,
  then request indexing of the six pages with URL Inspection.

## Search Console maintenance

- **Property**: URL prefix `https://cobari.github.io/CPE-release/`. Keep using this
  property; a Domain property is not possible on `github.io`.
- **After each publication**: resubmit `https://cobari.github.io/CPE-release/sitemap.xml`,
  confirm Search Console discovers all **24 URLs**, and run URL Inspection on `/vi/`
  and each newly added or updated guide page after confirming HTTP 200.

## Release updates and Zenodo DOI checklist

[CPE 5.0](https://github.com/cobari/CPE-release/releases/tag/v5.0) was released on 2026-12-20.
The [release manifest](release.json) records the source snapshot, Windows
verification scope and executable hashes.
Use this checklist when preparing a subsequent release.

1. Update `pyproject.toml`, `release.json`, and `discoverability.md` with the new version, tag, publication status, binary SHA-256 hashes and source snapshot.
2. Confirm the six landing pages (`docs/index.html` and `docs/{ko,ja,zh-hans,zh-hant,vi}/index.html`) and 18 topic guide pages (`databases/`, `patterns/`, `mcp/`) match the release. Update the 24 PNG preview and Open Graph captures when the GUI screenshots change.
3. Update the GitHub About description when the online source count or published capabilities change.
4. From the development repository, run `python scripts/check_site_bundle.py <distribution-checkout>/docs --snapshot-root <snapshot-checkout>` and confirm that the 24 URLs pass. Use the distribution checkout as the snapshot for an unpublished candidate and the release tag checkout for a published release.
5. Before an authorized GitHub Release publication, verify the Zenodo repository integration if a DOI is planned. Record the DOI in `CITATION.cff` after Zenodo supplies it. Pages pushes, GitHub About changes, release publication, and Zenodo integration changes require explicit user authorization.
- **Performance review**: read the Performance report by query, country and page to
  see which real queries surface which language page. Treat the numbers as
  observation only; they do not promise traffic or ranking, and passing local
  checks never establishes indexing.
- **Per-language search-phrase drafts**: the phrases below describe actual page
  content for future title and description work. Search volume was not checked for
  any of them, and none implies a ranking claim.
  - English: "Classical Chinese sentence-pattern search", "Literary Sinitic", and "textual collation / variant comparison".
    The landing page and database guide name the Japanese Kanbun and Korean
    Hanmun traditions. See [Literary Sinitic and East Asia](https://brill.com/downloadpdf/display/book/9789004437302/front-4.pdf#page=11).
  - Korean: "한문 문형 검색", "판본 대조", "교감".
  - Japanese: "漢文 文型 検索", "漢文 原文 検索", "校勘", "異文対照" and "無料".
  - Simplified Chinese: "文言文 句型 检索", "古汉语 虚词", "版本对校 / 校勘".
  - Traditional Chinese: "文言文 句型 檢索", "古漢語 虛詞", "版本對校 / 校勘".
  - Vietnamese: "tìm mẫu câu Hán văn", "tra cứu chữ Hán", "đối chiếu dị bản", and "khảo dị". The landing and
    database pages distinguish Literary Sinitic (Hán văn or văn ngôn), Chinese
    characters (chữ Hán), and chữ Nôm for writing Vietnamese. In the database
    guide, Hán-Nôm describes mixed holdings and a shared OCR index, and Việt Điển
    uses the [provider's spelling](https://www.viet-dien.com/data). Term usage:
    "mẫu câu" is the standard Vietnamese word for a sentence pattern in grammar
    instruction; "Hán văn" is the Vietnamese scholarly term for Literary Sinitic
    writing; "tìm" matches software UI usage such as Microsoft vi-vn Support.
    No native-speaker review is claimed.

The six pattern guides present seven researcher-confirmed original-text G1
examples with pinned chapter citations, a link to `patterns/mvp.toml`, copyable
Pattern DSL recipes (alternatives `(爲|為)`, slot exclusions `{A:1..20 not 是}`,
non-capturing gaps `{..3}`, and window scopes `@window:40`), textual collation
and Markdown export guidance (using aligned edition-comparison terminology
across `ko`, `ja`, `zh-hans`, `zh-hant`, and `vi`), and a synchronized FAQ
covering multiple candidate placements, `@clause` vs `@sentence`, and
`classification_unreviewed` under **Needs review**. The six MCP guides document how to merge the local server
entry in Claude Desktop, Cursor, and Windsurf, expose `FAQPage` JSON-LD matching
the visible FAQ, and explain how to verify CBETA
and NDL results. An independent model reviewed these edits in all six locales
for terminology, attestation, and source-disclosure scope. Host instructions
were checked against the published configuration guides, and the CBETA flags
were checked with the local v3.3 preflight.

The overview cards link to the MCP guide in the same locale. Each database
guide exposes a permalink for every source card and keeps its existing
source and section IDs. The browser marks the target card or section heading
when opened from a direct link. Each provider link uses its visible label
followed by the card heading as its accessible name. Both references are in
the HTML so assistive tools can identify the source without JavaScript.
An independent model reviewed the localized permalink labels and the provider
link structure. Offline Chrome exposed distinct names for all 52 links per
guide with JavaScript disabled. Native-speaker and screen reader testing
remain open.

## Official references

- Title links: <https://developers.google.com/search/docs/appearance/title-link>
- Snippets and meta descriptions: <https://developers.google.com/search/docs/appearance/snippet>
- Canonical URLs: <https://developers.google.com/search/docs/crawling-indexing/consolidate-duplicate-urls>
- Localized page versions: <https://developers.google.com/search/docs/specialty/international/localized-versions>
- Sitemap building and submission: <https://developers.google.com/search/docs/crawling-indexing/sitemaps/build-sitemap>
- robots.txt introduction: <https://developers.google.com/search/docs/crawling-indexing/robots/intro>
- Structured data introduction: <https://developers.google.com/search/docs/appearance/structured-data/intro-structured-data>
- Search Console start: <https://developers.google.com/search/docs/monitor-debug/search-console-start>

## Limits

- Publishing and submitting do not guarantee indexing or any ranking; search engines
  decide.
- The pages and READMEs describe the tool as a research aid that collects candidates.
  They do not claim grammatical analysis, complete coverage of a corpus, or results
  online sources cannot give (online results are excerpts with per-source limits).
- The guides quote short public-domain passages with pinned chapter links.
  The seven G1 examples remain separate from two custom searches. The latter
  use 若…則 in 《禮記》〈內則〉 and 豈…哉 in 《孟子》〈公孫丑下〉 to illustrate
  how punctuation and slot bounds affect character placement. They do not
  change `patterns/mvp.toml` or establish new grammatical annotations.
- Nothing is announced to institutions, databases, mailing lists or forums unless the
  owner asks for it.
