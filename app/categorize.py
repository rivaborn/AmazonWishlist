"""Sort a BookBub deal into ONE broad category for the BookBub Deals tab.

Two stages, deliberately split across two places:

1. :func:`classify_from_amazon` -- pure keyword rules over the categories read
   off the book's Amazon page (``amazon_price.extract_page_meta_html``'s
   ``categories``: the Best Sellers Rank entries first, in rank order, then the
   breadcrumb). Runs inside the verify pass, i.e. inside the ``wlvpn`` network
   namespace, where nothing on the LAN is reachable -- so it must need no
   network.
2. :func:`classify_llm` -- the optional local-LLM fallback for a deal the
   rules could not place. Runs on the HOST afterwards
   (``scripts/classify_deals.py``, step 3 of ``scripts/bookbub_daily.py``),
   because the LLM gateway is a LAN service. Off unless ``LLM_MODEL`` is set;
   any failure returns None and never raises.

The vocabulary is fixed (:data:`CATEGORIES`) so the tab's filter dropdown stays
short and consistent; an undecided deal is stored as NULL and shown as
:data:`UNCATEGORIZED`.

Separately from the genre, :data:`UNLIKELY` is an ADDITIONAL tag for a book
the user is unlikely to want (:data:`UNLIKELY_RULES` -- billionaire
protagonists, mafia, box sets/collections). A billionaire romance stays
Romance and is also Unlikely. The tag is never stored: :func:`unlikely_reason`
is pure regex over what the deal row already holds (title, description, Amazon
categories), so the BookBub tab computes it at read time -- an edit to the
rules applies on the next page load, on the mirror too, with no reclassify.
"""
from __future__ import annotations

import logging
import re

import httpx

from .config import LLM_BASE_URL, LLM_TIMEOUT
from .deals_db import UNCATEGORIZED

__all__ = [
    "CATEGORIES",
    "UNCATEGORIZED",
    "UNLIKELY",
    "UNLIKELY_RULES",
    "unlikely_reason",
    "classify_from_amazon",
    "classify_llm",
    "classify",
    "split_categories",
    "join_categories",
]

log = logging.getLogger("categorize")

CATEGORIES: tuple[str, ...] = (
    "Romance",
    "Mystery & Thriller",
    "Science Fiction",
    "Fantasy",
    "Horror",
    "Historical Fiction",
    "Literary & General Fiction",
    "Biography & Memoir",
    "History",
    "Science & Nature",
    "Self-Help & Health",
    "Business & Money",
    "Religion & Spirituality",
    "Cookbooks",
    "Children & Teen",
    "Other Nonfiction",
)

# Not a genre but an additional tag on top of one (see UNLIKELY_RULES). Also
# the BookBub tab's filter value for "every Unlikely-tagged deal".
UNLIKELY = "Unlikely"

# ---------------------------------------------------------------------------
# "Unlikely" criteria -- ADD NEW CRITERIA HERE.
#
# A book meeting ANY rule is tagged Unlikely IN ADDITION to its genre. Each
# rule is (reason, field, pattern):
#   field "title" -- the deal title only;
#   field "text"  -- title + description + the stored Amazon category list.
# Patterns are case-insensitive regexes; the reason is shown as the tag's
# hover text. Nothing is stored, so an edit takes effect on the next load of
# the BookBub tab -- no reclassify, no Amazon traffic.
# ---------------------------------------------------------------------------
_NUM = r"(?:two|three|four|five|six|seven|eight|nine|ten|twelve|\d+)"
UNLIKELY_RULES: tuple[tuple[str, str, re.Pattern], ...] = tuple(
    (reason, field, re.compile(p, re.IGNORECASE))
    for reason, field, p in (
        # 1) A protagonist is a billionaire.
        ("billionaire", "text", r"\bbillionaires?\b"),
        # 2) Mafia related (incl. the Russian/Italian mob variants).
        ("mafia", "text",
         r"\bmafi(?:a|oso|osi)\b|\bmob (?:boss|bosses|family|families|prince|princess|king|wife)\b|"
         r"\bcosa nostra\b|\bbratva\b|\bcamorra\b|'?\bndrangheta\b"),
        # 3) Book collection: box sets, omnibuses, "Books 1-3", whole trilogies.
        ("collection", "title",
         r"\bbox(?:ed)?[- ]?sets?\b|\bomnibus\b|\bcollection\b|\bbundle\b|\bcomplete series\b|"
         r"\bbooks?\s*#?\d+\s*(?:-|–|—|to|through|thru|&|and)\s*#?\d+|"
         r"\b(?:duology|trilogy|quartet|quintet)\s*(?:\)|\]|:|$)"),
        ("collection", "text",
         r"\bthis (?:box(?:ed)?[- ]?set|bundle|collection|omnibus)\b|"
         rf"\b(?:includes|contains|featuring|collects)\b[^.]{{0,40}}\b{_NUM} (?:complete |full[- ]length |"
         r"bestselling |standalone |stand-alone |thrilling |gripping )*(?:novels|books|novellas)\b|"
         rf"\ball {_NUM} (?:books|novels|novellas)\b"),
    )
)

