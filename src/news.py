"""Press coverage of Aurora Rocketry, for the case-study page.

Two sources, merged and deduplicated:

* ``pinned``: article URLs listed in content.toml. Title, photo, outlet and date are read from
  the page's own Open Graph tags, so only the URL has to be typed.
* discovery: the Bing News and Google News RSS search for the team's name. Bing links carry the
  real article URL (and a thumbnail). Google's are redirects; the old ones encode the article's
  URL and are decoded, the new ones stay opaque (no photo). Bing matches "aurora" and "rocketry"
  on their own (NASA's auroral rockets, for example), so its results must literally mention the
  team's name in the title or snippet. Google honours the quoted phrase in the article's full
  text, which is how it finds pieces whose headline never names the team ("Il razzo Fred vola"),
  but its feed has no snippet, so its results are trusted instead.

Every network step is best effort: a source being down must not break the portfolio, it just
leaves the section smaller (or hidden, when nothing at all came back).
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import re
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote_plus, urljoin, urlsplit, urlunsplit

import requests

log = logging.getLogger(__name__)

HEADERS = {
    "User-Agent": "aleemont-portfolio-build/1.0 (+https://aleemont.dev)",
    "Accept": "text/html,application/xhtml+xml,application/rss+xml,application/xml;q=0.9,*/*;q=0.8",
}
MAX_PAGE_BYTES = 600_000  # the Open Graph tags are in <head>; no need to download a whole article
TRACKING = re.compile(r"^(utm_.*|fbclid|gclid|mc_cid|mc_eid|ref|ref_src|cmpid|_ga)$", re.I)


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    source: str
    date: dt.date | None = None
    image: str | None = None


# --- URLs and text ---------------------------------------------------------------------------

def clean_url(url: str | None) -> str | None:
    """Only http(s) links, without fragments or tracking parameters."""
    if not url:
        return None
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return None
    query = "&".join(p for p in parts.query.split("&") if p and not TRACKING.match(p.split("=")[0]))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _https_image(url: str | None, base: str | None = None) -> str | None:
    if not url:
        return None
    url = urljoin(base, url.strip()) if base else url.strip()
    if url.startswith("http://"):  # Bing hands out http thumbnails; they exist on https too
        url = "https://" + url[len("http://"):]
    return url if url.startswith("https://") else None


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return re.sub(r"[^a-z0-9]+", " ", "".join(ch for ch in text if not unicodedata.combining(ch))).strip()


def _host(url: str) -> str:
    host = urlsplit(url).netloc.lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _same_story_key(article: Article) -> tuple[str, str]:
    parts = urlsplit(article.url)
    return (_host(article.url), parts.path.rstrip("/") + ("?" + parts.query if parts.query else ""))


def _text(html: str) -> str:
    class Strip(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []

        def handle_data(self, data):
            self.parts.append(data)

    stripper = Strip()
    stripper.feed(html)
    return " ".join(stripper.parts)


# --- RSS (Bing News, Google News) ------------------------------------------------------------

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _unwrap_bing(link: str) -> str:
    """Bing's ``apiclick.aspx?...&url=<real article>`` links point at the article in ``url``."""
    parts = urlsplit(link)
    if parts.netloc.lower().endswith("bing.com"):
        target = parse_qs(parts.query).get("url")
        if target:
            return target[0]
    return link


def _decode_google(link: str) -> str:
    """Old-style Google News links (``/rss/articles/CBMi...``) carry the article URL, base64 encoded.
    The newer opaque ones can't be read offline: they are returned unchanged."""
    parts = urlsplit(link)
    if parts.netloc.lower() != "news.google.com" or "/articles/" not in parts.path:
        return link
    token = parts.path.rsplit("/", 1)[-1]
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except ValueError:
        return link
    found = re.search(rb"https?://[\x21-\x7e]+", raw)
    return found.group(0).decode("ascii") if found else link


