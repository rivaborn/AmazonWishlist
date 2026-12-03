"""End-to-end smoke test that exercises every page + the ingest + drop math
against a fake scraped payload (no network)."""
import os
import shutil
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

# Allow `python scripts/_smoke.py` from the repo root (the documented command):
# without this, sys.path[0] is `scripts/`, so `from app import ...` below fails
# with ModuleNotFoundError on a fresh checkout unless PYTHONPATH is set.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Use a throwaway DB
_tmp = Path(tempfile.mkdtemp(prefix="wishlist-smoke-"))
os.environ["WISHLIST_DB"] = str(_tmp / "test.db")
os.environ["WISHLIST_LOG"] = str(_tmp / "test.log")
# Throwaway progress file too, so the app's startup resume-check can't pick up a
# real interrupted run and kick off a live scrape during the test.
os.environ["WISHLIST_PROGRESS"] = str(_tmp / "progress.json")
# Mirror-mode state file. WISHLIST_PRIMARY_URL is deliberately left UNSET so the
# TestClient lifespan below can never fire a real HTTP sync at a live primary.
os.environ["WISHLIST_SYNC_STATE"] = str(_tmp / "sync_state.json")

from fastapi.testclient import TestClient

from app import config, db, sync
from app.db import connect, init_db
from app.main import app
from app.models import ScrapedItem
from app.services import (
    add_wishlist,
    all_books_by_price,
    deals,
    ingest_wishlist,
    list_wishlists,
    no_price_books,
    price_drop_history,
    purchased_books,
    set_book_purchased,
)


def _members(wishlist_id: int) -> int:
    with connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM wishlist_book WHERE wishlist_id = ?", (wishlist_id,)
        ).fetchone()[0]


@contextmanager
def _using(db_path):
    """Point the whole data layer at another SQLite file.

    `app/db.py` does `from .config import DB_PATH` and `connect()` reads that
    module global at call time, so this one patch redirects every query, every
    service and every route -- which is what lets a primary and a mirror live in
    one process with no network. Saves and restores, so nesting works.
    """
    prev = db.DB_PATH
    db.DB_PATH = db_path
    try:
        yield
    finally:
        db.DB_PATH = prev


def _snapshot_ids():
    with connect() as conn:
        return [r[0] for r in conn.execute("SELECT id FROM price_snapshot ORDER BY id")]


def _read_side():
    """Everything the pages render, as one comparable blob."""
    books, summary = all_books_by_price()
    return {
        "deals_prev": deals(0, 0, "prev"),
        "deals_list": deals(0, 0, "list"),
        "books": books,
        "summary": summary,
        "no_price": no_price_books(),
        "drops": price_drop_history(0, 0, "prev"),
        "purchased": purchased_books(),
        # stale_hours moves between two calls a millisecond apart, so compare
        # only the columns that actually come out of the database.
        "wishlists": [
            {k: v for k, v in w.items() if k not in ("stale_hours", "stale")}
            for w in list_wishlists()
        ],
    }


def _sync(primary_db, secondary_db, limit=None):
    """One full sync, service-level, no HTTP. Returns (snapshots_added, pages)."""
    with _using(primary_db):
        catalog = sync.export_catalog()
    with _using(secondary_db):
        applied = sync.apply_catalog(catalog)
        max_id = applied["max_snapshot_id"]
        since = sync.local_watermark()
        added = pages = 0
        while since < max_id:
            with _using(primary_db):
                page = sync.export_snapshots(since, max_id, limit)
            if not page["count"]:
                break
            added += sync.apply_snapshots(page)
            since = page["next_since_id"]
            pages += 1
            if not page["has_more"]:
                break
        sync.update_sync_state(
            last_success_at=sync._now(),
            synced_at_local=sync._now(),
            source_now=catalog["source_now"],
        )
    return added, pages


def _check_sync(wid):
    """Mirror mode: the primary's DB must round-trip into a second DB such that
    every page renders identically, and must do so idempotently, incrementally,
    and without ever letting a short payload clobber a good mirror."""
    primary_db = db.DB_PATH
    secondary_db = _tmp / "secondary.db"

    with _using(primary_db):
        set_book_purchased("B0FAKE0002", True)  # so /purchased is non-empty
        want = _read_side()
        want_ids = _snapshot_ids()

    with _using(secondary_db):
        init_db()
    added, pages = _sync(primary_db, secondary_db)
    assert added == len(want_ids), (added, len(want_ids))

    # 1. Every read helper agrees, and the ids line up so the watermark is valid.
    with _using(secondary_db):
        got = _read_side()
        assert _snapshot_ids() == want_ids, "snapshot ids must mirror exactly"
        assert sync.local_watermark() == max(want_ids)
    for k in want:
        assert got[k] == want[k], f"mirror differs on {k}"
    print(f"sync: mirrored {len(want_ids)} snapshots in {pages} page(s); all views match")

    # 2. Replaying the whole sync is a no-op -- INSERT OR IGNORE on explicit ids.
    again, _ = _sync(primary_db, secondary_db)
    assert again == 0, f"replay inserted {again} rows; sync is not idempotent"
    with _using(secondary_db):
        assert _read_side() == want, "replay changed the mirror"
    print("sync: replay is idempotent")

    # 3. Incremental: a new ingest on the primary arrives as a delta only.
    # Both books, or the ingest shrink guard refuses it before we get to test sync.
    day3 = [
        ScrapedItem(
            asin="B0FAKE0001",
            title="Fake Book One",
            author="A. Author",
            product_url="https://www.amazon.com/dp/B0FAKE0001",
            current_price_cents=199,
            list_price_cents=1499,
            availability="available",
        ),
        ScrapedItem(
            asin="B0FAKE0002",
            title="Fake Book Two",
            author=None,
            product_url="https://www.amazon.com/dp/B0FAKE0002",
            current_price_cents=None,
            list_price_cents=None,
            availability="kindle_unavailable",
        ),
    ]
    with _using(primary_db):
        before = len(_snapshot_ids())
        ingest_wishlist(wid, day3)
        after_ids = _snapshot_ids()
        new_rows = len(after_ids) - before
        want2 = _read_side()
    delta, _ = _sync(primary_db, secondary_db)
    assert delta == new_rows, f"delta carried {delta} rows, expected {new_rows}"
    with _using(secondary_db):
        assert _read_side() == want2, "mirror did not converge after an incremental sync"
        assert _snapshot_ids() == after_ids
    print(f"sync: incremental delta of {delta} row(s) converged")

    # 4. Paging: limit=1 must terminate and reach the same place.
    fresh = _tmp / "paged.db"
    with _using(fresh):
        init_db()
    paged, npages = _sync(primary_db, fresh, limit=1)
    assert npages == paged == len(after_ids), (npages, paged, len(after_ids))
    with _using(fresh):
        assert _read_side() == want2, "paged sync diverged"
    print(f"sync: converged over {npages} single-row pages")

    # 5. Torn sync -- catalog applied, snapshots truncated. Every page must still
    #    render (no FK errors), because a partial sync is a contiguous PREFIX.
    torn = _tmp / "torn.db"
    with _using(primary_db):
        catalog = sync.export_catalog()
        page1 = sync.export_snapshots(0, catalog["max_snapshot_id"], 1)
    with _using(torn):
        init_db()
        sync.apply_catalog(catalog)
        sync.apply_snapshots(page1)
        _read_side()  # must not raise
        assert sync.local_watermark() == page1["next_since_id"]
    rest, _ = _sync(primary_db, torn)
    with _using(torn):
        assert _read_side() == want2, "torn mirror did not converge on the next sync"
    print(f"sync: torn mirror renders, then converges (+{rest} rows)")

    # 6. Shrink guard: an empty catalog must be refused and change nothing.
    empty = dict(catalog, wishlists=[], wishlist_books=[])
    with _using(secondary_db):
        before_state = _read_side()
        try:
            sync.apply_catalog(empty)
        except sync.SyncRefused as e:
            print(f"sync: empty catalog refused ({str(e)[:60]}...)")
        else:
            raise AssertionError("empty catalog was applied - the mirror is clobberable")
        assert _read_side() == before_state, "refused catalog still mutated the mirror"
        # ...but a second, agreeing catalog confirms the shrink is real.
        sync.apply_catalog(empty)
        assert _read_side()["wishlists"] == [], "confirmed shrink was not applied"
    print("sync: a second agreeing catalog confirms the shrink")

    # 7. Source-regression tripwire: a primary whose ids went backwards.
    regressed = _tmp / "regressed.db"
    with _using(regressed):
        init_db()
    _sync(primary_db, regressed)
    with _using(regressed):
        try:
            sync.apply_catalog(dict(catalog, max_snapshot_id=0))
        except sync.SyncRefused:
            print("sync: a source whose max_snapshot_id went backwards is refused")
        else:
            raise AssertionError("a regressed source was accepted")

    # 8. The chokepoint: a mirror must never write its own snapshot, or explicit
    #    -id inserts and sqlite_sequence collide and silently lose rows.
    prev_role = config.ROLE
    config.ROLE = "secondary"
    try:
        with _using(secondary_db):
            try:
                ingest_wishlist(wid, day3)
            except Exception as e:
                assert type(e).__name__ == "MirrorReadOnly", e
                print("sync: ingest_wishlist refuses to run on a secondary")
            else:
                raise AssertionError("a secondary ingested its own snapshot")
    finally:
        config.ROLE = prev_role


