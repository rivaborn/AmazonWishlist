"""The Reddit tab: pull the amazon.com book links out of a Reddit post and list
the ones the user does not already own.

Flow for one post (`process_post`, run in a background thread):

1. **Gather text.** The post's JSON (`<post url>.json?raw_json=1`): the self
   text, the link target and every loaded comment body. Reddit refuses some
   clients outright (403/429), so the form also accepts the page pasted by hand;
   pasted text is used *instead of* a fetch when present.
2. **Extract links** (`extract_links`, pure). Every amazon.com product URL shape
   (`/dp/`, `/gp/product/`, `/gp/aw/d/`, `amzn.com/<ASIN>`), de-duplicated by
   ASIN in first-seen order, each with the text around it (the markdown link
   text, or the line). `amzn.to` / `a.co` short links are resolved by reading
   ONE redirect `Location` header, never by loading the Amazon page. Other
   Amazon storefronts (.co.uk, .ca, ...) are counted and skipped -- the
   ownership data is for amazon.com.
3. **Resolve title + author** per ASIN, cheapest source first: the wishlist
   `book` table, the BookBub `deal` table, an earlier Reddit row for the same
   ASIN, and only then the Amazon product page (httpx, jittered like the
   scraper). A recognised Amazon block page stops further Amazon requests for
   the rest of the run -- the remaining books fall back to the link text
   ("Title by Author") and are marked unverified, and "Refresh" retries them.

Ownership is deliberately NOT stored: `list_posts()` decides it on every page
load (wishlist `purchased` flag by ASIN, then the Grimmory title+author match
from `deals_db`), so a Grimmory refresh or a purchased tick shows up without
reprocessing anything.

The tables live in wishlist.db (`db.SCHEMA`) but are not part of the mirror
payload (`sync.export_catalog` names its tables explicitly); the tab is
primary-only because resolving titles sends requests to Amazon.
"""

from __future__ import annotations

import html as html_lib
import logging
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

import httpx
from selectolax.parser import HTMLParser

from . import config, deals_db
from .db import connect
from .scraper import HEADERS as AMAZON_HEADERS
from .scraper import _BLOCK_KIND_LABEL, _classify_block_page

log = logging.getLogger("reddit")


class RedditError(RuntimeError):
    """The post could not be fetched or read."""


def _now() -> str:
    from .services import _now as services_now  # one timestamp format app-wide

    return services_now()


# --------------------------------------------------------------------------- #
# Link extraction (pure)
# --------------------------------------------------------------------------- #
# Any http(s) URL, stopping at whitespace, quotes, angle brackets and the
# brackets/parens markdown wraps links in (Amazon product URLs never need them).
_URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]{}|\\^`]+", re.IGNORECASE)
# The same, for an amazon.com URL written without a scheme ("amazon.com/dp/...").
_BARE_AMAZON_RE = re.compile(
    r"(?<![\w./-])(?:www\.|smile\.|m\.)?amazon\.com/[^\s<>\"'()\[\]{}|\\^`]+", re.IGNORECASE)
# The ASIN inside an amazon.com product path. Case-insensitive because some
# writers lower-case links; the ASIN is upper-cased on the way out.
_ASIN_PATH_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|gp/product/glance|o/ASIN|exec/obidos/ASIN|"
    r"exec/obidos/tg/detail/-|product)/([A-Z0-9]{10})(?=[/?#&;]|$)",
    re.IGNORECASE,
)
_BARE_ASIN_RE = re.compile(r"^/([A-Z0-9]{10})(?=[/?#]|$)", re.IGNORECASE)
_SHORT_HOSTS = {"amzn.to", "a.co", "amzn.eu", "amzn.asia"}
# A markdown link: [text](url). The URL group stops at the closing paren.
_MD_LINK_RE = re.compile(r"\[([^\]]{1,300})\]\(\s*<?(https?://[^)\s>]+)>?[^)]*\)")
_TRAILING_JUNK = ".,;:!?*_~"
_MD_ESCAPE_RE = re.compile(r"\\([_*~`#&])")


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_amazon_com(host: str) -> bool:
    return host == "amazon.com" or host.endswith(".amazon.com")


