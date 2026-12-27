"""Check the complete local publication bundle without making network requests."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import tomllib
import unicodedata
import urllib.request
from collections.abc import Callable
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from xml.etree import ElementTree

TITLE_MAX_EAW = 60
DESC_MAX_EAW = 160
PUBLIC_REPOSITORY_URL = "https://github.com/cobari/CPE-release"
PRIVATE_REPOSITORY_URL = "https://github.com/cobari/CPE"
ASSET_MAX_BYTES = 512 * 1024
FONT_MAX_BYTES = 128 * 1024
ASSET_BUNDLE_MAX_BYTES = 4 * 1024 * 1024
_FONT_SUFFIXES = {".woff", ".woff2", ".ttf", ".otf"}
_RESOURCE_LINK_REL = {
    "apple-touch-icon",
    "icon",
    "manifest",
    "modulepreload",
    "preconnect",
    "prefetch",
    "preload",
    "stylesheet",
}
_CSS_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)'"\s]+))\s*\)""", re.I)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DB_REGION_IDS: tuple[str, ...] = (
    "region-korea",
    "region-japan",
    "region-china",
    "region-taiwan",
    "region-vietnam",
    "local-folders",
)
DB_SOURCE_IDS: tuple[str, ...] = (
    "db-itkc",
    "db-ndl",
    "db-cbeta",
    "db-cyberseodang",
    "db-docusky",
    "db-historydb",
    "db-sillok",
    "db-nrich",
    "db-ith",
    "db-nahf",
    "db-vietdien",
    "db-sat",
    "db-aksarchive",
    "db-ships",
    "db-engishiki",
    "db-thdl",
    "db-csid",
    "db-cand",
    "db-kyudb",
    "db-woodslip",
    "db-mokkanko",
    "db-ryuoki",
    "db-fosizhi",
    "db-uigwe",
    "db-nrich_epigraphy",
    "db-jicheng",
    "db-diary",
    "db-regional",
    "db-jozen",
    "db-jurin",
    "db-shinshu",
    "db-sinoryukyu",
    "db-huidian",
    "db-sinicacorp",
    "db-waks",
)


def eaw_len(text: str) -> int:
    """Measure East Asian Width units (W/F=2, others=1)."""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in text)


LOCALES: tuple[dict[str, str], ...] = (
    {"route": "", "lang": "en", "hreflang": "en", "og_locale": "en_US"},
    {"route": "ko", "lang": "ko", "hreflang": "ko", "og_locale": "ko_KR"},
    {"route": "ja", "lang": "ja", "hreflang": "ja", "og_locale": "ja_JP"},
    {
        "route": "zh-hans",
        "lang": "zh-Hans",
        "hreflang": "zh-Hans",
        "og_locale": "zh_CN",
    },
    {
        "route": "zh-hant",
        "lang": "zh-Hant",
        "hreflang": "zh-Hant",
        "og_locale": "zh_TW",
    },
    {"route": "vi", "lang": "vi", "hreflang": "vi", "og_locale": "vi_VN"},
)
SECTIONS: tuple[str, ...] = ("", "databases", "patterns", "mcp")


_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class Page(HTMLParser):
    """Minimal HTML tag and title inspector for static site verification."""

    def __init__(self, source: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        self.labels: dict[str, str] = {}
        self.filter_controls: list[dict[str, str]] = []
        self.body_texts: list[tuple[str, str]] = []
        self.data_tables: list[dict[str, Any]] = []
        self._in_title = False
        self._in_body = False
        self._skip_depth = 0
        self._lang_stack: list[tuple[str, str]] = []
        self._title_parts: list[str] = []
        self._label_for: str | None = None
        self._label_parts: list[str] = []
        self._in_filter_form = False
        self._current_table: dict[str, Any] | None = None
        self._table_section: str | None = None
        self._in_tr = False
        self._saw_row_cell = False
        self.feed(source)
        self.close()

    @property
    def title(self) -> str:
        return "".join(self._title_parts).strip()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = [key for key, _ in attrs]
        if len(names) != len(set(names)):
            raise ValueError(f"Duplicate attributes on {tag}")
        attr_map = {key: value or "" for key, value in attrs}
        self.tags.append((tag, attr_map))
        if tag not in _VOID_TAGS:
            inherited = self._lang_stack[-1][1] if self._lang_stack else ""
            active_lang = attr_map.get("lang", inherited)
            self._lang_stack.append((tag, active_lang))
        if tag == "body":
            self._in_body = True
        if tag in {"script", "style"}:
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        elif tag == "form" and "source-filter" in attr_map.get("class", "").split():
            self._in_filter_form = True
        elif tag == "label":
            self._label_for = attr_map.get("for", "").strip()
            self._label_parts = []
        elif self._in_filter_form and tag in {"input", "select"}:
            self.filter_controls.append(attr_map)
        elif tag == "table" and "data-table" in attr_map.get("class", "").split():
            self._current_table = {
                "attrs": attr_map,
                "has_caption": False,
                "thead_ths": [],
                "tbody_first_cells": [],
            }
            self.data_tables.append(self._current_table)
            self._table_section = None
            self._in_tr = False
            self._saw_row_cell = False
        elif self._current_table is not None:
            if tag == "caption":
                self._current_table["has_caption"] = True
            elif tag in {"thead", "tbody"}:
                self._table_section = tag
            elif tag == "tr":
                self._in_tr = True
                self._saw_row_cell = False
            elif tag == "th" and self._table_section == "thead":
                self._current_table["thead_ths"].append(attr_map)
            elif (
                tag in {"th", "td"}
                and self._table_section == "tbody"
                and self._in_tr
                and not self._saw_row_cell
            ):
                self._current_table["tbody_first_cells"].append((tag, attr_map))
                self._saw_row_cell = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "body":
            self._in_body = False
        if tag in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
        if tag not in _VOID_TAGS:
            for idx in range(len(self._lang_stack) - 1, -1, -1):
                if self._lang_stack[idx][0] == tag:
                    del self._lang_stack[idx:]
                    break
        if tag == "title":
            self._in_title = False
        elif tag == "form" and self._in_filter_form:
            self._in_filter_form = False
        elif tag == "label" and self._label_for is not None:
            text = "".join(self._label_parts).strip()
            if self._label_for and text:
                self.labels[self._label_for] = text
            self._label_for = None
            self._label_parts = []
        elif tag == "table" and self._current_table is not None:
            self._current_table = None
            self._table_section = None
            self._in_tr = False
            self._saw_row_cell = False
        elif self._current_table is not None:
            if tag in {"thead", "tbody"} and self._table_section == tag:
                self._table_section = None
            elif tag == "tr":
                self._in_tr = False
                self._saw_row_cell = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)
        if self._label_for is not None:
            self._label_parts.append(data)
        if self._in_body and self._skip_depth == 0:
            active_lang = self._lang_stack[-1][1] if self._lang_stack else ""
            self.body_texts.append((active_lang, data))