def _check_hidden_books() -> None:
    """A hide is a property of the BOOK, not of the deal row it was clicked on.

    BookBub re-features the same book on later dates; every date is its own
    `deal` row (uq_deal_date_bub) and the nightly `deduplicate()` deletes the
    older ones. A per-row `hidden` flag was therefore erased every time a book
    came round again and the dismissed deal reappeared on the tab -- which is
    what `deals_db.hidden_book` (keyed by book identity) exists to stop.
    """
    from types import SimpleNamespace

    from app import deals_db, sync as sync_mod

    def _deal(bub, title, author, amazon):
        return SimpleNamespace(url=bub, title=title, author=author,
                               price="$1.99", original_price="$9.99",
                               amazon_url=amazon)

    db_path = _tmp / "deals.db"
    absent_grimmory = _tmp / "no-such-grimmory.db"  # -> owned flags NULL
    asin_url = "https://www.amazon.com/dp/B0DEAL0001?tag=t"
    kept_url = "https://www.amazon.com/dp/B0DEAL0002?tag=t"

    def _verify_all(conn):
        """Mark every unchecked row live, so it reaches the tab."""
        for (row_id,) in conn.execute(
            "SELECT id FROM deal WHERE deal_status IS NULL"
        ).fetchall():
            deals_db.mark_verified(conn, row_id, status=config.DEAL_STATUS_CURRENT,
                                   current_price="$1.99", at="2026-09-01T00:00:00")
        conn.commit()

    # ---- day 1: two live deals, one of them dismissed ----
    deals_db.store_deals(
        [_deal("https://www.bookbub.com/d/1", "Hidden Book", "A Writer", asin_url),
         _deal("https://www.bookbub.com/d/2", "Kept Book", "B Writer", kept_url)],
        "20260901", deals_path=db_path, grimmory_path=absent_grimmory)

    conn = deals_db.connect(db_path)
    try:
        deals_db.ensure_schema(conn)
        _verify_all(conn)
        rows = deals_db.current_deals(conn)
        assert len(rows) == 2, rows
        hidden_id = [r for r in rows if r["title"] == "Hidden Book"][0]["id"]
        assert deals_db.set_hidden(conn, hidden_id, True)
        conn.commit()
        assert [r["title"] for r in deals_db.current_deals(conn)] == ["Kept Book"]
        shown = {r["title"]: r["hidden"] for r in
                 deals_db.current_deals(conn, show_hidden=True)}
        assert shown == {"Hidden Book": 1, "Kept Book": 0}, shown
        # The nightly pass must not spend an Amazon read on a dismissed book.
        assert [r["title"] for r in deals_db.recheck_deals(conn)] == ["Kept Book"]
        print("deals: hide removes the book from the tab and from the recheck set")
    finally:
        conn.close()

    # ---- day 2: the same book is featured again, and dedup deletes the row
    #      that was hidden. The hide must survive both.
    deals_db.store_deals(
        [_deal("https://www.bookbub.com/d/9", "Hidden Book", "A Writer", asin_url)],
        "20260902", deals_path=db_path, grimmory_path=absent_grimmory)
    conn = deals_db.connect(db_path)
    try:
        deals_db.ensure_schema(conn)
        assert deals_db.deduplicate(conn) == 1  # the day-1 row is gone
        conn.commit()
        new_id = conn.execute(
            "SELECT id FROM deal WHERE title = 'Hidden Book'"
        ).fetchone()[0]
        assert new_id != hidden_id
        _verify_all(conn)
        titles = [r["title"] for r in deals_db.current_deals(conn)]
        assert titles == ["Kept Book"], titles
        assert [r["title"] for r in deals_db.recheck_deals(conn)] == ["Kept Book"]
        print("deals: the hide survives a re-feature on a new date + the dedup")

        # A later date whose amazon_url has no ASIN yet (an unresolved BookBub
        # intermediate link) is the same book by title+author, so it stays hidden.
        deals_db.store_deals(
            [_deal("https://www.bookbub.com/d/12", "Hidden Book", "A Writer",
                   "https://www.bookbub.com/redirect/12")],
            "20260903", deals_path=db_path, grimmory_path=absent_grimmory)
        _verify_all(conn)
        titles = [r["title"] for r in deals_db.current_deals(conn)]
        assert titles == ["Kept Book"], titles
        print("deals: the hide holds for a row whose amazon_url lost its ASIN")

        # Un-hiding from any one of its rows brings the book back everywhere.
        assert deals_db.set_hidden(conn, new_id, False)
        conn.commit()
        back = sorted(r["title"] for r in deals_db.current_deals(conn))
        assert back == ["Hidden Book", "Hidden Book", "Kept Book"], back
        assert deals_db.set_hidden(conn, new_id, True)
        conn.commit()
        print("deals: un-hide clears every row of the book, re-hide restores it")
    finally:
        conn.close()

    # ---- the legacy per-row flags migrate once, and only once ----
    legacy = _tmp / "deals-legacy.db"
    conn = deals_db.connect(legacy)
    try:
        deals_db.ensure_schema(conn)
        conn.execute(
            "INSERT INTO deal (date, title, author, bookbub_url, amazon_url, "
            "no_amazon_link, hidden, deal_status) VALUES "
            "('20260101', 'Old Hide', 'C Writer', 'https://b/1', ?, 0, 1, 'current')",
            (asin_url,),
        )
        conn.execute("DROP TABLE hidden_book")  # back to the pre-migration shape
        conn.commit()
        deals_db.ensure_schema(conn)
        assert deals_db.current_deals(conn) == [], "legacy hidden flag was not carried over"
        row_id = conn.execute("SELECT id FROM deal").fetchone()[0]
        assert deals_db.set_hidden(conn, row_id, False)
        conn.commit()
        deals_db.ensure_schema(conn)  # a later call must not re-hide it
        assert len(deals_db.current_deals(conn)) == 1
        print("deals: legacy deal.hidden flags migrate once, and un-hide sticks")
    finally:
        conn.close()

    # ---- the mirror gets the hides, not just the rows ----
    mirror_db = _tmp / "deals-mirror.db"
    prev_db, prev_covers = config.DEALS_DB, config.DEALS_COVERS_DIR
    config.DEALS_COVERS_DIR = _tmp / "covers"
    try:
        config.DEALS_DB = db_path
        payload = sync_mod.export_deals()
        assert payload["hidden_books"], "export dropped the hides"
        config.DEALS_DB = mirror_db
        applied = sync_mod.apply_deals(payload, config.DEALS_COVERS_DIR)
        assert applied["hidden_books"] == len(payload["hidden_books"]), applied
        conn = deals_db.connect(mirror_db)
        try:
            deals_db.ensure_schema(conn)
            titles = [r["title"] for r in deals_db.current_deals(conn)]
            assert titles == ["Kept Book"], titles
        finally:
            conn.close()
        # A payload from a peer that predates the table must not wipe ours.
        payload.pop("hidden_books")
        applied = sync_mod.apply_deals(payload, config.DEALS_COVERS_DIR)
        assert applied["hidden_books"] > 0, applied
        conn = deals_db.connect(mirror_db)
        try:
            assert [r["title"] for r in deals_db.current_deals(conn)] == ["Kept Book"]
        finally:
            conn.close()
        print("deals: hides mirror to the secondary; an older payload leaves them alone")
    finally:
        config.DEALS_DB, config.DEALS_COVERS_DIR = prev_db, prev_covers