def _is_other_amazon(host: str) -> bool:
    """Another Amazon storefront (amazon.co.uk, amazon.ca, amazon.de, ...)."""
    labels = host.split(".")
    return "amazon" in labels and not _is_amazon_com(host)


def asin_from_url(url: str) -> Optional[str]:
    """The ASIN of an amazon.com / amzn.com product URL, else None."""
    host = _host(url)
    path = urlsplit(url).path if host else ""
    if _is_amazon_com(host):
        m = _ASIN_PATH_RE.search(path)
        return m.group(1).upper() if m else None
    if host in ("amzn.com", "www.amzn.com"):
        m = _BARE_ASIN_RE.search(path)
        return m.group(1).upper() if m else None
    return None


@dataclass
class FoundLink:
    asin: Optional[str]          # None for a short link not resolved yet
    url: str
    context: str                 # link text, or the line the URL sat on
    short: bool = False


@dataclass
class Extraction:
    links: list = field(default_factory=list)   # FoundLink, unique by ASIN/short URL
    other_store: int = 0                        # amazon.co.uk etc. (skipped)
    unresolved: int = 0                         # short links that did not resolve


def _clean_url(url: str) -> str:
    url = html_lib.unescape(url).replace("\\", "")
    return url.rstrip(_TRAILING_JUNK)


def _strip_markdown(text: str) -> str:
    text = re.sub(r"[*_~`#>]+", " ", text)
    return re.sub(r"\s+", " ", text).strip(" -–—|:")


# Link texts (and leftover words) that name a store or a call to action rather
# than the book. A deal post's link row is often nothing but these:
# "(Amazon) (Apple) (B&N) (BAM) (Google) (Rakuten)".
_GENERIC_WORDS = {
    "amazon", "amazon.com", "amazon us", "us", "uk", "ca", "kindle", "kindle us",
    "kindle unlimited", "ku", "link", "links", "here", "buy", "buy now", "ebook",
    "kobo", "apple", "apple books", "ibooks", "b&n", "bn", "barnes & noble", "nook",
    "bam", "books a million", "google", "google play", "rakuten", "smashwords",
    "audible", "goodreads", "read reviews and buying options here",
}
_GENERIC_SPLIT_RE = re.compile(r"[()\[\]|,/]+|\s{2,}")


def _is_generic(text: str) -> bool:
    """True when ``text`` says nothing about the book: empty, a URL, or only
    store names and punctuation."""
    t = (text or "").strip()
    if not t or _URL_RE.match(t):
        return True
    for word in _GENERIC_SPLIT_RE.split(t.lower()):
        word = word.strip(" -–—:.")
        if word and word not in _GENERIC_WORDS and re.search(r"[a-z0-9]{2,}", word):
            return False
    return True


def _md_label(m) -> str:
    label = _strip_markdown(m.group(1))
    return "" if _is_generic(label) else label


def _contexts(text: str) -> dict:
    """URL -> human text around it.

    A line holding a single link (the "[Title](url) by Author - $1.99" row)
    gives the whole line with the link replaced by its text, since the author
    and price sit outside the brackets; a line with several links gives each its
    own link text. When that says nothing about the book -- the store-button
    row "(Amazon) (Apple) (B&N) ..." r/ebookdeals puts UNDER each
    "Title by Author on 1984-05-01" heading -- the nearest preceding line of
    real text is used instead.
    """
    out: dict = {}
    last_text = ""
    for line in text.splitlines():
        urls = list(dict.fromkeys(_clean_url(u) for u in _URL_RE.findall(line)))
        if not urls:
            plain = _strip_markdown(line)
            if not _is_generic(plain):
                last_text = plain[:300]
            continue
        labels = {_clean_url(m.group(2)): _md_label(m) for m in _MD_LINK_RE.finditer(line)}
        bare = _MD_LINK_RE.sub(lambda m: " " + _md_label(m) + " ", line)
        bare = _strip_markdown(_URL_RE.sub(" ", bare))
        if _is_generic(bare):
            bare = ""
        for u in urls:
            ctx = (bare if len(urls) == 1 else (labels.get(u) or bare)) or last_text
            if ctx:
                out.setdefault(u, ctx)
        if bare:
            last_text = bare[:300]
    return out