def _page_file(root: Path, route: str, section: str) -> Path:
    parts = [p for p in (route, section) if p]
    return root.joinpath(*parts, "index.html")


def _extract_jsonld_blocks(source: str, label: str) -> list[dict[str, object]]:
    matches = re.findall(
        r'<script type="application/ld\+json">(.*?)</script>',
        source,
        re.S,
    )
    if not matches:
        raise ValueError(f"Missing JSON-LD structured data: {label}")
    blocks: list[dict[str, object]] = []
    for raw in matches:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"Invalid JSON-LD for {label}: {error}") from None
        if not isinstance(parsed, dict):
            raise ValueError(f"JSON-LD block must be an object: {label}")
        blocks.append(parsed)
    return blocks


def _resolve_in_bundle(
    root: Path, base_netloc: str, base_path: str, page_url: str, target: str
) -> Path | None:
    if not target or target.startswith(("#", "data:", "mailto:")):
        return None
    parsed = urlparse(urljoin(page_url, target))
    if parsed.netloc != base_netloc:
        return None
    if not parsed.path.startswith(base_path):
        raise ValueError(f"Same-host link leaves the site bundle: {target}")
    relative = unquote(parsed.path[len(base_path) :]).lstrip("/")
    destination = (root / relative).resolve()
    if not destination.is_relative_to(root):
        raise ValueError(f"Link escapes bundle: {target}")
    if destination.is_dir():
        destination = destination / "index.html"
    if not destination.is_file():
        raise ValueError(f"Missing publication dependency: {destination}")
    return destination


def _check_jsonld(
    blocks: list[dict[str, object]],
    *,
    label: str,
    section: str,
    lang: str,
    canon: str,
    version: str,
    root: Path,
    base_netloc: str,
    base_path: str,
) -> None:
    by_type = {block.get("@type"): block for block in blocks}
    if section == "":
        app = by_type.get("SoftwareApplication")
        if (
            not app
            or app.get("softwareVersion") != version
            or app.get("url") != canon
            or app.get("inLanguage") != lang
        ):
            raise ValueError(f"Wrong SoftwareApplication JSON-LD: {label}")
        for key in (
            "downloadUrl",
            "releaseNotes",
            "codeRepository",
            "screenshot",
            "image",
            "datePublished",
            "dateModified",
        ):
            val = app.get(key)
            if not isinstance(val, str) or not val:
                raise ValueError(f"Missing SoftwareApplication {key}: {label}")
        for dkey in ("datePublished", "dateModified"):
            if not _DATE_RE.match(str(app[dkey])):
                raise ValueError(f"Invalid SoftwareApplication {dkey}: {label}")
        if app.get("codeRepository") != PUBLIC_REPOSITORY_URL:
            raise ValueError(
                f"SoftwareApplication codeRepository must point to public "
                f"{PUBLIC_REPOSITORY_URL}: {label}"
            )
        same_as = app.get("sameAs")
        if not isinstance(same_as, list) or PUBLIC_REPOSITORY_URL not in same_as:
            raise ValueError(
                f"SoftwareApplication sameAs must include {PUBLIC_REPOSITORY_URL}: "
                f"{label}"
            )
        if any(
            isinstance(url, str) and url.rstrip("/") == PRIVATE_REPOSITORY_URL
            for url in same_as
        ):
            raise ValueError(
                f"SoftwareApplication sameAs must not reference private "
                f"{PRIVATE_REPOSITORY_URL}: {label}"
            )
        author = app.get("author")
        if not isinstance(author, dict) or not author.get("url"):
            raise ValueError(f"Missing SoftwareApplication author.url: {label}")
        _resolve_in_bundle(root, base_netloc, base_path, canon, str(app["screenshot"]))
        _resolve_in_bundle(root, base_netloc, base_path, canon, str(app["image"]))
        website = by_type.get("WebSite")
        if (
            not website
            or website.get("url") != canon
            or website.get("inLanguage") != lang
            or not isinstance(website.get("name"), str)
            or not website.get("name")
        ):
            raise ValueError(f"Missing or wrong WebSite JSON-LD: {label}")
        return

    article = by_type.get("TechArticle")
    if not article or article.get("url") != canon or article.get("inLanguage") != lang:
        raise ValueError(f"Wrong TechArticle JSON-LD: {label}")
    for key in ("image", "datePublished", "dateModified"):
        val = article.get(key)
        if not isinstance(val, str) or not val:
            raise ValueError(f"Missing TechArticle {key}: {label}")
    for dkey in ("datePublished", "dateModified"):
        if not _DATE_RE.match(str(article[dkey])):
            raise ValueError(f"Invalid TechArticle {dkey}: {label}")
    author = article.get("author")
    publisher = article.get("publisher")
    main_page = article.get("mainEntityOfPage")
    if not isinstance(author, dict) or not author.get("url"):
        raise ValueError(f"Missing TechArticle author.url: {label}")
    if not isinstance(publisher, dict) or not publisher.get("name"):
        raise ValueError(f"Missing TechArticle publisher: {label}")
    if not isinstance(main_page, dict) or main_page.get("@id") != canon:
        raise ValueError(f"Wrong TechArticle mainEntityOfPage: {label}")
    _resolve_in_bundle(root, base_netloc, base_path, canon, str(article["image"]))

    crumbs = by_type.get("BreadcrumbList")
    elements = crumbs.get("itemListElement") if crumbs else None
    if not isinstance(elements, list) or not elements:
        raise ValueError(f"Missing BreadcrumbList JSON-LD: {label}")
    for item in elements:
        if not isinstance(item, dict) or not isinstance(item.get("item"), str):
            raise ValueError(f"Invalid BreadcrumbList item: {label}")
        _resolve_in_bundle(root, base_netloc, base_path, canon, item["item"])

    if section in ("patterns", "mcp"):
        faq = by_type.get("FAQPage")
        main_entity = faq.get("mainEntity") if faq else None
        if not isinstance(main_entity, list) or not main_entity:
            raise ValueError(f"Missing FAQPage JSON-LD: {label}")


