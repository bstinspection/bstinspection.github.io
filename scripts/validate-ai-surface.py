#!/usr/bin/env python3
"""Validate the machine-readable AI surface of bstinspection.com.

The site has a strict rule: the human-facing pages must not change when the
machine layer is updated.  This script checks a Jekyll build for:

* a stable visible DOM and static assets when a baseline build is supplied;
* a single, parseable JSON-LD @graph per content page;
* the machine endpoints (/llms.txt, /data/*.json, /data/quote-request.txt)
  and their agreement with docs/_data/*.yml;
* internal links, email-inquiry order pages, sitemap membership and robots.txt;
* fact consistency across all seven language versions.

Usage:
    python scripts/validate-ai-surface.py SITE_DIR
    python scripts/validate-ai-surface.py SITE_DIR --baseline OLD_SITE_DIR
    python scripts/validate-ai-surface.py SITE_DIR --http-base http://127.0.0.1:4000

Requires Python 3.10+ and PyYAML.  SITE_DIR is the output of a Jekyll build of
the docs/ directory (for example docs/_site, or a temporary destination).
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised only when dependency is missing
    yaml = None


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = REPO_ROOT / "docs"
ORIGIN = "https://bstinspection.com"
LANGS = ["en", "zh", "fr", "ru", "es", "pt-BR", "ar"]
MACHINE_FILES = [
    "llms.txt",
    "data/company.json",
    "data/answers.json",
    "data/content-index.json",
    "data/quote-request.txt",
]
ALLOWED_NEW_NON_HTML = set(MACHINE_FILES)
SKIP_TAGS = {"head", "script", "style", "noscript"}
FORBIDDEN_TYPES = {"FAQPage", "AggregateRating", "Review", "Person", "Rating"}

# Localized country names used in the visible About pages, in the fixed order
# recorded in LANGUAGE-AUDIT.md section 3.  Used only to verify that the
# visible HTML has not drifted from the machine facts.
COVERAGE_LOCALIZED = {
    "en": ["China", "Vietnam", "India", "Bangladesh", "Thailand", "Malaysia", "Cambodia", "Sri Lanka"],
    "zh": ["中国", "越南", "印度", "孟加拉国", "泰国", "马来西亚", "柬埔寨", "斯里兰卡"],
    "fr": ["Chine", "Vietnam", "Inde", "Bangladesh", "Thaïlande", "Malaisie", "Cambodge", "Sri Lanka"],
    "ru": ["Китай", "Вьетнам", "Индия", "Бангладеш", "Таиланд", "Малайзия", "Камбоджа", "Шри-Ланка"],
    "es": ["China", "Vietnam", "India", "Bangladés", "Tailandia", "Malasia", "Camboya", "Sri Lanka"],
    "pt-BR": ["China", "Vietnã", "Índia", "Bangladesh", "Tailândia", "Malásia", "Camboja", "Sri Lanka"],
    "ar": ["الصين", "فيتنام", "الهند", "بنغلاديش", "تايلاند", "ماليزيا", "كمبوديا", "سريلانكا"],
}

# Booking-window numeric evidence checked inside each visible service section.
BOOKING_NUMBERS = {"fa": ["30", "45"], "ipqc": ["10", "20"], "dupro": ["20", "30"], "fri": ["3"]}

WS_RE = re.compile(r"\s+")
TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_STYLE_RE = re.compile(r"<script\b.*?</script>|<style\b.*?</style>", re.S | re.I)


def norm_ws(value: str) -> str:
    return WS_RE.sub(" ", value).strip()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass
class PageInfo:
    rel: str
    url: str
    lang: str
    is_404: bool
    title: str
    description: str
    canonical: str
    links: list[dict] = field(default_factory=list)
    ld_scripts: list[str] = field(default_factory=list)
    visible_dom: list = field(default_factory=list)
    visible_text: str = ""
    ids: set[str] = field(default_factory=set)
    refs: list[tuple[str, str, str]] = field(default_factory=list)


class MetadataParser(HTMLParser):
    """Collect title, meta description, links and JSON-LD scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self._in_title = False
        self.description = ""
        self.links: list[dict[str, str]] = []
        self.ld_scripts: list[str] = []
        self._ld_buf: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta" and ad.get("name", "").lower() == "description":
            self.description = ad.get("content", "")
        elif tag == "link":
            self.links.append(ad)
        elif tag == "script" and ad.get("type", "").lower().strip() == "application/ld+json":
            self._ld_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._ld_buf is not None:
            self._ld_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._ld_buf is not None:
            self.ld_scripts.append("".join(self._ld_buf))
            self._ld_buf = None