def _check_categories() -> None:
    """BookBub deal categories: page capture -> rules -> store -> filter ->
    page -> mirror. No network (the LLM fallback is exercised only for its
    off/garbage paths)."""
    from types import SimpleNamespace

    from app import amazon_price, categorize, deals_db, sync as sync_mod

    # ---- capture: Best Sellers Rank first (rank order), then the breadcrumb leaf-first
    html = """
    <div id="wayfinding-breadcrumbs_feature_div"><ul>
      <li><a>Kindle Store</a></li><li><a>Kindle eBooks</a></li>
      <li><a>Romance</a></li><li><a>Historical</a></li></ul></div>
    <div id="detailBulletsWrapper_feature_div"><ul>
      <li><span class="a-text-bold">Print length :</span> 300 pages</li>
      <li><span class="a-list-item"><span class="a-text-bold">Best Sellers Rank:</span>
        #1,234 in Kindle Store (<a>See Top 100 in Kindle Store</a>)
        <ul class="zg_hrsr">
          <li><span class="a-list-item">#5 in <a>Regency Historical Romance</a></span></li>
          <li><span class="a-list-item">#12 in <a>Historical Romance (Kindle Store)</a></span></li>
        </ul></span></li>
      <li><span class="a-text-bold">Customer Reviews:</span> 4.5 out of 5 stars</li></ul></div>
    """
    cats = amazon_price.extract_page_meta_html(html)["categories"]
    assert cats == ["Regency Historical Romance", "Historical Romance",
                    "Historical", "Romance", "Kindle eBooks", "Kindle Store"], cats
    # The live markup: no "#" before the rank, and a "(Books)" store suffix.
    live = """<div id="detailBulletsWrapper_feature_div"><ul><li><span class="a-list-item">
      <span class="a-text-bold"> Best Sellers Rank: </span> 376,075 in Books (<a>See Top 100 in Books</a>)
      <ul class="a-unordered-list a-nostyle a-vertical zg_hrsr">
        <li><span class="a-list-item"> 2 in <a>Cultural Heritage Fiction</a></span></li>
        <li><span class="a-list-item"> 50 in <a>Psychological Fiction (Books)</a></span></li>
      </ul></span></li>
      <li><span class="a-list-item"><span class="a-text-bold"> Customer reviews: </span></span></li></ul></div>"""
    got = amazon_price.extract_page_meta_html(live)["categories"]
    assert got == ["Cultural Heritage Fiction", "Psychological Fiction"], got
    # Same text with the links stripped exercises the regex fallback.
    plain = live.replace('class="a-unordered-list a-nostyle a-vertical zg_hrsr"', "")
    got = amazon_price.extract_page_meta_html(plain)["categories"]
    assert got == ["Books", "Cultural Heritage Fiction", "Psychological Fiction"], got
    assert amazon_price.extract_page_meta_html("<html></html>")["categories"] == []

    # ---- rules: one category, specific phrase beats the generic word it contains
    cases = [
        (cats, "Romance"),
        (["Space Opera", "Science Fiction", "Science Fiction & Fantasy", "Kindle eBooks"],
         "Science Fiction"),
        (["Kindle Store", "Kindle eBooks"], None),
        (["Historical Fiction", "Literature & Fiction"], "Historical Fiction"),
        (["Military History"], "History"),
        (["True Crime"], "Other Nonfiction"),
        (["Cozy Mystery"], "Mystery & Thriller"),
        (["Biographies & Memoirs"], "Biography & Memoir"),
        (["Domestic Life", "Literature & Fiction"], "Literary & General Fiction"),
    ]
    for given, want in cases:
        got = categorize.classify_from_amazon(given)
        assert got == want, (given, got, want)
    assert all(c in categorize.CATEGORIES for _g, c in cases if c)
    # LLM off -> None, and a garbage answer never becomes a category.
    assert categorize.classify_llm("T", "A", "D", None, model=None) is None
    assert categorize._canonical(" science fiction. ") == "Science Fiction"
    assert categorize._canonical("Sci-fi, probably") is None
    print(f"categories: capture + {len(cases)} rule cases OK")

    # ---- "Unlikely": an additional tag, never a category of its own
    assert categorize.UNLIKELY not in categorize.CATEGORIES
    unlikely_cases = [
        (("Bought by the Billionaire", None, None), "billionaire"),
        (("Her Secret", "A ruthless billionaire CEO needs a fake fiancee.", None), "billionaire"),
        (("Blood Vows", None, "Mafia Romance | Romance"), "mafia"),
        (("Vows", "Heir to the Bratva throne, he takes what he wants.", None), "mafia"),
        (("The Mob Boss's Bride", None, None), "mafia"),
        (("The Hunger Games Trilogy", None, None), "collection"),
        (("Wolf Pack: Books 1-3", None, None), "collection"),
        (("Night Shift Box Set", None, None), "collection"),
        (("Night Shift", "This box set includes three full-length novels.", None), "collection"),
        (("Night", "Includes all three complete novels in the series!", None), "collection"),
        (("Mockingjay (The Hunger Games Trilogy Book 3)", None, None), None),
        (("The Hunger Games (Book 1)", "A girl volunteers in her sister's place.", None), None),
        (("Love Book", None, "Contemporary Romance | Romance"), None),
    ]
    for (title, desc, amz), want in unlikely_cases:
        got = categorize.unlikely_reason(title, desc, amz)
        assert got == want, (title, desc, amz, got, want)
    print(f"categories: {len(unlikely_cases)} Unlikely tag cases OK")

    # ---- store / filter / sort
    db_path = _tmp / "deals-cat.db"
    def _deal(n, title):
        return SimpleNamespace(url=f"https://www.bookbub.com/c/{n}", title=title,
                               author=f"Writer {n}", price="$1.99", original_price="$9.99",
                               amazon_url=f"https://www.amazon.com/dp/B0CAT0000{n}")
    deals_db.store_deals([_deal(1, "Love Book"), _deal(2, "Space Book"), _deal(3, "Odd Book")],
                         "20260901", deals_path=db_path,
                         grimmory_path=_tmp / "no-such-grimmory.db")
    conn = deals_db.connect(db_path)
    try:
        deals_db.ensure_schema(conn)
        ids = {t: i for i, t in conn.execute("SELECT id, title FROM deal")}
        for i in ids.values():
            deals_db.mark_verified(conn, i, status=config.DEAL_STATUS_CURRENT,
                                   current_price="$1.99", at="2026-09-01T00:00:00")
        deals_db.update_category(conn, ids["Love Book"], categorize.join_categories(cats),
                                 categorize.classify_from_amazon(cats))
        deals_db.update_category(conn, ids["Space Book"], "Space Opera", "Science Fiction")
        # Undecided capture: raw categories stored, category stays NULL.
        deals_db.update_category(conn, ids["Odd Book"], "Kindle Store", None)
        # A later empty capture must not clobber what is stored.
        deals_db.update_category(conn, ids["Love Book"], None, None)
        # A billionaire romance: stays Romance, the page adds the Unlikely tag.
        conn.execute("UPDATE deal SET description = ? WHERE id = ?",
                     ("She never meant to fall for a billionaire.", ids["Love Book"]))
        conn.commit()
        by = {r["title"]: r["category"] for r in deals_db.current_deals(conn)}
        assert by == {"Love Book": "Romance", "Space Book": "Science Fiction",
                      "Odd Book": categorize.UNCATEGORIZED}, by
        assert [r["title"] for r in deals_db.current_deals(conn, category="Romance")] == ["Love Book"]
        assert [r["title"] for r in deals_db.current_deals(
            conn, category=categorize.UNCATEGORIZED)] == ["Odd Book"]
        ordered = [r["category"] for r in deals_db.sort_deals(
            deals_db.current_deals(conn), "category", "asc")]
        assert ordered == ["Romance", "Science Fiction", "Uncategorized"], ordered
        assert [r["title"] for r in deals_db.unclassified_deals(conn)] == ["Odd Book"]
        # An expired deal can never reach the tab: no LLM call is spent on it.
        deals_db.mark_verified(conn, ids["Odd Book"], status=config.DEAL_STATUS_EXPIRED,
                               current_price="$9.99", at="2026-09-02T00:00:00")
        assert deals_db.unclassified_deals(conn) == []
        deals_db.mark_verified(conn, ids["Odd Book"], status=config.DEAL_STATUS_CURRENT,
                               current_price="$1.99", at="2026-09-03T00:00:00")
        conn.commit()
    finally:
        conn.close()

    # The host pass (rules-only here) leaves an unplaceable deal undecided.
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "classify_deals", Path(__file__).resolve().parent / "classify_deals.py")
    classify_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(classify_mod)
    s = classify_mod.classify_deals(db_path, rules_only=True)
    assert s == {"seen": 1, "rules": 0, "llm": 0, "none": 1, "changed": 0}, s
    print("categories: store, no-clobber, filter, sort and host pass OK")

    # ---- the page + the mirror
    prev_db, prev_covers = config.DEALS_DB, config.DEALS_COVERS_DIR
    config.DEALS_COVERS_DIR = _tmp / "covers"
    try:
        config.DEALS_DB = db_path
        with TestClient(app) as c:
            body = c.get("/bookbub-deals").text
            assert 'id="category-select"' in body and ">Uncategorized</td>" in body
            assert '<option value="Romance"' in body
            assert '<option value="Horror"' not in body  # only categories present
            r = c.get("/bookbub-deals", params={"category": "Science Fiction",
                                                "sort": "category"})
            assert r.status_code == 200, r.text[:200]
            assert "Space Book" in r.text and "Love Book" not in r.text
            # The filter rides along on the sort links.
            assert "category=Science+Fiction" in r.text, "sort links dropped the filter"
            # An unknown category means "All", not an empty page.
            r = c.get("/bookbub-deals", params={"category": "Nonsense"})
            assert "Love Book" in r.text and "Space Book" in r.text
            # Unlikely is a tag beside the genre, and its own filter value.
            assert 'Romance <span class="unlikely-tag" title="Unlikely: billionaire">' in body
            assert '<option value="Unlikely"' in body
            assert body.count('class="unlikely-tag"') == 1
            r = c.get("/bookbub-deals", params={"category": "Unlikely"})
            assert "Love Book" in r.text and "Space Book" not in r.text
            r = c.get("/bookbub-deals", params={"category": "Romance"})
            assert "Love Book" in r.text, "an Unlikely book must keep its genre"
        payload = sync_mod.export_deals()
        config.DEALS_DB = _tmp / "deals-cat-mirror.db"
        sync_mod.apply_deals(payload, config.DEALS_COVERS_DIR)
        conn = deals_db.connect(config.DEALS_DB)
        try:
            got = {r["title"]: r["category"] for r in deals_db.current_deals(conn)}
            assert got["Love Book"] == "Romance", got
        finally:
            conn.close()
        print("categories: /bookbub-deals filter + column, mirror carries category")
    finally:
        config.DEALS_DB, config.DEALS_COVERS_DIR = prev_db, prev_covers