def _check_page_links_and_assets(
    page: Page,
    *,
    route: str,
    section: str,
    label: str,
    canon: str,
    version: str,
    social: dict[str, str],
    root: Path,
    base_netloc: str,
    base_path: str,
    image_base: str,
) -> int:
    language = route or "en"
    if section == "":
        previews = [
            attrs
            for tag, attrs in page.tags
            if tag == "img" and attrs.get("width") == "1180"
        ]
        if len(previews) != 1:
            raise ValueError(f"Expected one localized GUI preview: {label}")
        preview = previews[0]
        expected_preview = image_base + f"interface-preview-{language}.png"
        expected_sources = {
            (image_base + f"interface-preview-{language}{suffix}.png", width)
            for suffix, width in [("", "1180w"), ("-2x", "2360w"), ("-4x", "4720w")]
        }
        actual_sources = {
            (urljoin(canon, target), width)
            for target, width in (
                part.strip().split() for part in preview.get("srcset", "").split(",")
            )
        }
        if (
            urljoin(canon, preview.get("src", "")) != expected_preview
            or actual_sources != expected_sources
        ):
            raise ValueError(f"GUI preview language disagrees with page: {label}")

    targets: list[str] = []
    for tag, attrs in page.tags:
        resources = [attrs[key] for key in ("src", "poster") if key in attrs]
        if "srcset" in attrs:
            resources.extend(
                part.split()[0] for part in attrs["srcset"].split(",") if part.strip()
            )
        if "href" in attrs:
            if tag == "link" and _RESOURCE_LINK_REL.intersection(
                attrs.get("rel", "").split()
            ):
                resources.append(attrs["href"])
            else:
                targets.append(attrs["href"])
        for target in resources:
            _check_resource_url(target, canon, label)
        targets.extend(resources)
    targets.append(social["og:image"])

    if section == "":
        if any("docs/mcp.md" in target for target in targets):
            raise ValueError(f"Landing page must link internal mcp/: {label}")
        release_base = "https://github.com/cobari/CPE-release/releases/"
        release_links = [
            target for target in targets if target.startswith(release_base)
        ]
        expected_release_links = {
            release_base + f"tag/v{version}",
            release_base + f"download/v{version}/cpe-gui.exe",
        }
        if set(release_links) != expected_release_links:
            raise ValueError(f"Download links and package version disagree: {label}")
    elif section == "databases":
        expected_release = (
            f"https://github.com/cobari/CPE-release/releases/tag/v{version}"
        )
        if expected_release not in targets:
            raise ValueError(f"Database guide missing release download link: {label}")
        ids = [a["id"] for _tag, a in page.tags if "id" in a and a["id"]]
        if len(ids) != len(set(ids)):
            raise ValueError(f"Duplicate element id on databases guide: {label}")
        missing_anchors = (set(DB_REGION_IDS) | set(DB_SOURCE_IDS)) - set(ids)
        if missing_anchors:
            raise ValueError(
                f"Missing database anchor IDs on {label}: {sorted(missing_anchors)}"
            )
        if len(page.filter_controls) < 3:
            raise ValueError(f"Database filter missing labeled controls on {label}")
        for ctrl in page.filter_controls:
            ctrl_id = ctrl.get("id", "").strip()
            if not ctrl_id or ctrl_id not in page.labels:
                raise ValueError(
                    f"Database filter control missing <label for>: {label}"
                )
            if "aria-label" in ctrl:
                raise ValueError(
                    f"Database filter control has redundant aria-label: {label}"
                )
    elif section == "mcp":
        expected_mcp = (
            "https://github.com/cobari/CPE-release/releases/"
            f"download/v{version}/cpe-mcp.exe"
        )
        if expected_mcp not in targets:
            raise ValueError(f"MCP guide missing cpe-mcp.exe download link: {label}")

    checked = 0
    resolved_files: set[Path] = set()
    for target in targets:
        parsed = urlparse(target)
        prefix = "/cobari/CPE-release/blob/main/"
        if parsed.netloc == "github.com" and parsed.path.startswith(prefix):
            path = (root.parent / unquote(parsed.path.removeprefix(prefix))).resolve()
            if not path.is_relative_to(root.parent) or not path.is_file():
                raise ValueError(f"Missing distribution repository file: {target}")
        dest = _resolve_in_bundle(root, base_netloc, base_path, canon, target)
        if dest is not None:
            resolved_files.add(dest)
            checked += 1

    for sibling in SECTIONS:
        if sibling == section:
            continue
        expected_file = _page_file(root, route, sibling).resolve()
        if expected_file not in resolved_files:
            raise ValueError(
                f"Page {label} does not link sibling route: {sibling or 'overview'}"
            )
    return checked