_BLOCK_TAGS = {"p", "li", "div", "td", "h1", "h2", "h3", "h4", "h5", "h6",
               "blockquote", "section", "article"}


def _node_text(node) -> str:
    return _strip_markdown(node.text(separator=" ") or "") if node is not None else ""


def _anchor_context(a) -> str:
    """Text describing the book an <a> points at: its own text, else its
    enclosing block's text, else the nearest earlier block with real text (the
    pasted-page form of the store-button row under a heading)."""
    label = _node_text(a)
    if not _is_generic(label):
        return label
    block = a.parent
    while block is not None and block.tag not in _BLOCK_TAGS:
        block = block.parent
    if block is None:
        return ""
    own = _node_text(block)
    if not _is_generic(own) and len(own) <= 300:
        return own
    prev = block.prev
    for _ in range(8):
        if prev is None:
            break
        if prev.tag not in ("-text", "-comment"):
            txt = _node_text(prev)
            if not _is_generic(txt):
                return txt[:300]
        prev = prev.prev
    return ""


def _html_anchors(text: str) -> tuple:
    """(href, context) pairs out of pasted HTML, plus the page's visible text."""
    pairs = []
    try:
        tree = HTMLParser(text)
    except Exception:
        return pairs, ""
    for a in tree.css("a[href]"):
        href = (a.attributes or {}).get("href") or ""
        if href.startswith("http"):
            pairs.append((_clean_url(href), _anchor_context(a)))
    root = tree.body or tree.root
    return pairs, (root.text(separator="\n") if root is not None else "")


def _candidate_urls(url: str) -> list:
    """The URL itself plus any URL embedded (percent-encoded) in it, so a link
    wrapped in a redirector (`out.reddit.com/...?url=https%3A...amazon.com`)
    still counts."""
    found = [url]
    decoded = unquote(url)
    if decoded != url:
        found += [_clean_url(u) for u in _URL_RE.findall(decoded[8:])]
    return found


def extract_links(text: str) -> Extraction:
    """Every Amazon link in ``text`` (markdown, plain text or pasted HTML),
    unique by ASIN (short links by URL), first occurrence first. Pure."""
    text = text or ""
    looks_html = bool(re.search(r"<a\s[^>]*href=", text, re.IGNORECASE))
    pairs: list = []
    if looks_html:
        # Anchors carry the context; the raw source is still scanned below so a
        # URL outside an <a> counts too, but markup lines give no context.
        anchors, visible = _html_anchors(text)
        pairs += anchors
        text = visible + "\n" + text
    text = html_lib.unescape(text)
    # Reddit's markdown escapes underscores (and friends) inside link targets
    # ("Some\_Title/dp/..."); the backslash would end the URL before its ASIN.
    text = _MD_ESCAPE_RE.sub(lambda m: m.group(1), text)
    ctx = {} if looks_html else _contexts(text)
    for u in _URL_RE.findall(text):
        u = _clean_url(u)
        pairs.append((u, ctx.get(u, "")))
    for u in _BARE_AMAZON_RE.findall(text):
        u = "https://" + _clean_url(u)
        pairs.append((u, ""))

    out = Extraction()
    seen: dict = {}
    other_seen: set = set()
    for raw, label in pairs:
        for url in _candidate_urls(raw):
            host = _host(url)
            if not host:
                continue
            asin = asin_from_url(url)
            if asin:
                key = asin
            elif host in _SHORT_HOSTS:
                key = "short:" + url
            else:
                if _is_other_amazon(host) and url not in other_seen:
                    other_seen.add(url)
                    out.other_store += 1
                continue
            label = (label or "")[:300]
            if key in seen:
                if label and not seen[key].context:
                    seen[key].context = label
                continue
            seen[key] = FoundLink(asin=asin, url=url, context=label,
                                  short=asin is None)
            out.links.append(seen[key])
    return out