_SEP = " | "

# Ordered (pattern, category). The FIRST match wins, so the more specific
# phrase must sit above the generic word it contains: "historical romance" is
# Romance (not Historical Fiction), "historical fiction" is Historical Fiction
# (not History), "science fiction" is Science Fiction (not Science & Nature),
# "true crime" is nonfiction (not Mystery & Thriller).
_RULES: tuple[tuple[re.Pattern, str], ...] = tuple(
    (re.compile(p, re.IGNORECASE), c)
    for p, c in (
        (r"\b(children|juvenile|kids|teen|young adult|middle grade|picture book)", "Children & Teen"),
        (r"\btrue crime\b", "Other Nonfiction"),
        (r"\bromance|romantic|\blove stor", "Romance"),
        (r"\bscience fiction|sci-?fi\b|space opera|dystopia|cyberpunk|post-?apocalyptic|time travel|first contact|galactic empire|alien invasion|military sci", "Science Fiction"),
        (r"\bfantasy|\bsword (&|and) sorcery|dragons|\bmagic(al)? realism|paranormal|urban fantasy|\blitrpg", "Fantasy"),
        (r"\bhorror|\bghosts?\b|\bvampire|zombie|occult fiction", "Horror"),
        (r"\bmyster|thriller|suspense|\bcrime\b|crime fiction|detective|\bcozy|\bnoir\b|espionage|\bspy\b|police procedural|legal thriller|private investigator|amateur sleuth|\bheist", "Mystery & Thriller"),
        (r"historical fiction|historical novel|\bfiction\b.*\bhistorical|\bhistorical\b.*\bfiction|world war (i|ii|1|2) (historical )?fiction|\bwar fiction|military fiction|\bsagas?\b|westerns?\b", "Historical Fiction"),
        (r"\bbiograph|\bmemoir|autobiograph|diaries|\bletters\b", "Biography & Memoir"),
        (r"\bcook(ing|book)|\brecipes?|\bfood\b|baking|\bwine\b|beverages", "Cookbooks"),
        (r"\bself-help|\bhealth|fitness|\bdiet\b|nutrition|psychology|personal (growth|transformation)|\bparenting|relationships|happiness|mindfulness|motivation|medicine|wellness", "Self-Help & Health"),
        (r"\bbusiness|\bmoney\b|finance|investing|economics|management|leadership|entrepreneur|marketing|careers?\b", "Business & Money"),
        (r"\breligio|spiritual|christian|bible|theology|buddhis|islam|juda|\bprayer|\bfaith\b|new age", "Religion & Spirituality"),
        (r"\bscience\b|\bnature\b|physics|biology|astronomy|mathematic|chemistry|ecology|evolution|environment|animals|earth sciences|technology", "Science & Nature"),
        (r"\bhistory\b|historical study|\bwars?\b|military|ancient civilizations", "History"),
        (r"\bpolitics|social sciences|sociology|essays|philosophy|\btravel\b|reference|education|\bcrafts?\b|hobbies|\bhome\b|\bgarden|\bsports?\b|\bhumor\b|\barts?\b|photography|\bmusic\b|nonfiction|non-fiction|\blaw\b|\bpets?\b", "Other Nonfiction"),
    )
)

# The last-resort general-fiction bucket, tried only after EVERY entry has
# failed the rules above: "Literature & Fiction" heads nearly every fiction
# breadcrumb, so matching it early would swallow the specific genre further
# down the same list.
_GENERAL_FICTION = re.compile(
    r"literature (&|and) fiction|literary fiction|contemporary fiction|women'?s fiction|"
    r"general fiction|family (life )?fiction|coming of age|\bfiction\b|short stories|"
    r"\bclassics?\b|humorous fiction|book club",
    re.IGNORECASE,
)

# Nodes too generic to say anything about the book.
_GENERIC = re.compile(
    r"^(kindle store|kindle e-?books|books|kindle short reads|"
    r"kindle unlimited|prime reading|literature (&|and) fiction|"
    r"teen (&|and) young adult|nonfiction|foreign languages|kindle singles)$",
    re.IGNORECASE,
)


def split_categories(text: str | None) -> list[str]:
    """The stored ``deal.amazon_categories`` text back into a list."""
    return [c.strip() for c in (text or "").split(_SEP.strip()) if c.strip()]