def _check_404_and_robots(root: Path, routes: list[str], site_base: str) -> None:
    not_found_source = (root / "404.html").read_text(encoding="utf-8")
    not_found = Page(not_found_source)
    robots = {
        a.get("content", "")
        for tag, a in not_found.tags
        if tag == "meta" and a.get("name") == "robots"
    }
    if not any("noindex" in value for value in robots):
        raise ValueError("404.html must be noindex")
    if any(tag == "script" for tag, _ in not_found.tags):
        raise ValueError("404.html must not use JavaScript")
    locale_paths = {
        "/CPE-release/" + (route + "/" if route else "") for route in routes
    }
    not_found_links = {
        a.get("href", "")
        for tag, a in not_found.tags
        if tag == "a" and a.get("href", "").startswith("/CPE-release/")
    }
    if not locale_paths <= not_found_links:
        raise ValueError("404.html must link all six language roots")
    robots_text = (root / "robots.txt").read_text(encoding="utf-8")
    _check_robots(robots_text, site_base, "/*.md$", "robots.txt")


def _check_robots(text: str, site_base: str, markdown_rule: str, location: str) -> None:
    sitemaps: set[str] = set()
    wildcard_disallows: set[str] = set()
    agents: set[str] = set()
    found_group_rules = False
    for line in text.splitlines():
        name, _, value = line.split("#", 1)[0].partition(":")
        name, value = name.strip().lower(), value.strip()
        if name == "sitemap":
            sitemaps.add(value)
        elif name == "user-agent":
            if found_group_rules:
                agents.clear()
                found_group_rules = False
            agents.add(value)
        elif name in ("allow", "disallow"):
            found_group_rules = True
            if name == "disallow" and "*" in agents:
                wildcard_disallows.add(value)
    if urljoin(site_base, "sitemap.xml") not in sitemaps:
        raise ValueError(f"{location} does not identify this sitemap")
    if markdown_rule not in wildcard_disallows:
        raise ValueError(f"{location} must disallow raw Markdown with {markdown_rule}")


def _check_resource_url(target: str, page_url: str, label: str) -> None:
    origin = urlparse(page_url)
    parsed = urlparse(urljoin(page_url, target))
    if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc):
        raise ValueError(f"External page resource on {label}: {target}")


def _check_assets(root: Path, site_base: str) -> None:
    origin = urlparse(site_base)
    total = 0
    for asset in sorted((root / "assets").rglob("*")):
        if not asset.is_file():
            continue
        size = asset.stat().st_size
        limit = (
            FONT_MAX_BYTES
            if asset.suffix.lower() in _FONT_SUFFIXES
            else ASSET_MAX_BYTES
        )
        if size > limit:
            raise ValueError(
                f"Asset byte budget exceeded ({size} > {limit}): {asset.name}"
            )
        total += size
        if asset.suffix.lower() != ".css":
            continue
        relative = asset.relative_to(root).as_posix()
        css_url = urljoin(site_base, relative)
        raw = re.sub(r"/\*.*?\*/", "", asset.read_text(encoding="utf-8"), flags=re.S)
        if re.search(r"@import\b", raw, flags=re.I):
            raise ValueError(
                f"Use a local stylesheet link instead of CSS @import: {relative}"
            )
        for match in _CSS_URL_RE.finditer(raw):
            target = next(value for value in match.groups() if value is not None)
            _check_resource_url(target, css_url, relative)
            _resolve_in_bundle(root, origin.netloc, origin.path, css_url, target)
    if total > ASSET_BUNDLE_MAX_BYTES:
        raise ValueError(f"Site asset bundle byte budget exceeded: {total}")


def _check_scroll_regions(page: Page, label: str) -> None:
    headings = {
        attrs["id"]
        for tag, attrs in page.tags
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and attrs.get("id")
    }
    for index, (tag, attrs) in enumerate(page.tags):
        if tag == "button" and "copy-code" in attrs.get("class", "").split():
            if "aria-live" in attrs:
                raise ValueError(f"Copy button must not set aria-live: {label}")
            if (
                not attrs.get("data-success", "").strip()
                or not attrs.get("data-fallback", "").strip()
            ):
                raise ValueError(
                    f"Copy button requires data-success and data-fallback: {label}"
                )
            next_tag, next_attrs = (
                page.tags[index + 1] if index + 1 < len(page.tags) else ("", {})
            )
            if (
                next_tag != "pre"
                or "code-block" not in next_attrs.get("class", "").split()
                or next_attrs.get("aria-labelledby") not in headings
            ):
                raise ValueError(f"Copy button must precede headed code-block: {label}")
        if tag != "pre" and "data-table-wrap" not in attrs.get("class", "").split():
            continue
        if (
            attrs.get("tabindex") != "0"
            or attrs.get("role") != "region"
            or attrs.get("aria-labelledby") not in headings
        ):
            raise ValueError(
                f"Scrollable region needs keyboard focus and a heading: {label}"
            )