# --------------------------------------------------------------------------- #
# Reddit fetch
# --------------------------------------------------------------------------- #
def _reddit_headers() -> dict:
    return {"User-Agent": config.REDDIT_USER_AGENT, "Accept": "application/json"}


def normalise_post_url(url: str) -> str:
    """Validate a Reddit post URL and return it without query/fragment.
    Raises ValueError for anything that is not a reddit.com / redd.it URL."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not (host == "reddit.com" or host.endswith(".reddit.com") or host == "redd.it"):
        raise ValueError("not a reddit.com link")
    path = parts.path.rstrip("/")
    if not path:
        raise ValueError("the link has no post path")
    return f"https://{host}{path}/"


def _json_url(post_url: str) -> str:
    parts = urlsplit(post_url)
    path = parts.path.rstrip("/")
    if (parts.hostname or "") == "redd.it":
        return f"https://www.reddit.com/comments{path}.json?raw_json=1&limit=500"
    return f"https://www.reddit.com{path}.json?raw_json=1&limit=500"


def _walk_comments(children, out: list) -> None:
    for child in children or ():
        if not isinstance(child, dict) or child.get("kind") != "t1":
            continue
        data = child.get("data") or {}
        if data.get("body"):
            out.append(data["body"])
        replies = data.get("replies")
        if isinstance(replies, dict):
            _walk_comments((replies.get("data") or {}).get("children"), out)


def parse_post_json(payload) -> tuple:
    """(title, [text, ...]) from a post's `.json` payload. Pure."""
    try:
        post = payload[0]["data"]["children"][0]["data"]
    except (KeyError, IndexError, TypeError):
        raise RedditError("Reddit's reply did not contain a post")
    texts = [post.get("selftext") or "", post.get("url_overridden_by_dest") or post.get("url") or ""]
    # A crosspost carries the original's body.
    for xp in post.get("crosspost_parent_list") or ():
        texts.append(xp.get("selftext") or "")
        texts.append(xp.get("url") or "")
    comments: list = []
    if len(payload) > 1:
        _walk_comments(((payload[1] or {}).get("data") or {}).get("children"), comments)
    return post.get("title") or "", texts + comments


def fetch_post(post_url: str, *, client: Optional[httpx.Client] = None) -> tuple:
    """GET the post's JSON; returns (title, text). Raises RedditError."""
    own = client is None
    client = client or httpx.Client(headers=_reddit_headers(), timeout=30,
                                    follow_redirects=True)
    try:
        target = post_url
        if "/s/" in urlsplit(post_url).path:
            # A share link ("/r/x/s/AbC123") only redirects to the real post.
            target = str(client.get(post_url).url)
        resp = client.get(_json_url(target))
    except httpx.HTTPError as e:
        raise RedditError(f"could not reach Reddit: {e}") from e
    finally:
        if own:
            client.close()
    if resp.status_code in (401, 403, 429):
        raise RedditError(
            f"Reddit refused the request (HTTP {resp.status_code}). Open the post "
            "in a browser, view the page source (Ctrl+U), copy all of it into the "
            "Page source box and add the post again.")
    if resp.status_code != 200:
        raise RedditError(f"Reddit returned HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError:
        raise RedditError("Reddit did not return JSON (a login or consent page?)")
    title, texts = parse_post_json(payload)
    return title, "\n\n".join(t for t in texts if t)


def pasted_title(text: str) -> Optional[str]:
    """The post title from a pasted page source's <title> ("Post : r/sub")."""
    m = re.search(r"<title[^>]*>(.*?)</title>", text or "", re.IGNORECASE | re.DOTALL)
    if not m:
        return None
    t = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()
    t = re.sub(r"\s*:\s*r/\w+\s*$", "", t)
    return t[:300] or None


def resolve_short_link(url: str, *, client: Optional[httpx.Client] = None) -> Optional[str]:
    """ASIN behind an amzn.to / a.co link, read from the redirect chain's
    `Location` headers. The final Amazon page is never requested."""
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": config.USER_AGENT},
                                    timeout=20, follow_redirects=False)
    try:
        current = url
        for _ in range(5):
            asin = asin_from_url(current)
            if asin:
                return asin
            if _host(current) not in _SHORT_HOSTS:
                return None
            resp = client.get(current)
            loc = resp.headers.get("location")
            if not loc:
                return None
            current = str(httpx.URL(current).join(loc))
        return asin_from_url(current)
    except httpx.HTTPError as e:
        log.warning("short link %s did not resolve: %s", url, e)
        return None
    finally:
        if own:
            client.close()