def parse_rss(xml: str, phrase: str, exclude: tuple[str, ...] = (), trust: bool = False) -> list[Article]:
    """Articles from a Bing/Google News RSS document that literally mention ``phrase``
    (unless the engine already matched it against the full text: ``trust``)."""
    wanted = _fold(phrase)
    root = ET.fromstring(xml)
    found = []
    for item in root.iter("item"):
        fields: dict[str, str] = {}
        for child in item:
            fields.setdefault(_local(child.tag), (child.text or "").strip())
        title, link = fields.get("title", ""), clean_url(_decode_google(_unwrap_bing(fields.get("link", ""))))
        if not title or not link or _host(link) in exclude:
            continue
        source = fields.get("source", "")
        if source and title.endswith(f" - {source}"):  # Google appends the outlet to the headline
            title = title[: -len(source) - 3].rstrip()
        if not trust and wanted not in _fold(f"{title} {_text(fields.get('description', ''))}"):
            continue
        date = None
        if fields.get("pubdate"):
            try:
                date = parsedate_to_datetime(fields["pubdate"]).date()
            except (TypeError, ValueError):
                pass
        found.append(Article(title=title, url=link, source=source or _host(link), date=date,
                             image=_https_image(fields.get("image"))))
    return found


# --- A page's own Open Graph tags ------------------------------------------------------------