def _check_data_tables(page: Page, label: str) -> None:
    headings = {
        attrs["id"]
        for tag, attrs in page.tags
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and attrs.get("id")
    }
    for table in page.data_tables:
        if (
            not table["has_caption"]
            and table["attrs"].get("aria-labelledby") not in headings
        ):
            raise ValueError(
                f"Data table needs a caption or heading aria-labelledby: {label}"
            )
        thead_ths = table["thead_ths"]
        if not thead_ths or any(th.get("scope") != "col" for th in thead_ths):
            raise ValueError(f"Data table column headers need scope='col': {label}")
        first_cells = table["tbody_first_cells"]
        if not first_cells or any(
            cell_tag != "th" or cell_attrs.get("scope") != "row"
            for cell_tag, cell_attrs in first_cells
        ):
            raise ValueError(
                f"Data table rows need <th scope='row'> first cells: {label}"
            )


def _check_inline_lang(page: Page, page_lang: str, label: str) -> None:
    for active_lang, text in page.body_texts:
        lang = active_lang.strip().lower()
        for pattern in ("以…爲", "雖…而", "非…不"):
            if pattern in text and lang != "lzh":
                raise ValueError(
                    f"Unmarked Literary Sinitic pattern {pattern!r} "
                    f"without lang='lzh': {label}"
                )
        if "고전원문" in text and page_lang.lower() != "ko" and lang != "ko":
            raise ValueError(
                f"Unmarked Korean phrase '고전원문' without lang='ko': {label}"
            )


# These providers serve no HTTPS site; every other card must link over HTTPS.
_HTTP_ONLY_PROVIDERS = frozenset({"db-sinoryukyu", "db-huidian"})


def _check_database_cards(source: str, label: str) -> None:
    """Verify every database source card carries scope metadata and an official link."""
    for card_id in DB_SOURCE_IDS:
        match = re.search(
            rf'<article\b[^>]*\bid="{re.escape(card_id)}"[^>]*>(.*?)</article>',
            source,
            re.S,
        )
        if match is None:
            raise ValueError(f"Missing database card {card_id}: {label}")
        body = match.group(1)
        if 'class="source-meta"' not in body:
            raise ValueError(f"Missing .source-meta on {card_id}: {label}")
        link_match = re.search(
            r'<p\s+class="source-provider-link"[^>]*>\s*<a\s+[^>]*href="(https?://[^"]+)"',
            body,
            re.S,
        )
        if link_match is None or (
            link_match.group(1).startswith("http://")
            and card_id not in _HTTP_ONLY_PROVIDERS
        ):
            raise ValueError(f"Missing official provider link on {card_id}: {label}")


_CHINESE_REQUIRED_TERMS: dict[str, tuple[str, ...]] = {
    "zh-hans": ("句型", "古汉语", "虚词", "文言文"),
    "zh-hant": ("句型", "古漢語", "虛詞", "文言文"),
}
_SECTION_REQUIRED_TERMS: dict[tuple[str, str], tuple[str, ...]] = {
    ("", ""): ("Free", "NDL OCR", "ITKC", "CBETA"),
    ("", "databases"): ("Free", "NDL OCR", "ITKC", "CBETA"),
    ("ja", ""): (
        "無料",
        "原文",
        "NDL OCR",
        "NDL次世代デジタルライブラリー",
        "白文",
        "一括検索",
        "漢文訓読",
    ),
    ("ja", "databases"): (
        "無料",
        "原文",
        "NDL OCR",
        "NDL次世代デジタルライブラリー",
        "白文",
        "一括検索",
        "漢文訓読",
    ),
    ("ko", "databases"): ("무료", "원문", "NDL OCR", "승정원일기"),
    ("vi", ""): ("miễn phí", "NDL OCR", "Hán Nôm", "Việt Điển"),
    ("vi", "databases"): ("miễn phí", "NDL OCR", "Hán Nôm", "Việt Điển"),
}


def _check_locale_terms(source: str, route: str, section: str, label: str) -> None:
    required = _CHINESE_REQUIRED_TERMS.get(route)
    if required:
        missing = [term for term in required if term not in source]
        if missing:
            raise ValueError(
                f"Missing scholarly Chinese terms on {label}: {', '.join(missing)}"
            )
    section_required = _SECTION_REQUIRED_TERMS.get((route, section))
    if section_required:
        missing = [term for term in section_required if term not in source]
        if missing:
            raise ValueError(
                f"Missing required locale terms on {label}: {', '.join(missing)}"
            )


def _check_citation_repository(root: Path) -> None:
    citation = root.parent / "CITATION.cff"
    if not citation.is_file():
        return
    text = citation.read_text(encoding="utf-8")
    match = re.search(r'^repository-code:\s*"?([^"\s]+)"?\s*$', text, flags=re.M)
    if match and match.group(1).rstrip("/") == PRIVATE_REPOSITORY_URL:
        raise ValueError(
            f"CITATION.cff repository-code must point to public {PUBLIC_REPOSITORY_URL}"
        )