# --------------------------------------------------------------------------- #
# Title / author
# --------------------------------------------------------------------------- #
# "Title by Author", ending at a price, a dash/bracket, or the "on 1984-05-01"
# release date r/ebookdeals appends.
_BY_RE = re.compile(r"^(?P<title>.+?)\s+by\s+(?P<author>[^|()\[\]$]+?)"
                    r"(?:\s*(?:[-–—|(\[$]|\d+\.\d\d|\bon\s+\d{4}-\d\d-\d\d|"
                    r"\bfor\b|\bis\b|\bnow\b).*)?$",
                    re.IGNORECASE)


def guess_from_context(text: str) -> tuple:
    """(title, author) from link text like "Title by Author - $1.99"; author
    is None when there is no "by". Best effort, used only when nothing better
    is known."""
    text = (text or "").strip()
    if not text:
        return None, None
    m = _BY_RE.match(text)
    if m:
        title = m.group("title").strip(" -–—:,\"'")
        author = m.group("author").strip(" -–—:,.\"'")
        if title and author and len(author.split()) <= 6:
            return title, author
    title = re.split(r"\s+[-–—|]\s+|\s*\$\d", text)[0].strip(" -–—:,\"'")
    return (title or None), None


def parse_amazon_product(html: str) -> tuple:
    """(title, author) from an Amazon product page. Pure, never raises."""
    try:
        tree = HTMLParser(html or "")
    except Exception:
        return None, None
    title = None
    node = tree.css_first("#productTitle") or tree.css_first("#ebooksProductTitle")
    if node is not None:
        title = re.sub(r"\s+", " ", node.text() or "").strip() or None
    authors: list = []
    every: list = []
    for span in tree.css("#bylineInfo .author"):
        a = span.css_first("a")
        name = re.sub(r"\s+", " ", (a.text() if a is not None else "") or "").strip()
        if not name:
            continue
        role = (span.css_first(".contribution").text() if span.css_first(".contribution") else "")
        every.append(name)
        if not role or "author" in role.lower():
            authors.append(name)
    author = ", ".join(dict.fromkeys(authors or every)) or None
    if not title or not author:
        # "Amazon.com: <Title> eBook : <Author>: Kindle Store"
        t = tree.css_first("title")
        raw = re.sub(r"\s+", " ", t.text() if t is not None else "").strip()
        if raw.lower().startswith("amazon.com:"):
            parts = [p.strip() for p in raw[len("amazon.com:"):].split(" : ")]
            if len(parts) >= 2:
                title = title or re.sub(r"\s+(eBook|Kindle Edition)$", "", parts[0]).strip() or None
                author = author or parts[1].rsplit(":", 1)[0].strip() or None
    return title, author