def _check_deferred_llm_prices() -> None:
    """Tunnel-side reads park page text; the host pass resolves it afterwards.

    The verify pass runs inside the VPN namespace and must never call the LLM
    gateway; a page whose selectors missed is recorded unknown with its text
    parked, and scripts/finish_deals.py finishes it once the tunnel is down.
    """
    import importlib.util
    from types import SimpleNamespace

    from app import amazon_price, deals_db, sync as sync_mod

    # No model -> no gateway call at all.
    assert amazon_price.llm_price_from_text("Price $4.99", None) is None
    assert amazon_price.llm_price_from_text("   ", "batch") is None

    db_path = _tmp / "deals-llm.db"
    deals = [SimpleNamespace(url=f"https://www.bookbub.com/l/{n}", title=f"Book {n}",
                             author=f"W {n}", price="$1.99", original_price="$9.99",
                             amazon_url=f"https://www.amazon.com/dp/B0LLM0000{n}")
             for n in (1, 2, 3, 4)]
    deals_db.store_deals(deals, "20260901", deals_path=db_path,
                         grimmory_path=_tmp / "no-such-grimmory.db")
    conn = deals_db.connect(db_path)
    try:
        deals_db.ensure_schema(conn)
        ids = [r[0] for r in conn.execute("SELECT id FROM deal ORDER BY id")]
        for i in ids:  # what the tunnel-side pass records for a selector miss
            deals_db.mark_verified(conn, i, status=config.DEAL_STATUS_UNKNOWN,
                                   current_price=None, at="2026-09-01T00:00:00")
            deals_db.set_llm_pending(conn, i, f"page text {i}")
        deals_db.set_llm_pending(conn, ids[3], None)  # a later good read clears it
        conn.commit()
        assert [d["id"] for d in deals_db.llm_pending_deals(conn)] == ids[:3]
    finally:
        conn.close()

    spec = importlib.util.spec_from_file_location(
        "finish_deals", Path(__file__).resolve().parent / "finish_deals.py")
    fin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fin)
    answers = {f"page text {ids[0]}": "$1.99", f"page text {ids[1]}": "$5.99",
               f"page text {ids[2]}": None}
    calls = []
    def fake(text, model):
        calls.append(model)
        return answers[text]
    s = fin.finish_prices(db_path, model="batch", read_price=fake)
    assert s == {"pending": 3, "resolved": 2, "current": 1, "expired": 1,
                 "unreadable": 1}, s
    assert calls == ["batch"] * 3, calls
    conn = deals_db.connect(db_path)
    try:
        st = dict(conn.execute("SELECT id, deal_status FROM deal"))
        assert [st[i] for i in ids[:3]] == ["current", "expired", "unknown"], st
        assert deals_db.llm_pending_deals(conn) == [], "parked text not cleared"
    finally:
        conn.close()
    # Nothing pending -> a second run is a no-op and makes no calls.
    calls.clear()
    assert fin.finish_prices(db_path, model="batch", read_price=fake)["pending"] == 0
    assert calls == []
    # The parked text is local scratch: it never travels to the mirror.
    assert "llm_pending_text" not in sync_mod.DEAL_COLUMNS
    print("deferred LLM prices: parked in the tunnel, resolved on the host, then cleared")


def _check_owned_progress() -> None:
    """The "Update Owned Books" progress feed: bar arithmetic + activity log.

    No network: this drives the reporting primitives directly, which is the
    part the Settings tab reads. What must hold is that the bar is determinate
    (total_steps known before the first step), that a step is banked exactly
    once, and that the log stays bounded -- the page renders it in full on
    every poll.
    """
    from app import owned_update as ou

    total = ou._total_steps()
    assert total >= 6, total  # 5 fixed steps + at least one library

    ou._STATUS.update(running=True, started_at=datetime.now().isoformat(timespec="seconds"),
                      finished_at=None, phase=None, step=0, total_steps=total,
                      log=[], run_id=1, last_error=None)
    ou._phase("first step")
    assert ou._STATUS["step"] == 0, "the first step must not bank a predecessor"
    ou._note("detail under the first step")
    assert ou._STATUS["step"] == 0, "a note must not move the bar"
    ou._phase("second step")
    assert ou._STATUS["step"] == 1, ou._STATUS["step"]

    # build_grimmory_db reports through this adapter; "phase" advances, else not.
    ou._relay("phase", "third step")
    ou._relay("note", "a library count")
    assert ou._STATUS["step"] == 2, ou._STATUS["step"]

    status = ou.owned_update_status()
    assert status["phase"] == "third step", status
    assert status["elapsed_sec"] is not None and status["elapsed_sec"] >= 0, status
    assert [ln["msg"] for ln in status["log"]][0] == "first step", status["log"]
    assert {ln["level"] for ln in status["log"]} == {"phase", "info"}, status["log"]
    # The snapshot must be a copy: later lines cannot appear in an earlier one.
    ou._note("after the snapshot")
    assert len(status["log"]) == 5, status["log"]

    # The log is bounded, and it drops the OLDEST lines.
    for i in range(ou._MAX_LOG_LINES + 25):
        ou._note(f"flood {i}")
    log = ou.owned_update_status()["log"]
    assert len(log) == ou._MAX_LOG_LINES, len(log)
    assert log[-1]["msg"] == f"flood {ou._MAX_LOG_LINES + 24}", log[-1]
    assert not any(ln["msg"] == "first step" for ln in log), "old lines must fall off"

    # An idle status (fresh process) must still answer the shape the page reads.
    ou._STATUS.update(running=False, started_at=None, finished_at=None, phase=None,
                      step=0, total_steps=0, log=[], last_result=None, last_error=None)
    idle = ou.owned_update_status()
    assert idle["elapsed_sec"] is None and idle["log"] == [], idle
    print(f"owned progress: {total} steps, log capped at {ou._MAX_LOG_LINES} lines")