def _check_sitemap(
    root: Path,
    canonical: dict[tuple[str, str], str],
    section_alternates: dict[str, dict[str, str]],
) -> set[str]:
    sitemap = ElementTree.parse(root / "sitemap.xml")
    urls: set[str] = set()
    for url_node in sitemap.getroot():
        if not url_node.tag.endswith("}url"):
            continue
        loc_node = next(
            (n for n in url_node if n.tag.endswith("}loc")),
            None,
        )
        if loc_node is None or not loc_node.text:
            raise ValueError("Sitemap <url> missing <loc>")
        loc_url = loc_node.text
        urls.add(loc_url)
        lastmod_node = next(
            (n for n in url_node if n.tag.endswith("}lastmod")),
            None,
        )
        if (
            lastmod_node is None
            or not lastmod_node.text
            or not _DATE_RE.match(lastmod_node.text.strip())
        ):
            raise ValueError(f"Sitemap <url> missing valid <lastmod>: {loc_url}")
        matching_keys = [k for k, v in canonical.items() if v == loc_url]
        if len(matching_keys) != 1:
            raise ValueError(f"Unexpected sitemap URL: {loc_url}")
        _, section = matching_keys[0]
        alts = {
            link.attrib.get("hreflang", ""): link.attrib.get("href", "")
            for link in url_node
            if link.tag.endswith("}link") and link.attrib.get("rel") == "alternate"
        }
        if alts != section_alternates[section]:
            raise ValueError(f"Sitemap xhtml:link alternates disagree: {loc_url}")
    if urls != set(canonical.values()):
        raise ValueError("Sitemap and locale/section routes disagree")
    return urls


def _check_snapshot(root: Path, release: dict[str, Any]) -> None:
    root = root.resolve()
    for key in ("source_snapshot", "distribution_config_snapshot"):
        snapshot = release.get(key)
        if not isinstance(snapshot, dict) or not snapshot:
            raise ValueError(f"Missing release manifest snapshot: {key}")
        if key == "distribution_config_snapshot" and set(snapshot) != {
            "pyproject.toml",
            "uv.lock",
        }:
            raise ValueError("Incomplete distribution configuration snapshot")
        for name, digest in snapshot.items():
            path = (root / name).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise ValueError(f"Missing or invalid snapshot file: {name}")
            with path.open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != digest:
                    raise ValueError(f"Release snapshot hash mismatch: {name}")


def _check_png_references(root: Path, pages: list[str]) -> None:
    css = (root / "assets" / "style.css").read_text(encoding="utf-8")
    not_found = (root / "404.html").read_text(encoding="utf-8")
    markup = re.sub(r"<!--.*?-->", "", "\n".join([*pages, not_found]), flags=re.S)
    style = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    references = set(re.findall(r"[a-zA-Z0-9_-]+\.png", markup + "\n" + style))
    unused = sorted(
        p.name for p in (root / "assets").glob("*.png") if p.name not in references
    )
    if unused:
        raise ValueError(f"Unreferenced site PNG assets: {', '.join(unused)}")


_PREPUB_DISCOVERABILITY_PHRASES = (
    "unpublished candidate",
    "proposed settings for the v",
)


def _check_discoverability_published(root: Path, release: dict[str, Any]) -> None:
    if release.get("published") is not True:
        return
    disc_path = root.parent / "discoverability.md"
    if not disc_path.is_file():
        return
    for line in disc_path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^\s*\d+\.\s", line):
            continue
        lowered = line.lower()
        for phrase in _PREPUB_DISCOVERABILITY_PHRASES:
            if phrase in lowered:
                raise ValueError(
                    f"Stale pre-publication phrasing in discoverability.md: {phrase}"
                )


def _check_shipped_markdown_links(root: Path, project: dict[str, Any]) -> None:
    includes = (
        project.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("sdist", {})
        .get("include")
    )
    if not isinstance(includes, list) or not includes:
        return
    repo_root = root.parent.resolve()
    shipped_files: set[Path] = set()
    entries = [entry for entry in includes if isinstance(entry, str)]
    # Hatchling includes the metadata README even outside the include patterns.
    readme = project.get("project", {}).get("readme")
    if isinstance(readme, dict):
        readme = readme.get("file")
    if isinstance(readme, str):
        entries.append(readme)
    for entry in entries:
        rel = entry.lstrip("/")
        if "*" in rel or "?" in rel:
            shipped_files.update(
                match.resolve() for match in repo_root.glob(rel) if match.is_file()
            )
            continue
        candidate = repo_root / rel
        if candidate.is_file():
            shipped_files.add(candidate.resolve())
        elif candidate.is_dir():
            shipped_files.update(
                child.resolve() for child in candidate.rglob("*") if child.is_file()
            )
        elif candidate.suffix == ".md":
            raise ValueError(f"Missing shipped Markdown doc: {entry}")

    for doc_path in sorted(shipped_files):
        if doc_path.suffix != ".md":
            continue
        entry = doc_path.relative_to(repo_root).as_posix()
        lines: list[str] = []
        in_fence = False
        for line in doc_path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if not in_fence:
                lines.append(line)
        cleaned = re.sub(r"`[^`]+`", "", "\n".join(lines))
        for raw_target in re.findall(r"(?<!!)\[[^\]]+\]\(([^)]+)\)", cleaned):
            target = raw_target.strip().split()[0]
            if target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            rel_part = target.split("#", 1)[0]
            if not rel_part:
                continue
            resolved = (doc_path.parent / rel_part).resolve()
            if not resolved.is_relative_to(repo_root):
                raise ValueError(
                    f"Shipped Markdown link escapes root in {entry}: {target}"
                )
            if not resolved.is_file() or resolved not in shipped_files:
                raise ValueError(
                    f"Broken or unshipped Markdown link in {entry}: {target}"
                )


def _check_mcp_policy_scopes(root: Path) -> None:
    policy_path = root / "mcp-data-policy.md"
    if not policy_path.is_file():
        return
    rows = [
        line
        for line in policy_path.read_text(encoding="utf-8").splitlines()
        if line.startswith("| Online sources |")
    ]
    if not rows:
        return
    if len(rows) != 1:
        raise ValueError("Expected single Online sources row in mcp-data-policy.md")
    listed = set(re.findall(r"`([a-z0-9_-]+)`", rows[0]))
    expected = {sid.removeprefix("db-") for sid in DB_SOURCE_IDS}
    if listed != expected:
        raise ValueError(
            "mcp-data-policy.md Online sources row mismatch: "
            f"missing={sorted(expected - listed)}, extra={sorted(listed - expected)}"
        )