def _known_metadata(asin: str) -> Optional[tuple]:
    """(title, author, source) from data the app already holds, else None."""
    with connect() as conn:
        r = conn.execute("SELECT title, author FROM book WHERE asin = ?", (asin,)).fetchone()
        if r and r["title"]:
            return r["title"], r["author"], "wishlist"
        r = conn.execute(
            "SELECT title, author FROM reddit_book WHERE asin = ? AND source = 'amazon' "
            "AND title IS NOT NULL ORDER BY rowid DESC LIMIT 1", (asin,)).fetchone()
        if r:
            return r["title"], r["author"], "amazon"
    if Path(config.DEALS_DB).exists():
        try:
            d = sqlite3.connect(f"file:{Path(config.DEALS_DB).as_posix()}?mode=ro", uri=True)
            try:
                r = d.execute(
                    "SELECT title, author FROM deal WHERE amazon_url LIKE ? "
                    "ORDER BY id DESC LIMIT 1", (f"%/dp/{asin}%",)).fetchone()
            finally:
                d.close()
            if r and r[0]:
                return r[0], r[1], "bookbub"
        except sqlite3.Error:
            pass
    return None


class AmazonBlocked(RuntimeError):
    pass


def fetch_amazon_metadata(asin: str, client: httpx.Client) -> tuple:
    """(title, author) from the product page. Raises AmazonBlocked on a
    recognised block page; returns (None, None) for any other miss."""
    url = f"https://www.amazon.com/dp/{asin}"
    try:
        resp = client.get(url)
    except httpx.HTTPError as e:
        log.warning("amazon %s: %s", asin, e)
        return None, None
    kind = _classify_block_page(resp.text)
    if kind is not None:
        raise AmazonBlocked(_BLOCK_KIND_LABEL[kind])
    if resp.status_code == 404:
        return None, None
    if resp.status_code != 200:
        if resp.status_code in (503, 429):
            raise AmazonBlocked(f"HTTP {resp.status_code}")
        return None, None
    return parse_amazon_product(resp.text)


# --------------------------------------------------------------------------- #
# Storage + processing
# --------------------------------------------------------------------------- #
_WORK_LOCK = threading.Lock()   # one post at a time: Amazon requests stay serial
_ACTIVE = ("queued", "fetching", "resolving")


def add_post(url: str, pasted: Optional[str] = None) -> int:
    """Insert (or re-queue) a post and return its id. Raises ValueError for a
    URL that is not a Reddit link."""
    url = normalise_post_url(url)
    pasted = (pasted or "").strip() or None
    with connect() as conn:
        row = conn.execute("SELECT id FROM reddit_post WHERE url = ?", (url,)).fetchone()
        if row:
            conn.execute(
                "UPDATE reddit_post SET status='queued', error=NULL, progress_done=0, "
                "progress_total=0, pasted_text=COALESCE(?, pasted_text) WHERE id=?",
                (pasted, row["id"]))
            return row["id"]
        cur = conn.execute(
            "INSERT INTO reddit_post (url, added_at, status, pasted_text) VALUES (?, ?, 'queued', ?)",
            (url, _now(), pasted))
        return cur.lastrowid


def requeue(post_id: int) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "UPDATE reddit_post SET status='queued', error=NULL, progress_done=0, "
            "progress_total=0 WHERE id=?", (post_id,))
        return cur.rowcount > 0


def delete_post(post_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM reddit_post WHERE id = ?", (post_id,))


def _set(post_id: int, **cols) -> None:
    keys = ", ".join(f"{k} = ?" for k in cols)
    with connect() as conn:
        conn.execute(f"UPDATE reddit_post SET {keys} WHERE id = ?", (*cols.values(), post_id))


def start(post_id: int) -> None:
    """Process the post in a daemon thread (serialised behind _WORK_LOCK)."""
    threading.Thread(target=process_post, args=(post_id,),
                     name=f"reddit-{post_id}", daemon=True).start()


def resume_pending() -> int:
    """Re-start posts a restart interrupted (startup, primary only)."""
    with connect() as conn:
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM reddit_post WHERE status IN ({','.join('?' * len(_ACTIVE))}) "
            "ORDER BY id", _ACTIVE)]
    for pid in ids:
        start(pid)
    return len(ids)