def _check_owned_matching() -> None:
    """Ownership matching survives an author written surname-first.

    Grimmory inherits a large minority of its authors from Calibre as
    "Matheson, Richard"; BookBub always writes "Richard Matheson". The match
    requires the authors to be equal, so every one of those owned books used to
    fail the audit and stay on the deals tab (14 of 688 deal rows on
    2026-09-06). The equal-author rule itself has to survive intact -- it is
    what stops two different books sharing a title from being called owned.
    """
    import sqlite3
    from types import SimpleNamespace

    from app import deals_db

    grim = _tmp / "grimmory-smoke.db"
    conn = sqlite3.connect(grim)
    try:
        conn.execute("CREATE TABLE book (title TEXT, author TEXT)")
        conn.executemany("INSERT INTO book (title, author) VALUES (?, ?)", [
            # surname-first in the library, written out on the deal side
            # Calibre stores this one as "Matheson| Richard"; Grimmory, which is
            # what the app actually reads, normalises the separator to a comma.
            ("What Dreams May Come: A Novel", "Matheson, Richard"),
            ("Big Bad Wool (A Sheep Detective Story)", "Swann, Leonie"),
            # written out in the library, surname-first on the deal side
            ("The Wide Wide Sea", "Hampton Sides"),
            # a title collision that must NOT be called owned
            ("Across the Universe", "Beth Revis"),
        ])
        conn.commit()
    finally:
        conn.close()

    def deal(title, author):
        return SimpleNamespace(url=f"https://b/{title}", title=title, author=author,
                               amazon_url=None)

    cases = [
        (deal("What Dreams May Come", "Richard Matheson"), 1, "library surname-first"),
        (deal("Big Bad Wool", "Leonie Swann"), 1, "library surname-first + subtitle"),
        (deal("The Wide Wide Sea", "Sides, Hampton"), 1, "deal surname-first"),
        (deal("Across the Universe", "Danielle Steel"), 0, "same title, other author"),
        (deal("Shaman", "Kim Stanley Robinson"), 0, "not in the library at all"),
        # A comma on the deal side can also separate co-authors; flipping that
        # must produce a key that matches nothing rather than a false positive.
        (deal("Across the Universe", "Jennifer Reingold, Daniel Reingold"), 0,
         "co-author comma is not an inversion"),
    ]
    got = deals_db.owned_lookup([c[0] for c in cases], grim)
    for d, want, why in cases:
        assert got[d.url] == want, (why, d.title, d.author, got[d.url])
    print(f"owned: {len(cases)} author/title cases match, incl. surname-first on both sides")

    # No catalog file at all -> ownership unknown (NULL), never "not owned":
    # such deals still show, which is the safe direction.
    missing = deals_db.owned_lookup([cases[0][0]], _tmp / "no-such-grimmory.db")
    assert missing[cases[0][0].url] is None, missing
    print("owned: a missing catalog audits as unknown, not as not-owned")