def check(root: Path, *, snapshot_root: Path | None = None) -> dict[str, int]:
    root = root.resolve()
    if not (root / ".nojekyll").is_file():
        raise ValueError("Missing .nojekyll in the publication root")
    project = tomllib.loads(
        (root.parent / "pyproject.toml").read_text(encoding="utf-8")
    )
    version = project["project"]["version"]
    release = json.loads((root.parent / "release.json").read_text(encoding="utf-8"))
    if release.get("version") != version or release.get("tag") != f"v{version}":
        raise ValueError("Release metadata and package version disagree")
    _check_discoverability_published(root, release)
    _check_citation_repository(root)
    _check_shipped_markdown_links(root, project)
    _check_mcp_policy_scopes(root)
    if snapshot_root is not None:
        _check_snapshot(snapshot_root, release)

    sources: dict[tuple[str, str], str] = {}
    pages: dict[tuple[str, str], Page] = {}
    canonical: dict[tuple[str, str], str] = {}
    for loc in LOCALES:
        route = loc["route"]
        for section in SECTIONS:
            key = (route, section)
            label = f"{route or 'en'}/{section}"
            source = _page_file(root, route, section).read_text(encoding="utf-8")
            sources[key] = source
            page = Page(source)
            pages[key] = page
            html_langs = [a.get("lang", "") for tag, a in page.tags if tag == "html"]
            if html_langs != [loc["lang"]]:
                raise ValueError(f"Wrong <html lang> on {label}: {html_langs}")
            values = [
                a["href"]
                for tag, a in page.tags
                if tag == "link" and a.get("rel") == "canonical"
            ]
            if len(values) != 1:
                raise ValueError(f"Expected one canonical URL: {label}")
            canonical[key] = values[0]

    base = urlparse(canonical[("", "")])
    base_path = base.path.rstrip("/") + "/"
    image_base = urljoin(canonical[("", "")], "assets/")
    all_og_locales = {loc["og_locale"] for loc in LOCALES}
    section_alternates = {
        section: {
            **{loc["hreflang"]: canonical[(loc["route"], section)] for loc in LOCALES},
            "x-default": canonical[("", section)],
        }
        for section in SECTIONS
    }

    checked = 0
    for loc in LOCALES:
        route = loc["route"]
        language = route or "en"
        for section in SECTIONS:
            key = (route, section)
            label = f"{language}/{section}"
            page = pages[key]
            canon = canonical[key]

            alternates = {
                a.get("hreflang", ""): a.get("href", "")
                for tag, a in page.tags
                if tag == "link" and a.get("rel") == "alternate"
            }
            if alternates != section_alternates[section]:
                raise ValueError(f"Incomplete reciprocal language links: {label}")

            social = {
                field: a.get("content", "")
                for tag, a in page.tags
                if tag == "meta" and (field := a.get("property") or a.get("name"))
            }
            robots_meta = social.get("robots", "")
            if "index" not in robots_meta or "noindex" in robots_meta:
                raise ValueError(f"Page must be indexable: {label}")

            title = page.title
            desc = social.get("description", "")
            if not title or not desc:
                raise ValueError(f"Missing title or meta description: {label}")
            if eaw_len(title) > TITLE_MAX_EAW:
                raise ValueError(
                    f"Title exceeds {TITLE_MAX_EAW} EAW units "
                    f"({eaw_len(title)}): {label}"
                )
            if eaw_len(desc) > DESC_MAX_EAW:
                raise ValueError(
                    f"Description exceeds {DESC_MAX_EAW} EAW units "
                    f"({eaw_len(desc)}): {label}"
                )
            if section == "mcp" and "/absolute/path/to/classic" in sources[key]:
                raise ValueError(f"MCP guide contains legacy /classic path: {label}")
            if (
                social.get("og:title") != title
                or social.get("twitter:title") != title
                or social.get("og:description") != desc
                or social.get("twitter:description") != desc
                or social.get("og:url") != canon
            ):
                raise ValueError(f"Social metadata disagrees with page: {label}")

            social_image = image_base + f"og-image-{language}.png"
            if (
                social.get("og:image") != social_image
                or social.get("twitter:image") != social_image
                or social.get("twitter:card") != "summary_large_image"
            ):
                raise ValueError(
                    f"Social preview language disagrees with page: {label}"
                )

            locale_alternates = [
                a.get("content", "")
                for tag, a in page.tags
                if tag == "meta" and a.get("property") == "og:locale:alternate"
            ]
            expected_locales = all_og_locales - {loc["og_locale"]}
            if (
                social.get("og:locale") != loc["og_locale"]
                or set(locale_alternates) != expected_locales
            ):
                raise ValueError(f"Wrong og:locale:alternate values: {label}")

            blocks = _extract_jsonld_blocks(sources[key], label)
            _check_jsonld(
                blocks,
                label=label,
                section=section,
                lang=loc["lang"],
                canon=canon,
                version=version,
                root=root,
                base_netloc=base.netloc,
                base_path=base_path,
            )
            checked += _check_page_links_and_assets(
                page,
                route=route,
                section=section,
                label=label,
                canon=canon,
                version=version,
                social=social,
                root=root,
                base_netloc=base.netloc,
                base_path=base_path,
                image_base=image_base,
            )
            _check_scroll_regions(page, label)
            _check_data_tables(page, label)
            _check_inline_lang(page, loc["lang"], label)
            if section == "databases":
                _check_database_cards(sources[key], label)
            _check_locale_terms(sources[key], route, section, label)

    routes = [loc["route"] for loc in LOCALES]
    _check_404_and_robots(root, routes, canonical[("", "")])
    _check_assets(root, canonical[("", "")])
    _check_png_references(root, list(sources.values()))
    urls = _check_sitemap(root, canonical, section_alternates)

    images = [
        (f"{stem}-{route or 'en'}{suffix}.png", dimensions)
        for route in routes
        for stem, suffix, dimensions in [
            ("interface-preview", "", (1180, 560)),
            ("interface-preview", "-2x", (2360, 1120)),
            ("interface-preview", "-4x", (4720, 2240)),
            ("og-image", "", (1200, 630)),
        ]
    ]
    for name, dimensions in images:
        data = (root / "assets" / name).read_bytes()
        if (
            data[:8] != b"\x89PNG\r\n\x1a\n"
            or struct.unpack(">II", data[16:24]) != dimensions
        ):
            raise ValueError(f"Wrong image dimensions: {name}")

    return {
        "locales": len(LOCALES),
        "sections": len(SECTIONS),
        "pages": len(pages),
        "sitemap_urls": len(urls),
        "dependencies": checked,
    }