def process_post(post_id: int, *, fetch=fetch_post, resolve_short=resolve_short_link,
                 amazon=fetch_amazon_metadata, sleep=time.sleep) -> None:
    """Fetch, extract, resolve and store one post. Never raises: a failure is
    recorded on the row (and the previous book list is kept)."""
    with _WORK_LOCK:
        try:
            _process(post_id, fetch, resolve_short, amazon, sleep)
        except Exception as e:  # recorded, never propagated into a thread
            log.exception("reddit post %s failed", post_id)
            _set(post_id, status="error", error=str(e)[:500], checked_at=_now())


def _process(post_id, fetch, resolve_short, amazon, sleep) -> None:
    with connect() as conn:
        post = conn.execute("SELECT * FROM reddit_post WHERE id = ?", (post_id,)).fetchone()
    if post is None:
        return
    _set(post_id, status="fetching", error=None)
    title = post["title"]
    if post["pasted_text"]:
        text = post["pasted_text"]
        title = title or pasted_title(text)
    else:
        title, text = fetch(post["url"])
    found = extract_links(text)

    unresolved = 0
    links: list = []
    for link in found.links:
        if link.short:
            link.asin = resolve_short(link.url)
            if not link.asin:
                unresolved += 1
                continue
        links.append(link)
    # Two short links can land on the same book.
    uniq: dict = {}
    for link in links:
        if link.asin in uniq:
            if link.context and not uniq[link.asin].context:
                uniq[link.asin].context = link.context
        else:
            uniq[link.asin] = link
    links = list(uniq.values())

    if not links:
        # Never clobber good data: a post that yields nothing this time (deleted,
        # edited, a consent page) keeps whatever it listed before.
        _set(post_id, status="error", title=title or post["title"], checked_at=_now(),
             error="no amazon.com book links found in the post" + (
                 " -- paste the page SOURCE (Ctrl+U): text copied off the page "
                 "has lost its links" if post["pasted_text"] else ""),
             links_other=found.other_store, links_unresolved=unresolved)
        return

    _set(post_id, status="resolving", title=title or post["title"],
         progress_done=0, progress_total=len(links))
    rows = []
    blocked: Optional[str] = None
    fetched = 0
    client = httpx.Client(headers=AMAZON_HEADERS, timeout=config.REQUEST_TIMEOUT,
                          follow_redirects=True)
    try:
        for i, link in enumerate(links):
            t, a, source, note = None, None, None, None
            known = _known_metadata(link.asin)
            if known:
                t, a, source = known
            elif blocked is None:
                if fetched:
                    sleep(random.uniform(config.REQUEST_DELAY_MIN, config.REQUEST_DELAY_MAX))
                fetched += 1
                try:
                    t, a = amazon(link.asin, client)
                    source = "amazon" if t else None
                    if not t:
                        note = "Amazon page had no title"
                except AmazonBlocked as e:
                    blocked = str(e)
            if not t or not a:
                gt, ga = guess_from_context(link.context)
                t = t or gt
                if not a and ga:
                    a = ga
                    source = source or "link"
                source = source or ("link" if t else "none")
                if blocked and source in ("link", "none"):
                    note = f"Amazon blocked the lookup ({blocked}); refresh to retry"
            rows.append((post_id, link.asin, i, link.url, link.context or None,
                         t, a, source, note))
            _set(post_id, progress_done=i + 1)
    finally:
        client.close()

    with connect() as conn:
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM reddit_book WHERE post_id = ?", (post_id,))
            conn.executemany(
                "INSERT INTO reddit_book (post_id, asin, position, link_url, context, "
                "title, author, source, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            conn.execute(
                "UPDATE reddit_post SET status = ?, error = ?, checked_at = ?, "
                "links_other = ?, links_unresolved = ? WHERE id = ?",
                ("done", f"Amazon blocked the title lookups ({blocked}); "
                 "some books are unverified -- refresh later" if blocked else None,
                 _now(), found.other_store, unresolved, post_id))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# --------------------------------------------------------------------------- #