def _check_reddit() -> None:
    """The Reddit tab end to end, with no network: link extraction (the
    r/ebookdeals layout puts the store links on the line UNDER "Title by
    Author"), the JSON payload walk, the processing pipeline with fake
    fetchers, read-time ownership, and "never clobber" on an empty re-fetch."""
    import sqlite3

    from app import reddit

    md = (
        "Books in bold have not been on sale in a long time:\n\n"
        "**Star Trek: 16 The Final Reflection** by John M. Ford on 1984-05-01\n\n"
        "([Amazon](https://www.amazon.com/dp/B0RDT00001?tag=x-20)) "
        "([Apple](https://books.apple.com/x)) ([B&N](https://bn.com/x))\n\n"
        "Klingon Captain Krenn is a ruthless war strategist. "
        "[Read reviews and buying options here](https://example.com/1)\n\n"
        "Star Trek: Voyager: 5 Incident At Arbuk by John Gregory Betancourt on 1995-11-01\n\n"
        "[(Amazon)](https://amzn.to/short1) [(Apple)](https://books.apple.com/y)\n\n"
        "* [Owned Via Wishlist](https://www.amazon.com/Some\\_Slug/dp/B0RDT00003/) by A Writer\n"
        "* [Blocked Lookup Book](https://www.amazon.com/gp/product/B0RDT00004) by Late Author\n"
        "* duplicate [again](https://www.amazon.com/dp/B0RDT00001)\n"
        "* UK store https://www.amazon.co.uk/dp/B0RDT00001\n"
    )
    found = reddit.extract_links(md)
    got = [(l.asin, l.short) for l in found.links]
    assert got == [("B0RDT00001", False), (None, True), ("B0RDT00003", False),
                   ("B0RDT00004", False)], got
    assert found.other_store == 1, found.other_store
    assert reddit.guess_from_context(found.links[0].context) == (
        "Star Trek: 16 The Final Reflection", "John M. Ford"), found.links[0].context
    assert reddit.guess_from_context(found.links[1].context)[1] == "John Gregory Betancourt"
    # The same layout as a pasted page source.
    html = ('<p><strong>Some Title</strong> by Jane Doe on 2001-01-01</p>'
            '<p>(<a href="https://www.amazon.com/dp/B0RDTHTML1">Amazon</a>) '
            '(<a href="https://books.apple.com/z">Apple</a>)</p>')
    h = reddit.extract_links(html).links
    assert [(l.asin, reddit.guess_from_context(l.context)) for l in h] == [
        ("B0RDTHTML1", ("Some Title", "Jane Doe"))], h
    # The live r/ebookdeals post links every book by ISBN SEARCH, not /dp/,
    # and writes co-authors as two adjacent links.
    isbn_md = ("Left Hand of Destiny by [J.G. Hertzler](https://x.com/a) "
               "[Jeffrey Lang](https://x.com/b) on 2003-04-10\n\n"
               "([Amazon](https://smile.amazon.com/s?k=9780743423281)) "
               "([Apple](https://books.apple.com/us/book/isbn9780743423281))\n"
               "a search for words https://www.amazon.com/s?k=star+trek\n")
    il = reddit.extract_links(isbn_md).links
    assert [(l.asin, l.isbn) for l in il] == [("9780743423281", True)], il
    assert reddit.guess_from_context(il[0].context) == (
        "Left Hand of Destiny", "J.G. Hertzler, Jeffrey Lang"), il[0].context
    ih = reddit.extract_links(
        '<p>Some Book by <a href="https://x.com/a">Ann One</a> '
        '<a href="https://x.com/b">Bob Two</a> on 2001-01-01</p>'
        '<p>(<a href="https://smile.amazon.com/s?k=9780743419673">Amazon</a>)</p>').links
    assert reddit.guess_from_context(ih[0].context) == ("Some Book", "Ann One, Bob Two"), ih
    assert reddit.isbn13_to_10("9780743419673") == "0743419677"
    assert reddit.isbn13_to_10("9791234567896") is None
    assert reddit.author_names("A One and B Two") == ["A One and B Two", "A One", "B Two"]
    # The post's ISBN row and a comment's Kindle link to the same book merge,
    # keeping the post's position and the real ASIN.
    merged = reddit._merge_same_books([
        (1, "9780743419673", 0, "s", "c", "Star Trek: 16 The Final Reflection",
         "John M. Ford", "link", None),
        (1, "B000FC0T4K", 1, "u", "c", "Q-in-Law", "Peter David", "link", None),
        (1, "B000FC0OH2", 2, "dp", "c", "The Final Reflection", "John M. Ford",
         "amazon", None)])
    assert [(r[1], r[2], r[7]) for r in merged] == [
        ("B000FC0OH2", 0, "amazon"), ("B000FC0T4K", 1, "link")], merged
    print("reddit: links found under 'Title by Author' rows, markdown and HTML; "
          "ISBN search links and co-authors too")

    payload = [
        {"data": {"children": [{"data": {"title": "Deals", "selftext": "body"}}]}},
        {"data": {"children": [{"kind": "t1", "data": {"body": "c1", "replies": {
            "data": {"children": [{"kind": "t1", "data": {"body": "c2"}}]}}}}]}},
    ]
    title, texts = reddit.parse_post_json(payload)
    assert title == "Deals" and "c1" in texts and "c2" in texts, texts

    grim = _tmp / "grimmory-reddit.db"
    g = sqlite3.connect(grim)
    g.execute("CREATE TABLE book (title TEXT, author TEXT)")
    # Owned only via the title variant ("Star Trek: 16 X" -> "X").
    g.execute("INSERT INTO book VALUES ('The Final Reflection', 'Ford, John M.')")
    g.commit()
    g.close()
    with connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO book (asin, title, author, product_url, first_seen, "
            "last_seen, purchased) VALUES ('B0RDT00003', 'Owned Via Wishlist', "
            "'A Writer', 'x', 'now', 'now', 1)")

    amazon_calls = []

    def fake_amazon(asin, client):
        amazon_calls.append(asin)
        if asin == "B0RDT00004":
            raise reddit.AmazonBlocked("anti-bot stub")
        return {"B0RDT00002": ("Incident at Arbuk (Star Trek: Voyager Book 5)",
                               "John Gregory Betancourt")}.get(asin, (None, None))

    prev = (config.GRIMMORY_DB, config.DEALS_DB)
    config.GRIMMORY_DB, config.DEALS_DB = grim, _tmp / "no-deals.db"
    try:
        pid = reddit.add_post(
            "https://www.reddit.com/r/ebookdeals/comments/abc123/star_trek/?utm=1")
        reddit.process_post(
            pid, fetch=lambda url: ("Star Trek Deals", md),
            resolve_short=lambda url: "B0RDT00002", amazon=fake_amazon,
            sleep=lambda s: None)
        post = reddit.list_posts()[0]
        assert post["status"] == "done" and post["title"] == "Star Trek Deals", post
        assert "blocked" in (post["error"] or ""), post["error"]
        # B0RDT00003 came from the wishlist table: no Amazon request for it.
        assert amazon_calls == ["B0RDT00001", "B0RDT00002", "B0RDT00004"], amazon_calls
        not_owned = [b["asin"] for b in post["not_owned"]]
        owned = {b["asin"]: b["owned_reason"] for b in post["owned"]}
        assert not_owned == ["B0RDT00002", "B0RDT00004"], (not_owned, owned, post["unknown"])
        assert "Grimmory" in owned["B0RDT00001"] and "purchased" in owned["B0RDT00003"], owned
        blocked = [b for b in post["not_owned"] if b["asin"] == "B0RDT00004"][0]
        assert blocked["note"] and blocked["author"] == "Late Author", blocked
        assert post["links_other"] == 1, post

        # A re-fetch that finds nothing must keep the list it had.
        reddit.requeue(pid)
        reddit.process_post(pid, fetch=lambda url: ("Star Trek Deals", "removed"),
                            resolve_short=lambda u: None, amazon=fake_amazon,
                            sleep=lambda s: None)
        post = reddit.list_posts()[0]
        assert post["status"] == "error" and post["total"] == 4, post

        # Link OR source, or both together.
        src = ('<html><head><title>Reddit - The heart of the internet</title></head><body>'
               '<div id="canonical-url-updater" value="https://www.reddit.com/r/ebookdeals/'
               'comments/src999/pasted_deals/"></div>'
               '<shreddit-post post-title="Pasted Deals" permalink="/r/ebookdeals/comments/'
               'src999/pasted_deals/"></shreddit-post>'
               '<p><a href="https://www.amazon.com/dp/B0RDTSRC01">Source Book by S Author</a></p>'
               '</body></html>')
        try:
            reddit.add_post("", "  ")
            raise AssertionError("a post with neither link nor source was accepted")
        except ValueError:
            pass
        sid = reddit.add_post("", src)    # source only: keyed by the URL it names
        assert reddit.add_post("https://www.reddit.com/r/ebookdeals/comments/src999/x/".replace(
            "/x/", "/pasted_deals/"), None) == sid
        fetched_urls = []

        def fetch_both(url):
            fetched_urls.append(url)
            return "Fetched Deals", "[Fetched Book by F Author](https://www.amazon.com/dp/B0RDTSRC02)"

        reddit.process_post(sid, fetch=fetch_both, resolve_short=lambda u: None,
                            amazon=fake_amazon, sleep=lambda s: None)
        both = [p for p in reddit.list_posts() if p["id"] == sid][0]
        got = sorted(b["asin"] for b in both["not_owned"] + both["unknown"] + both["owned"])
        assert got == ["B0RDTSRC01", "B0RDTSRC02"] and fetched_urls, (got, fetched_urls)
        # Reddit refusing the fetch does not sink a post that has a source too.
        reddit.requeue(sid)

        def refuse(url):
            raise reddit.RedditError("Reddit refused the request (HTTP 403)")

        reddit.process_post(sid, fetch=refuse, resolve_short=lambda u: None,
                            amazon=fake_amazon, sleep=lambda s: None)
        both = [p for p in reddit.list_posts() if p["id"] == sid][0]
        assert both["status"] == "done" and "pasted source only" in both["error"], both
        assert reddit.pasted_title(src) == "Pasted Deals"
        # A paste that names no post is still accepted, and never fetched.
        nid = reddit.add_post(None, "[Loose Book by L Author](https://www.amazon.com/dp/B0RDTSRC03)")
        reddit.process_post(nid, fetch=refuse, resolve_short=lambda u: None,
                            amazon=fake_amazon, sleep=lambda s: None)
        loose = [p for p in reddit.list_posts() if p["id"] == nid][0]
        assert loose["url"].startswith("pasted:") and loose["status"] == "done", loose
    finally:
        config.GRIMMORY_DB, config.DEALS_DB = prev
    print("reddit: pipeline resolves cheap sources first, ownership at read time, "
          "an empty re-fetch keeps the list")

    try:
        reddit.normalise_post_url("https://example.com/r/x/comments/1")
        raise AssertionError("a non-Reddit URL was accepted")
    except ValueError:
        pass