def _response_header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        value = headers.get(name, "")
        return str(value) if value is not None else ""
    return ""


def _parse_live_sitemap(xml_text: str, base: str) -> list[str]:
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as error:
        raise ValueError(f"Invalid live sitemap XML: {error}") from None
    expected_count = len(LOCALES) * len(SECTIONS)
    urls: list[str] = []
    for url_node in root:
        if not url_node.tag.endswith("}url") and url_node.tag != "url":
            continue
        loc_node = next(
            (n for n in url_node if n.tag.endswith("}loc") or n.tag == "loc"),
            None,
        )
        if loc_node is None or not loc_node.text or not loc_node.text.startswith(base):
            raise ValueError("Live sitemap <url> has missing or foreign <loc>")
        lastmod_node = next(
            (n for n in url_node if n.tag.endswith("}lastmod") or n.tag == "lastmod"),
            None,
        )
        if (
            lastmod_node is None
            or not lastmod_node.text
            or not _DATE_RE.match(lastmod_node.text.strip())
        ):
            raise ValueError(
                f"Live sitemap <url> missing valid <lastmod>: {loc_node.text}"
            )
        urls.append(loc_node.text.strip())
    if len(urls) != expected_count or len(set(urls)) != expected_count:
        raise ValueError(
            f"Live sitemap expected {expected_count} unique URLs, found {len(urls)}"
        )
    return urls


def check_live(
    base_url: str,
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 15.0,
) -> dict[str, int]:
    """Verify the live sitemap, all 24 URLs, and both published robots.txt files."""
    base = base_url.rstrip("/") + "/"
    sitemap = urljoin(base, "sitemap.xml")
    robots_rules = {
        urljoin(base, "robots.txt"): "/*.md$",
        urljoin(base, "/robots.txt"): f"{urlparse(base).path}*.md$",
    }
    statuses: dict[str, int] = {}
    live_urls: list[str] = []

    for target in (sitemap, *robots_rules):
        req = urllib.request.Request(
            target, headers={"User-Agent": "CPE-Site-Check/1.0"}
        )
        with opener(req, timeout=timeout) as resp:
            code = int(resp.status if hasattr(resp, "status") else resp.getcode())
            if code != 200:
                raise ValueError(f"Unexpected HTTP {code} from {target}")
            statuses[target] = code
            raw = resp.read(500 * 1024).decode("utf-8-sig")
            if target == sitemap:
                ctype = _response_header(resp, "Content-Type").lower()
                if ctype and "xml" not in ctype:
                    raise ValueError(
                        f"Unexpected Content-Type for live sitemap: {ctype}"
                    )
                live_urls = _parse_live_sitemap(raw, base)
            else:
                _check_robots(raw, base, robots_rules[target], target)

    for page_url in live_urls:
        req = urllib.request.Request(
            page_url, headers={"User-Agent": "CPE-Site-Check/1.0"}
        )
        with opener(req, timeout=timeout) as resp:
            code = int(resp.status if hasattr(resp, "status") else resp.getcode())
            if code != 200:
                raise ValueError(f"Unexpected HTTP {code} from {page_url}")
            statuses[page_url] = code
            body = resp.read(1024 * 1024).decode("utf-8-sig", errors="replace")
            page = Page(body)
            if not page.title:
                raise ValueError(f"Live page missing <title>: {page_url}")
            langs = [a.get("lang", "") for tag, a in page.tags if tag == "html"]
            if not langs or not langs[0]:
                raise ValueError(f"Live page missing <html lang>: {page_url}")
            canons = [
                a["href"]
                for tag, a in page.tags
                if tag == "link" and a.get("rel") == "canonical"
            ]
            if canons != [page_url]:
                raise ValueError(
                    f"Live page canonical mismatch on {page_url}: {canons}"
                )
    return statuses


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path, help="Site docs directory")
    parser.add_argument(
        "--snapshot-root",
        type=Path,
        help="Release checkout to verify against the manifest's SHA-256s.",
    )
    parser.add_argument(
        "--live-url",
        default="",
        help="Optional published base URL to check HTTP status and crawl rules.",
    )
    args = parser.parse_args()
    summary = check(args.site, snapshot_root=args.snapshot_root)
    if args.live_url:
        summary["live_checked"] = len(check_live(args.live_url))
    print(summary)


if __name__ == "__main__":
    main()