# Read side
# --------------------------------------------------------------------------- #
_GRIM_CACHE: dict = {"key": None, "index": None}
_GRIM_LOCK = threading.Lock()


def _grimmory_index() -> Optional[dict]:
    """The deals_db owned-match index over grimmory.db, cached by mtime; None
    when the catalog is missing (ownership is then "unknown", not "not owned")."""
    path = Path(config.GRIMMORY_DB)
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    with _GRIM_LOCK:
        if _GRIM_CACHE["key"] != key:
            g = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            try:
                rows = g.execute("SELECT title, author FROM book").fetchall()
            finally:
                g.close()
            _GRIM_CACHE.update(key=key, index=deals_db._build_owned_index(rows))
        return _GRIM_CACHE["index"]


_SERIES_WORD_RE = re.compile(r"^(?:book|volume|vol|part|no|number)\b", re.IGNORECASE)


def title_variants(title: str) -> list:
    """The title, plus its last colon segment with any leading series number
    dropped: a deal post writes "Star Trek: 16 The Final Reflection" where the
    library has "The Final Reflection". A bare "Book 1" segment is not a title
    and is skipped. The author must still match, so this cannot pair two
    unrelated books."""
    out = [title]
    if ":" in title:
        tail = re.sub(r"^\s*#?\d+\s+", "", title.rsplit(":", 1)[1]).strip()
        if len(tail.split()) >= 2 and not _SERIES_WORD_RE.match(tail):
            out.append(tail)
    return out


def ownership(asin: str, title: Optional[str], author: Optional[str],
              purchased: set, index: Optional[dict]) -> tuple:
    """(owned, reason): owned is True / False / None (cannot tell)."""
    if asin in purchased:
        return True, "marked purchased on a wishlist"
    if index is not None and title and author:
        # Amazon credits co-authors together ("J.G. Hertzler, Jeffrey Lang");
        # the library may file the book under the pair or under either one.
        names = [author] + [a.strip() for a in author.split(",") if a.strip()]
        if any(deals_db._is_owned(index, t, n) for t in title_variants(title) for n in names):
            return True, "in the Grimmory library"
    if index is None:
        return None, "Grimmory catalog unavailable"
    if not author:
        return None, "author unknown, so the library match could not run"
    return False, ""


def list_posts() -> list:
    """Every post, newest first, each with its books split into not-owned /
    unverified / owned. Ownership is decided here, at read time."""
    index = _grimmory_index()
    with connect() as conn:
        purchased = {r["asin"] for r in conn.execute("SELECT asin FROM book WHERE purchased = 1")}
        posts = [dict(r) for r in conn.execute("SELECT * FROM reddit_post ORDER BY id DESC")]
        books = [dict(r) for r in conn.execute(
            "SELECT * FROM reddit_book ORDER BY post_id, position")]
    by_post: dict = {}
    for b in books:
        b["amazon_url"] = f"https://www.amazon.com/dp/{b['asin']}"
        b["owned"], b["owned_reason"] = ownership(b["asin"], b["title"], b["author"],
                                                  purchased, index)
        by_post.setdefault(b["post_id"], []).append(b)
    for p in posts:
        bs = by_post.get(p["id"], [])
        p["not_owned"] = [b for b in bs if b["owned"] is False]
        p["unknown"] = [b for b in bs if b["owned"] is None]
        p["owned"] = [b for b in bs if b["owned"]]
        p["total"] = len(bs)
        p["active"] = p["status"] in _ACTIVE
        p.pop("pasted_text", None)
    return posts