class VisibleParser(HTMLParser):
    """Build a whitespace-normalised DOM and text view without head/scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.dom: list = []
        self.text_parts: list[str] = []
        self.ids: set[str] = set()
        self.refs: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        ad = {k.lower(): (v or "") for k, v in attrs}
        if tag in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth:
            return
        if ad.get("id"):
            self.ids.add(ad["id"])
        for key in ("href", "src", "poster"):
            if ad.get(key):
                self.refs.append((tag, key, ad[key]))
        norm_attrs = tuple(sorted((k, norm_ws(v)) for k, v in ad.items()))
        self.dom.append(("start", tag, norm_attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        # Void/self-closing tags are not tracked as skipped container tags.
        if tag.lower() not in SKIP_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in SKIP_TAGS:
            if self.skip_depth:
                self.skip_depth -= 1
            return
        if self.skip_depth:
            return
        self.dom.append(("end", tag))

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        text = norm_ws(data)
        if text:
            self.dom.append(("text", text))
            self.text_parts.append(text)


def rel_to_url(rel: str) -> str:
    if rel == "index.html":
        return "/"
    if rel.endswith("/index.html"):
        return "/" + rel[: -len("index.html")]
    return "/" + rel


def lang_for_path(url: str) -> str:
    first = url.strip("/").split("/", 1)[0]
    return first if first in LANGS and first != "en" else "en"


def parse_page(path: Path, site: Path) -> PageInfo:
    rel = path.relative_to(site).as_posix()
    url = rel_to_url(rel)
    raw = path.read_text(encoding="utf-8")
    meta = MetadataParser()
    meta.feed(raw)
    meta.close()
    vis = VisibleParser()
    vis.feed(raw)
    vis.close()
    canonical = ""
    for link in meta.links:
        if "canonical" in link.get("rel", "").lower().split():
            canonical = link.get("href", "")
            break
    return PageInfo(
        rel=rel,
        url=url,
        lang=lang_for_path(url),
        is_404=Path(rel).stem == "404",
        title=norm_ws("".join(meta.title_parts)),
        description=norm_ws(meta.description),
        canonical=canonical,
        links=meta.links,
        ld_scripts=meta.ld_scripts,
        visible_dom=vis.dom,
        visible_text=" ".join(vis.text_parts),
        ids=vis.ids,
        refs=vis.refs,
    )


def load_pages(site: Path) -> dict[str, PageInfo]:
    pages: dict[str, PageInfo] = {}
    for path in sorted(site.rglob("*.html")):
        rel = path.relative_to(site).as_posix()
        pages[rel] = parse_page(path, site)
    return pages


def find_rel(site: Path, path: str) -> str | None:
    """Map a decoded URL path to a file relative to the built site."""
    clean = path.lstrip("/")
    if path.endswith("/") or not clean:
        candidates = [clean + "index.html"]
    else:
        candidates = [clean, clean + "/index.html"]
    for candidate in candidates:
        if (site / candidate).is_file():
            return Path(candidate).as_posix()
    return None


def check_url(url: str, site: Path, pages: dict[str, PageInfo], base_url: str = ORIGIN + "/") -> str | None:
    """Return an error string if an internal URL or fragment does not resolve."""
    full = urllib.parse.urljoin(base_url, url.strip())
    parts = urllib.parse.urlsplit(full)
    if parts.scheme not in ("http", "https") or parts.netloc != "bstinspection.com":
        return None  # external or non-HTTP links are out of scope
    path = urllib.parse.unquote(parts.path or "/")
    fragment = urllib.parse.unquote(parts.fragment)
    rel = find_rel(site, path)
    if rel is None:
        return f"missing target {path} (from {url})"
    if fragment and rel.endswith(".html"):
        info = pages.get(rel)
        if info is None or fragment not in info.ids:
            return f"missing fragment #{fragment} in {path} (from {url})"
    return None


def sitemap_urls(site: Path) -> list[str]:
    root = ET.parse(site / "sitemap.xml").getroot()
    return [elem.text.strip() for elem in root.iter() if elem.tag.endswith("loc") and elem.text]


class Checker:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.count = 0
        self.sections: list[tuple[str, int, int]] = []
        self._section_errors_start = 0

    def start(self, title: str) -> None:
        self._section_title = title
        self._section_errors_start = len(self.errors)
        self._section_count_start = self.count

    def end(self) -> None:
        self.sections.append(
            (
                self._section_title,
                self.count - self._section_count_start,
                len(self.errors) - self._section_errors_start,
            )
        )

    def check(self, condition: bool, message: str) -> bool:
        self.count += 1
        if not condition:
            self.errors.append(f"{self._section_title}: {message}")
        return bool(condition)

    def equal(self, actual, expected, message: str) -> bool:
        return self.check(actual == expected, f"{message} (got {actual!r}, expected {expected!r})")

    def section_errors(self) -> list[str]:
        return self.errors[self._section_errors_start :]


def load_yaml(path: Path) -> dict:
    if yaml is None:
        raise SystemExit("PyYAML is required: pip install pyyaml")
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def is_content_rel(rel: str) -> bool:
    return rel.endswith(".html") and Path(rel).stem != "404"


def section_errors_from(items: list[str], checker: Checker, limit: int = 8) -> None:
    for item in items[:limit]:
        checker.check(False, item)
    if len(items) > limit:
        checker.check(False, f"... and {len(items) - limit} more similar issue(s)")


# ---------------------------------------------------------------------------
# Individual check groups
# ---------------------------------------------------------------------------


def check_sitemap_and_inventory(checker: Checker, site: Path, pages: dict[str, PageInfo]) -> tuple[list[str], dict]:
    checker.start("build, sitemap and content index")
    content_pages = [rel for rel in pages if is_content_rel(rel)]
    not_found_pages = [rel for rel in pages if not is_content_rel(rel)]
    checker.equal(len(content_pages), 140, "content HTML page count")
    checker.equal(len(not_found_pages), 7, "localized 404 HTML page count")

    locs = sitemap_urls(site)
    checker.equal(len(locs), 140, "sitemap URL count")
    checker.equal(len(set(locs)), len(locs), "sitemap URLs are unique")
    sitemap_set = set(locs)

    index_path = site / "data" / "content-index.json"
    content_index = {}
    if checker.check(index_path.is_file(), "data/content-index.json exists"):
        try:
            content_index = json.loads(index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            checker.check(False, f"content-index.json parses: {exc}")

    items = content_index.get("items") or []
    checker.equal(len(items), 140, "content-index item count")
    urls = [item.get("url") for item in items if isinstance(item, dict)]
    checker.equal(len(set(urls)), len(urls), "content-index URLs are unique")
    checker.equal(set(urls), sitemap_set, "content-index URL set equals sitemap URL set")
    checker.check(not any("404" in (u or "") for u in urls), "404 pages excluded from content index")
    for rel in MACHINE_FILES:
        checker.check(f"{ORIGIN}/{rel}" not in sitemap_set, f"{rel} is not in sitemap")
    checker.equal(Counter(item.get("lang") for item in items), Counter({lang: 20 for lang in LANGS}), "content index has 20 items per language")
    checker.equal(
        Counter((item.get("lang"), item.get("type")) for item in items),
        Counter({(lang, kind): count for lang in LANGS for kind, count in (("page", 13), ("article", 7))}),
        "each language has 13 pages and 7 articles",
    )

    # Every content HTML page must be indexed, and each index entry must match
    # the built page metadata.
    indexed_rels = set()
    for item in items:
        url = item.get("url", "")
        rel = find_rel(site, urllib.parse.urlsplit(url).path) if url else None
        if rel is None or rel not in pages:
            checker.check(False, f"content-index URL does not resolve to HTML: {url}")
            continue
        indexed_rels.add(rel)
        info = pages[rel]
        checker.equal(item.get("lang"), info.lang, f"{url}: language")
        checker.equal(item.get("title"), info.title.removesuffix(" | BST Inspection"), f"{url}: title matches HTML")
        checker.equal(item.get("description"), info.description, f"{url}: description matches meta")
        path = urllib.parse.urlsplit(url).path
        expected_type = "article" if "/news/" in path and not path.endswith("/news/") else "page"
        checker.equal(item.get("type"), expected_type, f"{url}: type")
        checker.check(bool(item.get("updated")), f"{url}: has updated date")
        for key in ("url", "title", "description", "lang"):
            checker.check(bool(item.get(key)), f"{url or '(missing url)'}: non-empty {key}")
    checker.equal(indexed_rels, set(content_pages), "content index covers every content HTML page")
    checker.check(bool(content_index.get("facts_updated")), "content-index has facts_updated")
    checker.end()
    return locs, content_index


def check_ui_invariance(checker: Checker, site: Path, baseline: Path, pages: dict[str, PageInfo]) -> None:
    checker.start("visible UI invariance (baseline)")
    if not baseline.is_dir():
        checker.check(False, f"baseline directory not found: {baseline}")
        checker.end()
        return

    base_files = {p.relative_to(baseline).as_posix(): p for p in baseline.rglob("*") if p.is_file()}
    site_files = {p.relative_to(site).as_posix(): p for p in site.rglob("*") if p.is_file()}
    base_html = {rel for rel in base_files if rel.endswith(".html")}
    site_html = {rel for rel in site_files if rel.endswith(".html")}
    checker.equal(site_html, base_html, "HTML page set is unchanged (no added/removed pages)")

    base_pages = {rel: parse_page(base_files[rel], baseline) for rel in sorted(base_html & site_html)}
    mismatches = []
    for rel in sorted(base_html & site_html):
        after = pages[rel]
        before = base_pages[rel]
        if before.visible_dom != after.visible_dom or before.visible_text != after.visible_text:
            detail = []
            if before.visible_text != after.visible_text:
                diff = list(
                    difflib.unified_diff(
                        before.visible_text.split(" "),
                        after.visible_text.split(" "),
                        lineterm="",
                        n=2,
                    )
                )
                detail.append("text diff: " + " / ".join(diff[:18]))
            if before.visible_dom != after.visible_dom:
                detail.append("DOM token stream differs")
            mismatches.append(f"{rel}: {'; '.join(detail)}")
    checker.check(not mismatches, f"visible body DOM/text unchanged for all HTML pages ({len(mismatches)} mismatches)")
    section_errors_from(mismatches, checker)

    # Compare every pre-existing non-HTML file except the sitemap, whose URL
    # set is checked separately because its element order is not contractual.
    changed = []
    for rel in sorted(base_files):
        if rel.endswith(".html") or rel == "sitemap.xml":
            continue
        if rel not in site_files:
            changed.append(f"{rel}: missing after change")
        elif sha256(base_files[rel]) != sha256(site_files[rel]):
            changed.append(f"{rel}: content changed")
    for rel in sorted(site_files):
        if rel.endswith(".html") or rel == "sitemap.xml":
            continue
        if rel not in base_files and rel not in ALLOWED_NEW_NON_HTML:
            changed.append(f"{rel}: unexpected new non-HTML file")
    checker.check(not changed, "CSS/JS/images/fonts/robots and other existing files are byte-identical")
    section_errors_from(changed, checker)

    base_sitemap = set(sitemap_urls(baseline))
    site_sitemap = set(sitemap_urls(site))
    checker.equal(site_sitemap, base_sitemap, "sitemap HTML URL set is unchanged")
    checker.end()


def collect_types(node, out: list[str]) -> None:
    if isinstance(node, dict):
        if "@type" in node:
            values = node["@type"] if isinstance(node["@type"], list) else [node["@type"]]
            out.extend(v for v in values if isinstance(v, str))
        for value in node.values():
            collect_types(value, out)
    elif isinstance(node, list):
        for value in node:
            collect_types(value, out)


def graph_by_type(graph: list[dict], type_name: str) -> list[dict]:
    found = []
    for node in graph:
        if not isinstance(node, dict):
            continue
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if type_name in types:
            found.append(node)
    return found


def check_jsonld(
    checker: Checker,
    site: Path,
    pages: dict[str, PageInfo],
    company: dict,
    dates: dict,
) -> None:
    checker.start("JSON-LD")
    brand = company["brand"]
    coverage = company["coverage"]
    services = company["services"]
    offers = company["pricing"]["offers"]
    dates_by_url = dates.get("by_url") or {}
    org_id = f"{ORIGIN}/#organization"
    website_id = f"{ORIGIN}/#website"
    home_url = f"{ORIGIN}/"
    doc_pages = [info for info in pages.values() if not info.is_404]

    for info in pages.values():
        if info.is_404:
            checker.equal(len(info.ld_scripts), 0, f"{info.rel}: 404 page has no JSON-LD")
            continue
        if not checker.equal(len(info.ld_scripts), 1, f"{info.rel}: exactly one JSON-LD block"):
            continue
        try:
            data = json.loads(info.ld_scripts[0])
        except json.JSONDecodeError as exc:
            checker.check(False, f"{info.rel}: JSON-LD parses ({exc})")
            continue
        checker.equal(data.get("@context"), "https://schema.org", f"{info.rel}: @context")
        graph = data.get("@graph")
        if not isinstance(graph, list):
            checker.check(False, f"{info.rel}: @graph is an array")
            continue

        # canonical / alternate links in head
        checker.equal(info.canonical, f"{ORIGIN}{info.url}", f"{info.rel}: canonical URL")
        alt_types = Counter(
            link.get("type", "") for link in info.links if "alternate" in link.get("rel", "").lower().split()
        )
        checker.check(alt_types.get("text/plain", 0) >= 1, f"{info.rel}: head links to llms.txt as text/plain")
        checker.check(alt_types.get("application/json", 0) >= 2, f"{info.rel}: head links to JSON endpoints")
        alt_hrefs = {link.get("href", "") for link in info.links if "alternate" in link.get("rel", "").lower().split()}
        for expected_href in (f"{ORIGIN}/llms.txt", f"{ORIGIN}/data/company.json", f"{ORIGIN}/data/answers.json"):
            checker.check(expected_href in alt_hrefs, f"{info.rel}: alternate link {expected_href}")

        # graph node counts and references
        orgs = graph_by_type(graph, "ProfessionalService")
        websites = graph_by_type(graph, "WebSite")
        page_nodes = [n for n in graph if any(t in ("WebPage", "CollectionPage", "ContactPage") for t in ([n.get("@type")] if isinstance(n.get("@type"), str) else (n.get("@type") or [])))]
        breadcrumbs = graph_by_type(graph, "BreadcrumbList")
        item_lists = graph_by_type(graph, "ItemList")
        offer_catalogs = graph_by_type(graph, "OfferCatalog")
        articles = graph_by_type(graph, "Article")
        all_types: list[str] = []
        collect_types(data, all_types)
        checker.check(not (set(all_types) & FORBIDDEN_TYPES), f"{info.rel}: no FAQPage/rating/Person nodes")
        checker.equal(len(orgs), 1, f"{info.rel}: one organization node")
        checker.equal(len(websites), 1, f"{info.rel}: one WebSite node")
        checker.equal(len(page_nodes), 1, f"{info.rel}: one page node")
        node_ids = [n.get("@id") for n in graph if isinstance(n, dict) and n.get("@id")]
        checker.equal(len(node_ids), len(set(node_ids)), f"{info.rel}: @id values unique in graph")
        referenced_ids = set()

        def walk_refs(value) -> None:
            if isinstance(value, dict):
                if set(value) == {"@id"}:
                    referenced_ids.add(value["@id"])
                else:
                    for child in value.values():
                        walk_refs(child)
            elif isinstance(value, list):
                for child in value:
                    walk_refs(child)

        walk_refs(graph)
        checker.check(referenced_ids <= set(node_ids), f"{info.rel}: all local @id references resolve")

        if not (orgs and websites and page_nodes):
            continue
        org = orgs[0]
        website = websites[0]
        page_node = page_nodes[0]

        # Organization and WebSite facts
        checker.equal(org.get("@id"), org_id, f"{info.rel}: organization @id")
        checker.equal(org.get("url"), home_url, f"{info.rel}: organization url uses root")
        checker.equal(org.get("name"), brand["name"], f"{info.rel}: organization name")
        checker.equal(org.get("legalName"), brand["legal_name"], f"{info.rel}: legalName")
        checker.check("alternateName" in org and brand["alternate_names"][0] in (org["alternateName"] if isinstance(org["alternateName"], list) else [org["alternateName"]]), f"{info.rel}: alternateName contains Chinese legal name")
        checker.equal(org.get("email"), brand["email"], f"{info.rel}: organization email")
        checker.equal(org.get("telephone"), brand["phone_e164"], f"{info.rel}: organization telephone")
        checker.equal(org.get("knowsLanguage"), [lang for lang in LANGS], f"{info.rel}: knowsLanguage includes pt-BR not pt")
        checker.check("sameAs" not in org, f"{info.rel}: no unverified sameAs")
        checker.equal(
            [(c.get("name"), c.get("identifier")) for c in org.get("areaServed", [])],
            [(c["name"], c["code"]) for c in coverage],
            f"{info.rel}: areaServed matches company.yml",
        )
        checker.equal(website.get("@id"), website_id, f"{info.rel}: WebSite @id")
        checker.equal(website.get("url"), home_url, f"{info.rel}: WebSite url")
        checker.equal((org.get("contactPoint") or {}).get("availableLanguage"), LANGS, f"{info.rel}: contactPoint availableLanguage")
        checker.equal((org.get("address") or {}).get("streetAddress"), brand["address"]["street"], f"{info.rel}: streetAddress")
        checker.equal((org.get("address") or {}).get("addressLocality"), brand["address"]["locality"], f"{info.rel}: addressLocality")

        # Page node
        expected_page_url = f"{ORIGIN}{info.url}"
        checker.equal(page_node.get("@id"), f"{expected_page_url}#webpage", f"{info.rel}: page @id")
        checker.equal(page_node.get("url"), expected_page_url, f"{info.rel}: page url")
        checker.equal(page_node.get("inLanguage"), info.lang, f"{info.rel}: page inLanguage")
        checker.equal((page_node.get("isPartOf") or {}).get("@id"), website_id, f"{info.rel}: page isPartOf WebSite")
        checker.equal(page_node.get("description"), info.description, f"{info.rel}: page description matches meta")
        expected_updated = dates_by_url.get(info.url)
        if expected_updated:
            checker.equal(page_node.get("dateModified"), expected_updated, f"{info.rel}: page dateModified matches content_dates")
        else:
            checker.check(False, f"{info.rel}: missing content_dates entry for {info.url}")

        path = info.url
        is_home = path in ("/", "/zh/", "/fr/", "/ru/", "/es/", "/pt-BR/", "/ar/")
        is_news_index = path.endswith("/news/")
        is_article = "/news/" in path and not is_news_index
        is_services = path.endswith("/services/")
        is_pricing = path.endswith("/pricing/")
        is_contact = path.endswith("/contact/")
        expected_type = "CollectionPage" if is_services else "ContactPage" if is_contact else "WebPage"
        page_types = page_node.get("@type") if isinstance(page_node.get("@type"), list) else [page_node.get("@type")]
        checker.equal(page_types, [expected_type], f"{info.rel}: page type")

        if is_home:
            checker.equal(len(breadcrumbs), 0, f"{info.rel}: home has no BreadcrumbList")
            checker.check("breadcrumb" not in page_node, f"{info.rel}: home page has no breadcrumb reference")
        else:
            checker.equal(len(breadcrumbs), 1, f"{info.rel}: one BreadcrumbList")
            if breadcrumbs:
                bc = breadcrumbs[0]
                checker.equal(bc.get("@id"), f"{expected_page_url}#breadcrumb", f"{info.rel}: breadcrumb @id")
                elements = bc.get("itemListElement", [])
                checker.equal(len(elements), 3 if is_article else 2, f"{info.rel}: breadcrumb item count")
                checker.equal([e.get("position") for e in elements], list(range(1, len(elements) + 1)), f"{info.rel}: breadcrumb positions")
                prefix = "" if info.lang == "en" else f"/{info.lang}"
                checker.equal(elements[0].get("item"), f"{ORIGIN}{prefix}/", f"{info.rel}: breadcrumb starts at language home")
                checker.equal(elements[-1].get("item"), expected_page_url, f"{info.rel}: breadcrumb ends at page URL")
                if is_article and len(elements) == 3:
                    checker.equal(elements[1].get("item"), f"{ORIGIN}{prefix}/news/", f"{info.rel}: article breadcrumb has news index")
                checker.equal((page_node.get("breadcrumb") or {}).get("@id"), f"{expected_page_url}#breadcrumb", f"{info.rel}: page breadcrumb reference")
                checker.equal(element_names(elements), [norm_ws(e.get("name", "")) for e in elements], f"{info.rel}: breadcrumb names non-empty")
        checker.equal((page_node.get("publisher") or {}).get("@id"), org_id, f"{info.rel}: page publisher references organization")

        # Services
        if is_services:
            checker.equal(len(item_lists), 1, f"{info.rel}: one service ItemList")
            checker.equal(len(articles), 0, f"{info.rel}: no Article on services page")
            if item_lists:
                il = item_lists[0]
                checker.equal(il.get("numberOfItems"), 8, f"{info.rel}: ItemList numberOfItems")
                checker.equal(il.get("@id"), f"{expected_page_url}#services", f"{info.rel}: ItemList @id")
                els = il.get("itemListElement", [])
                checker.equal(len(els), 8, f"{info.rel}: 8 service items")
                checker.equal((page_node.get("about") or {}).get("@id"), il.get("@id"), f"{info.rel}: page about service list")
                for idx, (el, svc) in enumerate(zip(els, services), start=1):
                    service = el.get("item", {})
                    prefix = "" if info.lang == "en" else f"/{info.lang}"
                    expected_service_url = f"{ORIGIN}{prefix}/services/#{svc['anchor']}"
                    localized_name = checker_i18n_name(info.lang, svc["key"])
                    checker.equal(el.get("position"), idx, f"{info.rel}: service {svc['key']} position")
                    checker.equal(service.get("@type"), "Service", f"{info.rel}: {svc['key']} is Service")
                    checker.equal(service.get("@id"), expected_service_url, f"{info.rel}: {svc['key']} service @id")
                    checker.equal(service.get("url"), expected_service_url, f"{info.rel}: {svc['key']} service url")
                    checker.equal(service.get("name"), localized_name, f"{info.rel}: {svc['key']} localized service name")
                    checker.equal(service.get("serviceType"), svc["service_type"], f"{info.rel}: {svc['key']} serviceType")
                    checker.check(bool(service.get("description")), f"{info.rel}: {svc['key']} service description")
                    checker.equal((service.get("provider") or {}).get("@id"), org_id, f"{info.rel}: {svc['key']} provider")
        else:
            checker.equal(len(item_lists), 0, f"{info.rel}: ItemList only on services pages")

        # Pricing
        if is_pricing:
            checker.equal(len(offer_catalogs), 1, f"{info.rel}: one OfferCatalog")
            if offer_catalogs:
                cat = offer_catalogs[0]
                checker.equal((page_node.get("mainEntity") or {}).get("@id"), cat.get("@id"), f"{info.rel}: pricing mainEntity is OfferCatalog")
                els = cat.get("itemListElement", [])
                checker.equal(len(els), 2, f"{info.rel}: exactly two offers")
                for el, expected_offer in zip(els, offers):
                    checker.equal(el.get("@type"), "Offer", f"{info.rel}: {expected_offer['id']} type")
                    checker.equal(el.get("price"), expected_offer["price"], f"{info.rel}: {expected_offer['id']} price")
                    checker.equal(el.get("priceCurrency"), company["pricing"]["currency"], f"{info.rel}: {expected_offer['id']} currency")
                    checker.equal(el.get("name"), expected_offer["localized_names"][info.lang], f"{info.rel}: {expected_offer['id']} localized name")
                    spec = el.get("priceSpecification") or {}
                    checker.equal(spec.get("@type"), "UnitPriceSpecification", f"{info.rel}: {expected_offer['id']} unit price type")
                    checker.equal(spec.get("price"), expected_offer["price"], f"{info.rel}: {expected_offer['id']} unit price")
                    checker.equal(spec.get("unitText"), company["pricing"]["unit"], f"{info.rel}: {expected_offer['id']} unitText")
                    checker.equal((el.get("seller") or {}).get("@id"), org_id, f"{info.rel}: {expected_offer['id']} seller")
        else:
            checker.equal(len(offer_catalogs), 0, f"{info.rel}: OfferCatalog only on pricing pages")

        # Articles
        if is_article:
            checker.equal(len(articles), 1, f"{info.rel}: one Article")
            if articles:
                article = articles[0]
                checker.equal(article.get("@id"), f"{expected_page_url}#article", f"{info.rel}: Article @id")
                expected_headline = breadcrumbs[0]["itemListElement"][-1].get("name") if breadcrumbs else page_node.get("name")
                checker.equal(article.get("headline"), expected_headline, f"{info.rel}: Article headline matches visible heading")
                checker.equal(article.get("inLanguage"), info.lang, f"{info.rel}: Article inLanguage")
                checker.equal((article.get("author") or {}).get("@id"), org_id, f"{info.rel}: Article author organization")
                checker.equal((article.get("publisher") or {}).get("@id"), org_id, f"{info.rel}: Article publisher organization")
                checker.equal((article.get("mainEntityOfPage") or {}).get("@id"), f"{expected_page_url}#webpage", f"{info.rel}: Article mainEntityOfPage")
                checker.equal(str(article.get("dateModified", ""))[:10], expected_updated, f"{info.rel}: Article dateModified matches content_dates")
                for date_key in ("datePublished", "dateModified"):
                    value = article.get(date_key)
                    try:
                        dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                        ok = bool(value)
                    except ValueError:
                        ok = False
                    checker.check(ok, f"{info.rel}: Article {date_key} is ISO-8601")
                checker.equal((page_node.get("mainEntity") or {}).get("@id"), article.get("@id"), f"{info.rel}: article page mainEntity")
        else:
            checker.equal(len(articles), 0, f"{info.rel}: Article only on news articles")
    checker.end()


def checker_i18n_name(lang: str, key: str) -> str:
    # Populated by check_machine_endpoints() through the module-level cache.
    return _I18N[lang]["services"][key]


_I18N: dict = {}


def element_names(elements: list[dict]) -> list[str]:
    return [norm_ws(str(e.get("name", ""))) for e in elements]


def check_machine_endpoints(
    checker: Checker,
    site: Path,
    pages: dict[str, PageInfo],
    company: dict,
    answers_doc: dict,
    dates: dict,
    content_index: dict,
) -> None:
    checker.start("machine endpoints")
    brand = company["brand"]
    coverage = company["coverage"]
    services = company["services"]
    offers = company["pricing"]["offers"]

    for rel in MACHINE_FILES:
        path = site / rel
        if not checker.check(path.is_file(), f"{rel} exists in build"):
            continue
        text = path.read_text(encoding="utf-8")
        checker.check(len(text) > 100, f"{rel} is non-empty")
        checker.check("{{" not in text and "{%" not in text, f"{rel} has no unrendered Liquid")
        checker.check("<script" not in text.lower() and "<!doctype" not in text.lower(), f"{rel} is not an HTML document")
        if rel.endswith(".json"):
            try:
                json.loads(text)
                checker.check(True, f"{rel} is valid JSON")
            except json.JSONDecodeError as exc:
                checker.check(False, f"{rel} is valid JSON ({exc})")

    # --- llms.txt -----------------------------------------------------------
    llms = (site / "llms.txt").read_text(encoding="utf-8") if (site / "llms.txt").is_file() else ""
    checker.check(llms.startswith("# BST Inspection"), "llms.txt starts with site title")
    positions = [llms.find(country["name"]) for country in coverage]
    checker.check(all(pos >= 0 for pos in positions) and positions == sorted(positions), "llms.txt lists 8 coverage countries in order")
    for svc in services:
        url = f"{ORIGIN}{svc['path']}"
        checker.check(url in llms and svc["name"] in llms, f"llms.txt lists {svc['name']} with anchor URL")
    for offer in offers:
        checker.check(f"USD {offer['price']} per man-day" in llms, f"llms.txt states USD {offer['price']} per man-day")
    for fact in (brand["email"], brand["phone_display"], brand["wechat"], brand["legal_name"]):
        checker.check(fact in llms, f"llms.txt includes {fact}")
    for key in ("response", "order_confirmation", "booking_lead_time", "draft_report", "final_report"):
        checker.check(company["timeline"][key] in llms, f"llms.txt includes timeline.{key}")
    for page_url in company["pages"].values():
        checker.check(page_url in llms, f"llms.txt links to {page_url}")
    for lang in company["languages"]:
        checker.check(f"({ORIGIN}{lang['path']})" in llms, f"llms.txt links to {lang['code']} home")
    for link in (
        f"{ORIGIN}/data/company.json",
        f"{ORIGIN}/data/answers.json",
        f"{ORIGIN}/data/content-index.json",
        f"{ORIGIN}/data/quote-request.txt",
    ):
        checker.check(link in llms, f"llms.txt links to {link}")
    llms_urls = set(re.findall(r"https://bstinspection\.com[^\s)\]]*", llms))
    for url in sorted(llms_urls):
        err = check_url(url, site, pages)
        checker.check(err is None, f"llms.txt URL {url}: {err}")
    checker.check("{{" not in llms and "{%" not in llms, "llms.txt has no unrendered Liquid")

    # --- company.json -------------------------------------------------------
    cj = json.loads((site / "data/company.json").read_text(encoding="utf-8")) if (site / "data/company.json").is_file() else {}
    checker.equal(cj.get("schema_version"), company.get("schema_version"), "company.json schema_version")
    checker.equal(cj.get("facts_updated"), company.get("facts_updated"), "company.json facts_updated")
    org = cj.get("organization") or {}
    checker.equal(org.get("@id"), f"{ORIGIN}/#organization", "company.json organization @id")
    checker.equal(org.get("name"), brand["name"], "company.json organization name")
    checker.equal(org.get("legal_name"), brand["legal_name"], "company.json legal_name")
    checker.equal(org.get("alternate_names"), brand["alternate_names"], "company.json alternate_names")
    checker.equal(org.get("url"), f"{ORIGIN}/", "company.json organization url")
    checker.equal(org.get("logo"), brand["logo"], "company.json logo")
    checker.equal(org.get("description"), brand["description"], "company.json description")
    contact = org.get("contact") or {}
    for key, expected in (
        ("person", brand["contact_person"]),
        ("email", brand["email"]),
        ("phone", brand["phone_display"]),
        ("phone_e164", brand["phone_e164"]),
        ("wechat", brand["wechat"]),
    ):
        checker.equal(contact.get(key), expected, f"company.json contact.{key}")
    for key in ("street", "locality", "region", "country", "full"):
        checker.equal((contact.get("address") or {}).get(key), brand["address"][key], f"company.json address.{key}")
    checker.equal(cj.get("coverage"), [{"code": c["code"], "name": c["name"]} for c in coverage], "company.json coverage matches company.yml")
    checker.equal(
        [(lang.get("code"), lang.get("name"), lang.get("url")) for lang in cj.get("languages", [])],
        [(lang["code"], lang["name"], f"{ORIGIN}{lang['path']}") for lang in company["languages"]],
        "company.json languages match company.yml",
    )
    pricing = cj.get("pricing") or {}
    for key in ("currency", "unit", "unit_definition", "expenses_note"):
        checker.equal(pricing.get(key), company["pricing"][key], f"company.json pricing.{key}")
    checker.equal(pricing.get("source"), f"{ORIGIN}{company['pages']['pricing']}", "company.json pricing source")
    checker.equal(
        [(o.get("id"), o.get("name"), o.get("price"), o.get("currency"), o.get("unit"), o.get("url")) for o in pricing.get("offers", [])],
        [
            (o["id"], o["name"], o["price"], company["pricing"]["currency"], company["pricing"]["unit"], f"{ORIGIN}{company['pages']['pricing']}")
            for o in offers
        ],
        "company.json offers match company.yml",
    )
    checker.equal(
        [(s.get("id"), s.get("anchor"), s.get("name"), s.get("service_type"), s.get("stage"), s.get("booking_window"), s.get("url")) for s in cj.get("services", [])],
        [(s["key"], s["anchor"], s["name"], s["service_type"], s["stage"], s["booking_window"], f"{ORIGIN}{s['path']}") for s in services],
        "company.json services match company.yml",
    )
    selector = cj.get("service_selector") or []
    checker.equal(len(selector), 8, "company.json service_selector has 8 entries")
    for idx, (entry, svc) in enumerate(zip(selector, services)):
        checker.equal(
            (entry.get("service_id"), entry.get("service"), entry.get("stage"), entry.get("booking_window"), entry.get("anchor"), entry.get("url")),
            (svc["key"], svc["name"], svc["stage"], svc["booking_window"], svc["anchor"], f"{ORIGIN}{svc['path']}"),
            f"company.json service_selector[{idx}] matches services",
        )
    for key in ("response", "order_confirmation", "booking_lead_time", "draft_report", "final_report"):
        checker.equal((cj.get("timeline") or {}).get(key), company["timeline"][key], f"company.json timeline.{key}")
    checker.equal((cj.get("timeline") or {}).get("source"), f"{ORIGIN}{company['pages']['order_procedure']}", "company.json timeline source")
    for key in ("availability", "how_to_request"):
        checker.equal((cj.get("report_policy") or {}).get(key), company["report_policy"][key], f"company.json report_policy.{key}")
    checker.equal((cj.get("report_policy") or {}).get("source"), f"{ORIGIN}{company['pages']['reference_reports']}", "company.json report_policy source")
    quote = cj.get("quote_request") or {}
    for key in ("email", "subject_hint", "fields", "documents"):
        checker.equal(quote.get(key), company["quote_request"][key], f"company.json quote_request.{key}")
    checker.equal(quote.get("order_page"), f"{ORIGIN}{company['pages']['order_procedure']}", "company.json quote_request.order_page")
    checker.equal(quote.get("template_url"), f"{ORIGIN}/data/quote-request.txt", "company.json quote_request.template_url")
    checker.equal(cj.get("pages"), {k: f"{ORIGIN}{v}" for k, v in company["pages"].items()}, "company.json pages match company.yml")
    checker.equal(
        cj.get("links"),
        {
            "llms_txt": f"{ORIGIN}/llms.txt",
            "answers": f"{ORIGIN}/data/answers.json",
            "content_index": f"{ORIGIN}/data/content-index.json",
            "quote_request_template": f"{ORIGIN}/data/quote-request.txt",
        },
        "company.json links",
    )

    # --- answers.json -------------------------------------------------------
    aj = json.loads((site / "data/answers.json").read_text(encoding="utf-8")) if (site / "data/answers.json").is_file() else {}
    source_answers = answers_doc.get("answers") or []
    out_answers = aj.get("answers") or []
    checker.equal(aj.get("schema_version"), company.get("schema_version"), "answers.json schema_version")
    checker.equal(aj.get("facts_updated"), company.get("facts_updated"), "answers.json facts_updated")
    checker.equal(len(out_answers), len(source_answers), "answers.json count matches answers.yml")
    for idx, (out, source) in enumerate(zip(out_answers, source_answers)):
        for key in ("id", "question", "answer", "source_url", "source_anchor"):
            checker.equal(out.get(key), source.get(key), f"answers.json[{idx}].{key} matches answers.yml")
        expected_source = source["source_url"] + (source.get("source_anchor") or "")
        checker.equal(out.get("source"), expected_source, f"answers.json[{idx}].source")
        err = check_url(expected_source, site, pages)
        checker.check(err is None, f"answers.json[{idx}] source URL: {err}")
    joined_answers = " ".join(a.get("answer", "") for a in out_answers)
    for fact in [c["name"] for c in coverage] + [brand["email"], brand["phone_display"], brand["wechat"], brand["legal_name"], "USD 198", "USD 258"]:
        checker.check(fact in joined_answers, f"answers.json covers fact {fact}")
    answer_prices = re.findall(r"USD\s+(\d[\d,]*)", joined_answers)
    checker.check(set(answer_prices) <= {"198", "258"}, f"answers.json states no unconfirmed USD price (found {sorted(set(answer_prices))})")

    # --- content-index dates --------------------------------------------------
    dates_by_url = dates.get("by_url") or {}
    for item in content_index.get("items", []):
        path = urllib.parse.urlsplit(item.get("url", "")).path
        checker.equal(item.get("updated"), dates_by_url.get(path), f"content-index {path}: updated matches content_dates.yml")
    checker.equal(set(dates_by_url), {urllib.parse.urlsplit(i.get("url", "")).path for i in content_index.get("items", [])}, "content_dates.yml covers exactly the content index URLs")

    # --- quote-request.txt ----------------------------------------------------
    txt = (site / "data/quote-request.txt").read_text(encoding="utf-8") if (site / "data/quote-request.txt").is_file() else ""
    for key in ("email", "subject_hint"):
        checker.check(company["quote_request"][key] in txt, f"quote-request.txt includes quote_request.{key}")
    for field_value in company["quote_request"]["fields"]:
        checker.check(field_value in txt, f"quote-request.txt lists inquiry field: {field_value}")
    for doc_value in company["quote_request"]["documents"]:
        checker.check(doc_value in txt, f"quote-request.txt lists document: {doc_value}")
    for fact in (brand["contact_person"], brand["phone_display"], brand["wechat"]):
        checker.check(fact in txt, f"quote-request.txt includes {fact}")
    for key in ("order_procedure", "pricing", "services", "contact"):
        checker.check(f"{ORIGIN}{company['pages'][key]}" in txt, f"quote-request.txt links to {key}")
    for url in sorted(set(re.findall(r"https://bstinspection\.com[^\s)\]]*", txt))):
        err = check_url(url.rstrip(".,"), site, pages)
        checker.check(err is None, f"quote-request.txt URL {url}: {err}")

    # --- company.json URLs resolve ---------------------------------------------
    company_urls = (
        [org.get("url", ""), org.get("logo", "")]
        + list((cj.get("pages") or {}).values())
        + list((cj.get("links") or {}).values())
        + [s.get("url", "") for s in cj.get("services", [])]
        + [s.get("url", "") for s in selector]
        + [o.get("url", "") for o in (pricing.get("offers") or [])]
    )
    for url in company_urls:
        err = check_url(url, site, pages)
        checker.check(err is None, f"company.json URL {url}: {err}")
    checker.end()


def check_site_facts(checker: Checker, site: Path, pages: dict[str, PageInfo], company: dict, answers_doc: dict, i18n: dict) -> None:
    checker.start("visible facts across 7 languages")
    brand = company["brand"]
    services = company["services"]
    prefix_for = lambda lang: "" if lang == "en" else f"/{lang}"

    content_pages = [info for info in pages.values() if not info.is_404]
    for info in content_pages:
        checker.check(brand["email"] in info.visible_text, f"{info.rel}: visible email")
        checker.check(brand["phone_display"] in info.visible_text, f"{info.rel}: visible phone")
        checker.check(brand["wechat"] in info.visible_text, f"{info.rel}: visible WeChat id")
        hrefs = {value for tag, attr, value in info.refs if tag == "a" and attr == "href"}
        prefix = prefix_for(info.lang)
        for svc in services:
            expected_path = f"{prefix}/services/#{svc['anchor']}"
            checker.check(
                expected_path in hrefs or f"{ORIGIN}{expected_path}" in hrefs,
                f"{info.rel}: footer/header link to {expected_path}",
            )

    for lang in LANGS:
        prefix = prefix_for(lang)
        services_info = pages[f"{prefix.lstrip('/') + '/' if prefix else ''}services/index.html"]
        checker.equal(services_info.lang, lang, f"{lang}: services page language")
        for svc in services:
            checker.check(svc["anchor"] in services_info.ids, f"{lang}: services page has #{svc['anchor']} anchor")
            localized_name = i18n[lang]["services"][svc["key"]]
            checker.check(localized_name in services_info.visible_text, f"{lang}: {svc['key']} has localized visible name")

        about_rel = f"{prefix.lstrip('/') + '/' if prefix else ''}about/index.html"
        about = pages[about_rel]
        localized_countries = COVERAGE_LOCALIZED[lang]
        positions = [about.visible_text.find(name) for name in localized_countries]
        checker.check(all(pos >= 0 for pos in positions) and positions == sorted(positions), f"{lang}: about page lists 8 coverage countries in order")
        for name, pos in zip(localized_countries, positions):
            checker.check(pos >= 0, f"{lang}: about page mentions {name}")

        pricing_rel = f"{prefix.lstrip('/') + '/' if prefix else ''}pricing/index.html"
        pricing_text = pages[pricing_rel].visible_text
        for offer in company["pricing"]["offers"]:
            checker.check(str(offer["price"]) in pricing_text, f"{lang}: pricing page states {offer['price']}")
        usd_prices = set(re.findall(r"(?:USD|US\$|\$)\s*(\d[\d,]*)", pricing_text))
        checker.check(usd_prices <= {"198", "258"}, f"{lang}: pricing page has no extra USD prices (found {sorted(usd_prices)})")

        order_rel = f"{prefix.lstrip('/') + '/' if prefix else ''}order-procedure/index.html"
        order_text = pages[order_rel].visible_text
        checker.check("24" in order_text, f"{lang}: order page keeps 24-hour response")
        checker.check("3" in order_text, f"{lang}: order page keeps three-day lead time")
        order_links = [value for tag, attr, value in pages[order_rel].refs if tag == "a" and attr == "href"]
        checker.check(any(value.lower().startswith("mailto:jeffrey@bstinspection.com") for value in order_links), f"{lang}: order page offers email inquiry link")
        checker.check(not any("booking form" in urllib.parse.unquote(value).lower() or "bst%20booking" in value.lower() for value in order_links), f"{lang}: order page does not link to a booking form")

        # Booking-window numbers must stay inside each visible service section.
        raw = (site / services_info.rel).read_text(encoding="utf-8")
        anchor_positions = {}
        for anchor in ("fa", "sca", "ipc", "ipqc", "dupro", "fri", "ls", "ta"):
            marker = f'id="{anchor}"'
            pos = raw.find(marker)
            anchor_positions[anchor] = pos
            checker.check(pos >= 0, f"{lang}: services markdown anchor id={anchor} present")
        ordered = sorted(anchor_positions.items(), key=lambda item: item[1])
        for idx, (anchor, pos) in enumerate(ordered):
            if pos < 0:
                continue
            end = ordered[idx + 1][1] if idx + 1 < len(ordered) and ordered[idx + 1][1] > pos else len(raw)
            section = norm_ws(TAG_RE.sub(" ", SCRIPT_STYLE_RE.sub(" ", raw[pos:end])))
            for token in BOOKING_NUMBERS.get(anchor, []):
                checker.check(token in section, f"{lang}: #{anchor} section keeps booking window number {token}")

    # The answers.yml questions and machine facts should not disagree on the
    # core numbers either.
    joined_answers = " ".join(a.get("answer", "") for a in answers_doc.get("answers", []))
    checker.check("USD 198" in joined_answers and "USD 258" in joined_answers, "answers.yml carries the two published USD prices")
    checker.end()


def check_links_and_email_inquiry(checker: Checker, site: Path, source: Path, pages: dict[str, PageInfo]) -> None:
    checker.start("internal links and email inquiry")
    broken = []
    checked = 0
    for info in pages.values():
        base_url = f"{ORIGIN}{info.url}"
        for tag, attr, value in info.refs:
            if value.startswith(("mailto:", "tel:", "javascript:", "data:", "blob:")):
                continue
            err = check_url(value, site, pages, base_url)
            checked += 1
            if err is not None:
                broken.append(f"{info.rel} <{tag} {attr}>: {err}")
    checker.check(not broken, f"all internal href/src links and fragments resolve ({checked} checked, {len(broken)} broken)")
    section_errors_from(broken, checker)

    checker.check(not (site / "BST booking form.doc").exists(), "built site does not contain /BST booking form.doc")
    checker.check(not (source / "BST booking form.doc").exists(), "source does not contain docs/BST booking form.doc")
    stale = []
    for info in pages.values():
        raw = (site / info.rel).read_text(encoding="utf-8")
        if "BST booking form" in raw or "BST%20booking%20form" in raw:
            stale.append(info.rel)
    checker.check(not stale, f"no HTML page references the removed booking form ({len(stale)} found)")
    section_errors_from(stale, checker)

    for lang in LANGS:
        prefix = "" if lang == "en" else f"/{lang}"
        rel = f"{prefix.lstrip('/') + '/' if prefix else ''}order-procedure/index.html"
        info = pages.get(rel)
        if not checker.check(info is not None, f"{lang}: order-procedure page exists"):
            continue
        mailto = [value for tag, attr, value in info.refs if tag == "a" and attr == "href" and value.lower().startswith("mailto:jeffrey@bstinspection.com")]
        checker.check(bool(mailto), f"{lang}: order-procedure page guides visitors to email")
    checker.end()


def check_robots_and_http(
    checker: Checker,
    site: Path,
    source: Path,
    pages: dict[str, PageInfo],
    http_base: str | None,
) -> None:
    checker.start("robots.txt and crawler access")
    robots_path = site / "robots.txt"
    if checker.check(robots_path.is_file(), "built robots.txt exists"):
        robots = robots_path.read_text(encoding="utf-8")
        source_robots = (source / "robots.txt").read_text(encoding="utf-8") if (source / "robots.txt").is_file() else None
        checker.equal(robots, source_robots, "built robots.txt equals docs/robots.txt")
        checker.check("User-agent: *" in robots and "Allow: /" in robots, "robots.txt allows all crawlers")
        checker.check("Sitemap: https://bstinspection.com/sitemap.xml" in robots, "robots.txt declares the sitemap")
        disallow_lines = [line.strip() for line in robots.splitlines() if line.strip().lower().startswith("disallow:")]
        checker.check(all(line.split(":", 1)[1].strip() in ("", "/") for line in disallow_lines), "robots.txt has no blocking Disallow rules")

    if http_base:
        base = http_base.rstrip("/")
        uas = {
            "GPTBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2; +https://openai.com/gptbot)",
            "OAI-SearchBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot)",
            "PerplexityBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
            "ClaudeBot": "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)",
            "Google-Extended": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html; Google-Extended)",
            "Mozilla": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        }
        paths = [
            "/",
            "/zh/",
            "/services/",
            "/llms.txt",
            "/data/company.json",
            "/data/answers.json",
            "/data/content-index.json",
            "/data/quote-request.txt",
            "/order-procedure/",
            "/sitemap.xml",
            "/robots.txt",
        ]
        failures = []
        for ua_name, ua in uas.items():
            for path in paths:
                request = urllib.request.Request(base + path, headers={"User-Agent": ua})
                try:
                    with urllib.request.urlopen(request, timeout=15) as response:
                        status = response.status
                        response.read(64)
                except Exception as exc:  # noqa: BLE001 - report any request failure
                    status = getattr(exc, "code", None)
                    if status is None:
                        failures.append(f"{ua_name} {path}: {exc}")
                        continue
                if status != 200:
                    failures.append(f"{ua_name} {path}: HTTP {status}")
        checker.check(not failures, f"representative crawler UAs receive HTTP 200 ({len(uas) * len(paths)} requests)")
        section_errors_from(failures, checker)
    checker.end()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("site", nargs="?", type=Path, help="built site directory (default: docs/_site)")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Jekyll source directory (default: docs)")
    parser.add_argument("--baseline", type=Path, help="previous build directory for visible-UI invariance checks")
    parser.add_argument("--http-base", help="optional base URL of a locally served build for crawler-UA checks")
    args = parser.parse_args(argv)

    site = (args.site or (DEFAULT_SOURCE / "_site")).resolve()
    source = args.source.resolve()
    if not site.is_dir():
        print(f"error: built site directory not found: {site}", file=sys.stderr)
        print("Build it first (e.g. bundle exec jekyll build --source docs --destination docs/_site).", file=sys.stderr)
        return 2
    if not (source / "_data" / "company.yml").is_file():
        print(f"error: source data not found under {source}", file=sys.stderr)
        return 2

    company = load_yaml(source / "_data" / "company.yml")
    answers_doc = load_yaml(source / "_data" / "answers.yml")
    dates = load_yaml(source / "_data" / "content_dates.yml")
    i18n = load_yaml(source / "_data" / "i18n.yml")
    _I18N.clear()
    _I18N.update(i18n)
    pages = load_pages(site)

    checker = Checker()
    # Source data is rechecked inside main so warnings are part of the summary.
    checker.start("source data")
    checker.check(len(company.get("services") or []) == 8, "company.yml lists 8 services")
    checker.check(len(company.get("coverage") or []) == 8, "company.yml lists 8 coverage countries")
    checker.check(len(company.get("pricing", {}).get("offers") or []) == 2, "company.yml lists 2 offers")
    checker.check(len(answers_doc.get("answers") or []) >= 10, "answers.yml has at least 10 answers")
    checker.check(len((dates.get("by_url") or {})) == 140, "content_dates.yml has 140 dates")
    for lang in LANGS:
        checker.check(lang in i18n, f"i18n.yml contains {lang}")
    checker.end()

    _, content_index = check_sitemap_and_inventory(checker, site, pages)
    if args.baseline:
        check_ui_invariance(checker, site, args.baseline.resolve(), pages)
    check_jsonld(checker, site, pages, company, dates)
    check_machine_endpoints(checker, site, pages, company, answers_doc, dates, content_index)
    check_site_facts(checker, site, pages, company, answers_doc, i18n)
    check_links_and_email_inquiry(checker, site, source, pages)
    check_robots_and_http(checker, site, source, pages, args.http_base)

    print(f"Site:     {site}")
    print(f"Source:   {source}")
    if args.baseline:
        print(f"Baseline: {args.baseline.resolve()}")
    if args.http_base:
        print(f"HTTP:     {args.http_base}")
    print()
    for title, count, errors in checker.sections:
        status = "PASS" if errors == 0 else f"FAIL ({errors})"
        print(f"[{status:9}] {title} ({count} checks)")
    print()
    if checker.errors:
        print(f"FAILED: {len(checker.errors)} issue(s)")
        for error in checker.errors[:80]:
            print(f"  - {error}")
        if len(checker.errors) > 80:
            print(f"  ... and {len(checker.errors) - 80} more")
        return 1
    print(f"PASSED: {checker.count} checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())