def join_categories(categories: list[str]) -> str | None:
    """A category list as stored in ``deal.amazon_categories`` (None when empty)."""
    cats = [c.strip() for c in categories if c and c.strip()]
    return _SEP.join(cats) if cats else None


def _rule_match(text: str) -> str | None:
    for pattern, category in _RULES:
        if pattern.search(text):
            return category
    return None


def unlikely_reason(title: str | None, description: str | None,
                    amazon_categories: str | list[str] | None) -> str | None:
    """The reason (``"billionaire"`` / ``"mafia"`` / ``"collection"`` ...) the
    first matching :data:`UNLIKELY_RULES` entry gives, or None. Pure, no network."""
    if isinstance(amazon_categories, list):
        amazon_categories = join_categories(amazon_categories)
    title = title or ""
    text = "\n".join(x for x in (title, description, amazon_categories) if x)
    for reason, field, pattern in UNLIKELY_RULES:
        if pattern.search(title if field == "title" else text):
            return reason
    return None


def classify_from_amazon(categories: list[str] | None) -> str | None:
    """The one category the Amazon category list points to, or None.

    ``categories`` is ordered most-specific-first (Best Sellers Rank entries in
    rank order, then the breadcrumb leaf-first), so the first entry any rule
    matches wins. A breadcrumb node like ``"Science Fiction & Fantasy"`` names
    two genres; the more specific node beside it usually settles it, and when it
    does not, the rule order (Science Fiction above Fantasy) does. Generic
    nodes are skipped; the general-fiction bucket is the last resort.
    """
    cats = [c.strip() for c in (categories or []) if c and c.strip()]
    for cat in cats:
        if _GENERIC.match(cat):
            continue
        hit = _rule_match(cat)
        if hit:
            return hit
    for cat in cats:
        if _GENERAL_FICTION.search(cat):
            return "Literary & General Fiction"
    return None


_LLM_SYSTEM_PROMPT = (
    "You sort books into categories. Choose the single most likely category "
    "for the book from exactly this list: {choices}. Reply with only the "
    "category name, copied exactly from the list."
)


def _canonical(answer: str | None) -> str | None:
    """An LLM answer mapped onto :data:`CATEGORIES` (exact, case-insensitive,
    surrounding quotes/punctuation tolerated), else None."""
    a = (answer or "").strip().strip("\"'`.*").strip()
    for c in CATEGORIES:
        if a.lower() == c.lower():
            return c
    return None


def classify_llm(title: str | None, author: str | None, description: str | None,
                 amazon_categories: str | None, model: str | None) -> str | None:
    """Ask the local OpenAI-compatible gateway for the category, or None.

    Off when ``model`` is empty. Accepts only an answer that is exactly one of
    :data:`CATEGORIES`. Never raises -- a gateway failure (including the
    gateway being unreachable) is logged and returns None, which leaves the
    deal undecided for the next run.
    """
    if not model:
        return None
    parts = [f"Title: {title or ''}", f"Author: {author or ''}"]
    if amazon_categories:
        parts.append(f"Amazon categories: {amazon_categories}")
    if description:
        parts.append(f"Description: {description[:2000]}")
    payload = {
        "model": model,
        "messages": [
            {"role": "system",
             "content": _LLM_SYSTEM_PROMPT.format(choices=", ".join(CATEGORIES))},
            {"role": "user", "content": "\n".join(parts)},
        ],
        "temperature": 0,
    }
    base = LLM_BASE_URL.rstrip("/")
    # Tolerate both ".../v1" and ".../v1/" (mirrors app.amazon_price._llm_price).
    endpoint = f"{base}/chat/completions" if base.endswith("/v1") else f"{base}/v1/chat/completions"
    try:
        with httpx.Client(timeout=LLM_TIMEOUT) as client:
            resp = client.post(endpoint, json=payload)
            resp.raise_for_status()
            answer = resp.json()["choices"][0]["message"]["content"]
    except Exception as exc:
        log.warning("LLM category fallback failed: %s", exc)
        return None
    cat = _canonical(answer)
    if cat is None:
        log.info("LLM category answer %r is not in the category list; ignored", answer)
    return cat


def classify(title: str | None, author: str | None, description: str | None,
             amazon_categories: str | None, model: str | None = None) -> tuple[str | None, str]:
    """Rules first, then the LLM. Returns ``(category_or_None, source)`` where
    source is ``"rules"`` | ``"llm"`` | ``"none"``."""
    cat = classify_from_amazon(split_categories(amazon_categories))
    if cat:
        return cat, "rules"
    cat = classify_llm(title, author, description, amazon_categories, model)
    if cat:
        return cat, "llm"
    return None, "none"