def main() -> int:
    init_db()
    wid = add_wishlist("https://www.amazon.com/hz/wishlist/ls/FAKETEST", "smoke")

    # Day 1: book at $9.99 with $14.99 list price; second book unavailable.
    day1 = [
        ScrapedItem(
            asin="B0FAKE0001",
            title="Test Book One",
            author="Anon Author",
            product_url="https://www.amazon.com/dp/B0FAKE0001",
            current_price_cents=999,
            list_price_cents=1499,
            availability="available",
        ),
        ScrapedItem(
            asin="B0FAKE0002",
            title="Out Of Print Book",
            author=None,
            product_url="https://www.amazon.com/dp/B0FAKE0002",
            current_price_cents=None,
            list_price_cents=None,
            availability="kindle_unavailable",
        ),
    ]
    ingest_wishlist(wid, day1)

    # Day 2: book one drops to $4.99
    day2 = [
        ScrapedItem(
            asin="B0FAKE0001",
            title="Test Book One",
            author="Anon Author",
            product_url="https://www.amazon.com/dp/B0FAKE0001",
            current_price_cents=499,
            list_price_cents=1499,
            availability="available",
        ),
        ScrapedItem(
            asin="B0FAKE0002",
            title="Out Of Print Book",
            author=None,
            product_url="https://www.amazon.com/dp/B0FAKE0002",
            current_price_cents=None,
            list_price_cents=None,
            availability="kindle_unavailable",
        ),
    ]
    ingest_wishlist(wid, day2)

    d_prev = deals(0, 0, "prev")
    d_list = deals(0, 0, "list")
    assert len(d_prev) == 1 and d_prev[0].asin == "B0FAKE0001", d_prev
    assert abs(d_prev[0].drop_dollar - 5.0) < 0.001
    assert len(d_list) == 1 and abs(d_list[0].drop_dollar - 10.0) < 0.001

    # Filter cuts off the 33% drop vs prev when min_pct=80
    assert deals(0, 80, "prev") == []

    np = no_price_books()
    assert len(np["kindle_unavailable"]) == 1 and np["kindle_unavailable"][0].asin == "B0FAKE0002"
    assert np["page_404"] == []

    history = price_drop_history(0, 0, "prev")
    assert any(r.asin == "B0FAKE0001" for r in history), history

    # last_scraped_at + last_item_count are exposed by list_wishlists
    from app.services import _mark_scraped, all_books_by_price, get_progress, list_wishlists
    _mark_scraped(wid)
    rows = list_wishlists()
    assert rows[0]["last_scraped_at"] is not None, rows
    # day2 had two items: one available, one kindle_unavailable -> wishlist_book has 2
    assert rows[0]["last_item_count"] == 2, rows
    # previous_item_count = membership count captured before day2 ingest = 2 (from day1)
    assert rows[0]["previous_item_count"] == 2, rows

    # All-books view: only the available one with a price; summary shows it
    books, summary = all_books_by_price()
    assert len(books) == 1 and books[0].asin == "B0FAKE0001", books
    assert summary["count"] == 1
    assert summary["min_cents"] == 499 and summary["max_cents"] == 499, summary
    # Highest price reflects MAX across all snapshots: day1 was 999, day2 was 499
    assert books[0].highest_price_cents == 999, books[0]
    assert d_prev[0].highest_price_cents == 999, d_prev[0]
    # progress snapshot is callable and shape-stable
    snap = get_progress()
    for k in ("running", "started_at", "finished_at", "total", "done",
              "current_label", "current_url", "items_total", "error"):
        assert k in snap, snap

    # ---- pagination: the cap is a failure, a natural end is not ----
    from app.scraper import FetchFailed, _check_pagination_complete
    from app.config import MAX_PAGES_PER_WISHLIST

    # Stopped because Amazon offered no next page -> complete, no raise.
    _check_pagination_complete("https://x/list", MAX_PAGES_PER_WISHLIST, None, 500)
    # Stopped on the page budget with more pages still offered -> partial.
    try:
        _check_pagination_complete("https://x/list", MAX_PAGES_PER_WISHLIST, "https://x/p2", 500)
    except FetchFailed:
        pass
    else:
        raise AssertionError("hitting the page cap mid-list must raise FetchFailed")

    # ---- end-of-list vs zero-rows: duplicates stop cleanly, empties fail ----
    from app.scraper import _PaginationTracker
    from app.config import MAX_STALE_PAGES

    t = _PaginationTracker("https://x/list")
    for i in range(MAX_STALE_PAGES - 1):
        assert t.note_page(page_count=i + 2, new_count=0, row_count=10, item_count=100) is False
    assert t.note_page(page_count=MAX_STALE_PAGES + 1, new_count=0, row_count=10, item_count=100) is True

    t = _PaginationTracker("https://x/list")
    try:
        for i in range(MAX_STALE_PAGES):
            t.note_page(page_count=i + 2, new_count=0, row_count=0, item_count=100)
    except FetchFailed:
        pass
    else:
        raise AssertionError("consecutive zero-row pages must raise FetchFailed")

    # A page that adds something resets both counters.
    t = _PaginationTracker("https://x/list")
    t.note_page(page_count=2, new_count=0, row_count=0, item_count=100)
    t.note_page(page_count=3, new_count=5, row_count=10, item_count=105)
    assert t.empty_pages == 0 and t.stale_pages == 0

    # ---- block-page classifier: three shapes, three verdicts ----
    from app.scraper import _classify_block_page

    robot_stub = "<html><body>To discuss automated access to Amazon data please contact api-services-support@amazon.com.</body></html>"
    dog_503 = (
        "<html><head><title>Sorry! Something went wrong!</title></head><body>"
        '<a href="/ref=cs_503_logo">Amazon.com</a>'
        '<img src="https://images-na.ssl-images-amazon.com/images/G/01/error/500_503.png">'
        "</body></html>"
    )
    benign_empty = "<html><body><ul id='g-items'></ul></body></html>"
    huge_mention = "<html><body>" + ("x" * 40_000) + " ref=cs_503_link </body></html>"

    assert _classify_block_page(robot_stub) == "antibot"
    assert _classify_block_page(dog_503) == "error503"
    assert _classify_block_page(benign_empty) is None, "empty end-of-list page must not classify as a block"
    assert _classify_block_page(huge_mention) is None, "size gate must stop marker mentions in real pages"

    # ---- scrape order: most-dated first ----
    from app.services import _scrape_order

    order = _scrape_order([
        {"id": 1, "last_scraped_at": "2026-08-21T02:03:54", "added_at": "2026-05-02T22:06:47"},
        {"id": 2, "last_scraped_at": None,                  "added_at": "2026-08-20T12:00:00"},  # never scraped, added recently
        {"id": 3, "last_scraped_at": "2026-08-20T06:06:44", "added_at": "2026-05-02T22:07:19"},  # failed since -> stalest scrape
        {"id": 4, "last_scraped_at": None,                  "added_at": "2026-05-01T00:00:00"},  # never scraped, ancient
    ])
    assert order == [4, 3, 2, 1], order  # oldest basis first; fresh success last

    # ---- blocked-page retry policy ----
    from app.scraper import _block_retry_delay
    from app.config import BLOCK_RETRY_503, BLOCK_RETRY_STUB_MIDLIST

    # 503 retries on any page, then gives up
    assert _block_retry_delay("error503", 1, 0) is not None
    assert _block_retry_delay("error503", 40, BLOCK_RETRY_503 - 1) is not None
    assert _block_retry_delay("error503", 40, BLOCK_RETRY_503) is None, "503 must give up after its budget"
    # stub: never retried on page 1, one cautious retry mid-list
    assert _block_retry_delay("antibot", 1, 0) is None, "page-1 stub must never retry"
    assert _block_retry_delay("antibot", 2, 0) is not None
    assert _block_retry_delay("antibot", 2, BLOCK_RETRY_STUB_MIDLIST) is None
    # backoff grows per attempt
    d0 = _block_retry_delay("error503", 5, 0); d1 = _block_retry_delay("error503", 5, 1)
    assert d0 is not None and d1 is not None and d1 > d0 - 15, (d0, d1)

    # ---- ingest refuses a short scrape once, then accepts the confirmed shrink ----
    from app.services import SuspiciousShrink
    shrink_wid = add_wishlist("https://www.amazon.com/hz/wishlist/ls/FAKESHRINK", "shrink")
    full = [
        ScrapedItem(
            asin=f"B0SHRINK{i:03d}",
            title=f"Book {i}",
            author=None,
            product_url=f"https://www.amazon.com/dp/B0SHRINK{i:03d}",
            current_price_cents=500 + i,
            list_price_cents=None,
            availability="available",
        )
        for i in range(100)
    ]
    ingest_wishlist(shrink_wid, full)
    assert _members(shrink_wid) == 100

    # 50 of 100 is under the 0.8 floor -> refused, membership untouched.
    try:
        ingest_wishlist(shrink_wid, full[:50])
    except SuspiciousShrink:
        pass
    else:
        raise AssertionError("a scrape at 50% of stored membership must be refused")
    assert _members(shrink_wid) == 100, "refused scrape must not touch membership"

    # A second short scrape confirms it -> accepted.
    ingest_wishlist(shrink_wid, full[:50])
    assert _members(shrink_wid) == 50, "a confirmed shrink must be accepted"

    # A normal-sized scrape clears the marker, so the guard re-arms.
    ingest_wishlist(shrink_wid, full[:50])
    try:
        ingest_wishlist(shrink_wid, full[:20])
    except SuspiciousShrink:
        pass
    else:
        raise AssertionError("guard must re-arm after a normal scrape")
    assert _members(shrink_wid) == 50

    # A second short scrape that DISAGREES with the recorded one is refused
    # again (two different truncation points are not a confirmation)...
    try:
        ingest_wishlist(shrink_wid, full[:35])  # short vs 50, disagrees with 20
    except SuspiciousShrink:
        pass
    else:
        raise AssertionError("a disagreeing second short scrape must be refused")
    assert _members(shrink_wid) == 50
    # ...and once two consecutive shorts agree, the shrink is accepted.
    ingest_wishlist(shrink_wid, full[:35])
    assert _members(shrink_wid) == 35, "an agreeing confirmed shrink must be accepted"

    # ---- staleness is derived and exposed ----
    from app.config import STALE_AFTER_HOURS
    fresh = [r for r in list_wishlists() if r["id"] == wid][0]
    assert fresh["stale"] is False, fresh
    assert fresh["stale_hours"] is not None and fresh["stale_hours"] < 1, fresh

    old_ts = (datetime.now() - timedelta(hours=STALE_AFTER_HOURS + 12)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE wishlist SET last_scraped_at = ? WHERE id = ?", (old_ts, wid))
    stale_row = [r for r in list_wishlists() if r["id"] == wid][0]
    assert stale_row["stale"] is True, stale_row
    assert stale_row["stale_hours"] > STALE_AFTER_HOURS, stale_row
    # The counts beside it are unchanged -- which is exactly why the flag exists.
    assert stale_row["last_item_count"] == stale_row["previous_item_count"] == 2, stale_row
    _mark_scraped(wid)

    # A wishlist never successfully scraped goes stale from its added_at.
    never_wid = add_wishlist("https://www.amazon.com/hz/wishlist/ls/FAKENEVER", "never")
    old_added = (datetime.now() - timedelta(hours=STALE_AFTER_HOURS + 5)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE wishlist SET added_at = ? WHERE id = ?", (old_added, never_wid))
    never_row = [r for r in list_wishlists() if r["id"] == never_wid][0]
    assert never_row["last_scraped_at"] is None and never_row["stale"] is True, never_row

    _check_sync(wid)
    _check_hidden_books()
    _check_categories()
    _check_deferred_llm_prices()
    _check_owned_matching()
    _check_owned_progress()
    _check_reddit()

    # Hit every page through the HTTP layer
    paths = [
        "/",
        "/deals",
        "/books",
        "/no-price",
        "/price-drops",
        "/wishlists",
        "/purchased",
        "/login",
        "/api/login/status",
        "/api/sync/status",
        "/settings",
        "/api/owned/status",
        "/reddit",
        "/deals?min_dollar=2&min_pct=20&basis=list",
    ]
    with TestClient(app) as c:
        for p in paths:
            r = c.get(p, follow_redirects=True)
            print(f"{p:50s} -> {r.status_code} ({len(r.text)} bytes)")
            assert r.status_code == 200, (p, r.status_code, r.text[:200])

        # Every page must state which instance it is -- on BOTH roles.
        pages = ["/deals", "/books", "/no-price", "/price-drops",
                 "/purchased", "/wishlists", "/login"]
        for path in pages:
            body = c.get(path).text
            assert 'class="role-badge role-primary"' in body, f"{path}: no primary badge"
            assert ">primary</span>" in body, f"{path}: badge does not say primary"
            assert ">secondary</span>" not in body, f"{path}: claims to be secondary"
        print(f"role badge: {len(pages)} pages say 'primary'")

        # /api/scrape/status returns the progress shape, even with no scrape yet
        r = c.get("/api/scrape/status")
        assert r.status_code == 200, r.text
        data = r.json()
        assert "running" in data and "done" in data and "total" in data, data
        print(f"/api/scrape/status                                 -> {r.status_code} ({data})")

        # The export endpoints a secondary consumes.
        r = c.get("/api/sync/catalog")
        assert r.status_code == 200, r.text
        cat = r.json()
        assert cat["format"] == sync.SYNC_FORMAT and cat["wishlists"], cat
        r = c.get(
            "/api/sync/snapshots",
            params={"since_id": 0, "max_id": cat["max_snapshot_id"], "limit": 5},
        )
        assert r.status_code == 200 and r.json()["count"] == 5, r.text
        # The clamp: an absurd limit must not be honoured verbatim.
        r = c.get(
            "/api/sync/snapshots",
            params={"since_id": 0, "max_id": cat["max_snapshot_id"], "limit": 10**9},
        )
        assert r.status_code == 200, r.text
        print(f"/api/sync/catalog + /api/sync/snapshots            -> 200 "
              f"({len(cat['books'])} books, max id {cat['max_snapshot_id']})")

        # A primary has nothing to sync FROM.
        assert c.post("/api/sync/run").status_code == 403

        # Everything that writes must be refused on a mirror, and every page
        # must still render -- a mirror whose UI 500s is worse than no mirror.
        prev_role = config.ROLE
        config.ROLE = "secondary"
        try:
            writes = [
                ("/api/wishlists", {"data": {"url": "https://example.com/x"}}),
                ("/api/wishlists/1/delete", {}),
                ("/api/scrape/run", {}),
                ("/api/books/B0FAKE0001/purchased", {"json": {"purchased": True}}),
                ("/api/login/start", {}),
                ("/api/login/save", {}),
                ("/api/login/cancel", {}),
                ("/api/login/heartbeat", {}),
                ("/api/reddit", {"data": {"url": "https://www.reddit.com/r/x/comments/1/"}}),
                ("/api/reddit/1/refresh", {}),
                ("/api/reddit/1/delete", {}),
            ]
            for path, kw in writes:
                r = c.post(path, **kw)
                assert r.status_code == 403, (path, r.status_code, r.text[:120])
            print(f"mirror: {len(writes)} write endpoints -> 403")

            for path in ("/deals", "/books", "/no-price", "/price-drops",
                         "/purchased", "/wishlists", "/login"):
                r = c.get(path)
                assert r.status_code == 200, (path, r.status_code, r.text[:200])
                assert "purchased-cb" not in r.text or 'class="readonly"' in r.text
            for path in pages:
                body = c.get(path).text
                assert 'class="role-badge role-secondary"' in body, f"{path}: no secondary badge"
                assert ">secondary</span>" in body, f"{path}: badge does not say secondary"
                assert ">primary</span>" not in body, f"{path}: claims to be primary"
            print(f"role badge: {len(pages)} pages say 'secondary'")

            # The nav must not offer a Login tab a mirror cannot use.
            assert '>Login<' not in c.get("/deals").text
            # The Reddit tab sends requests to Amazon: primary-only.
            assert '>Reddit<' not in c.get("/deals").text
            assert c.get("/reddit").status_code == 403
            print("mirror: every page renders read-only, no Login tab")

            # The mirror panel and the JSON endpoint must agree about the peer.
            # They read different code paths, and the panel silently claimed
            # "WISHLIST_PRIMARY_URL is not set" while it was in fact set.
            prev_url = config.PRIMARY_URL
            config.PRIMARY_URL = "http://primary.example:9060"
            try:
                body = c.get("/wishlists").text
                assert config.PRIMARY_URL in body, "mirror panel lost the peer URL"
                assert "is not set" not in body, body[body.find("Mirroring"):][:120]
                js = c.get("/api/sync/status").json()
                assert js["primary_url"] == config.PRIMARY_URL
                assert js["role"] == "secondary"
                print("mirror: status panel and /api/sync/status agree on the peer")
            finally:
                config.PRIMARY_URL = prev_url
        finally:
            config.ROLE = prev_role

    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    raise SystemExit(rc)