class _Head(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title = ""
        self._in_title = False
        self.done = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key and attrs.get("content") and key not in self.meta:
                self.meta[key] = attrs["content"].strip()
        elif tag == "title":
            self._in_title = True
        elif tag == "body":
            self.done = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "head":
            self.done = True

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def parse_page(html: str, url: str) -> dict[str, object]:
    """Title, outlet, date and photo from a page's Open Graph tags (any that exist)."""
    head = _Head()
    try:
        head.feed(html)
    except Exception:  # malformed markup: use whatever was read
        pass
    meta = head.meta
    title = meta.get("og:title") or meta.get("twitter:title") or " ".join(head.title.split())
    site = meta.get("og:site_name", "")
    if site and title.endswith((f" - {site}", f" | {site}")):
        title = title[: -len(site) - 3].rstrip()
    date = None
    published = meta.get("article:published_time") or meta.get("og:updated_time") or meta.get("date")
    if published:
        try:
            date = dt.datetime.fromisoformat(published.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    return {
        "title": title or None,
        "source": site or None,
        "date": date,
        "image": _https_image(meta.get("og:image") or meta.get("twitter:image"), base=url),
    }


def _get(url: str, timeout: float) -> requests.Response:
    response = requests.get(url, timeout=timeout, headers=HEADERS, stream=True)
    response.raise_for_status()
    return response


def fetch_page(url: str, timeout: float = 15) -> dict[str, object]:
    try:
        response = _get(url, timeout)
        raw = b""
        try:
            for chunk in response.iter_content(65_536):
                raw += chunk
                if len(raw) >= MAX_PAGE_BYTES:
                    break
        finally:
            response.close()
        encoding = response.encoding if response.encoding and "charset" in response.headers.get("content-type", "") else None
        return parse_page(raw.decode(encoding or "utf-8", errors="replace"), response.url or url)
    except Exception as exc:
        log.warning("News page unavailable (%s): %s", url, exc)
        return {}


# --- Putting it together ---------------------------------------------------------------------

def _search_urls(query: str, markets: list[str]) -> list[tuple[str, bool]]:
    """(RSS url, trust the engine's matching) for each engine and market."""
    urls = []
    for market in markets:
        lang, _, region = market.partition("-")
        urls.append((f"https://www.bing.com/news/search?q={quote_plus(query)}&format=rss&setlang={lang}&cc={region}", False))
        urls.append((f"https://news.google.com/rss/search?q={quote_plus(query)}"
                     f"&hl={market}&gl={region}&ceid={region}:{lang}", True))
    return urls


def _is_google(article: Article) -> bool:
    return _host(article.url) == "news.google.com"


def more_url(cfg: dict, lang: str) -> str:
    """Google News search page for the team, in the market that matches ``lang`` (the first one otherwise)."""
    markets = cfg.get("markets", ["it-IT", "en-US"])
    market = next((m for m in markets if m.split("-")[0] == lang), markets[0])
    code, _, region = market.partition("-")
    return (f"https://news.google.com/search?q={quote_plus(cfg.get('query', cfg['phrase']))}"
            f"&hl={market}&gl={region}&ceid={region}:{code}")


def merge(groups: list[list[Article]], limit: int) -> list[Article]:
    """Newest first; the same article (by link, or by headline for the same story) appears once."""
    seen_links: set[tuple[str, str]] = set()
    seen_titles: set[str] = set()
    merged = []
    # On a tie prefer a direct link over Google's redirect, then the one with a photo.
    for article in sorted((a for group in groups for a in group),
                          key=lambda a: (a.date or dt.date.min, not _is_google(a), bool(a.image)), reverse=True):
        key, title = _same_story_key(article), _fold(article.title)
        if key in seen_links or title in seen_titles:
            continue
        seen_links.add(key)
        seen_titles.add(title)
        merged.append(article)
    return merged[:limit]


def _pinned(urls: list[str], timeout: float) -> list[Article]:
    articles = []
    for raw in urls:
        url = clean_url(raw)
        info = fetch_page(url, timeout) if url else {}
        if url and info.get("title"):
            articles.append(Article(title=str(info["title"]), url=url, source=str(info["source"] or _host(url)),
                                    date=info["date"], image=info["image"]))
        else:
            log.warning("Pinned news item skipped, no title found: %s", raw)
    return articles


def load(cfg: dict, cached: str | None = None, timeout: float = 15) -> list[Article]:
    """The articles to show. With ``cached`` (an RSS file) nothing touches the network."""
    phrase = cfg["phrase"]
    exclude = tuple(cfg.get("exclude_domains", []))
    limit = int(cfg.get("limit", 6))
    groups: list[list[Article]] = []

    if cached:
        try:
            with open(cached, encoding="utf-8") as f:
                return merge([parse_rss(f.read(), phrase, exclude)], limit)
        except Exception as exc:
            log.warning("News fixture unavailable: %s", exc)
            return []

    pinned = _pinned(cfg.get("pinned", []), timeout)
    groups.append(pinned)
    for url, trust in _search_urls(cfg.get("query", phrase), cfg.get("markets", ["it-IT", "en-US"])):
        try:
            groups.append(parse_rss(_get(url, timeout).text, phrase, exclude, trust))
        except Exception as exc:
            log.warning("News search unavailable (%s): %s", urlsplit(url).netloc, exc)

    articles = merge(groups, limit)
    # Prefer the article's own photo over the search engine's thumbnail, and fill in a missing date.
    # Pinned items were read already, and Google's redirect links can't be read at all.
    done = {a.url for a in pinned}
    enriched = []
    for article in articles:
        if article.url not in done and not _is_google(article):
            info = fetch_page(article.url, timeout)
            article = replace(article, image=info.get("image") or article.image,
                              date=article.date or info.get("date"))
        enriched.append(article)
    log.info("News: %d articles (%d with a photo)", len(enriched), sum(1 for a in enriched if a.image))
    return enriched


# --- A cache, so the site can rebuild often while the news refresh rarely ----------------------

def save(articles: list[Article], path: str) -> None:
    rows = [{"title": a.title, "url": a.url, "source": a.source,
             "date": a.date.isoformat() if a.date else None, "image": a.image} for a in articles]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)


def read(path: str) -> list[Article] | None:
    """The articles saved by ``save``, or None when there is no usable file."""
    try:
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        return [Article(title=r["title"], url=clean_url(r["url"]) or "", source=r["source"],
                        date=dt.date.fromisoformat(r["date"]) if r.get("date") else None,
                        image=_https_image(r.get("image")))
                for r in rows if clean_url(r.get("url"))]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def load_cached(cfg: dict, cache: str, timeout: float = 15) -> list[Article]:
    """``load``, but reuse ``cache`` when it exists; a fresh result is saved only if it isn't empty."""
    cached = read(cache)
    if cached:
        log.info("News: %d articles from %s", len(cached), cache)
        return cached
    articles = load(cfg, timeout=timeout)
    if articles:
        try:
            save(articles, cache)
        except OSError as exc:
            log.warning("News cache not written: %s", exc)
    return articles
