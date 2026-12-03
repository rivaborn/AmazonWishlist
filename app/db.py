import sqlite3
from contextlib import contextmanager

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS wishlist (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    url                  TEXT    NOT NULL UNIQUE,
    label                TEXT,
    added_at             TEXT    NOT NULL,
    last_scraped_at      TEXT,
    previous_item_count  INTEGER,
    pending_shrink_count INTEGER
);

CREATE TABLE IF NOT EXISTS book (
    asin         TEXT PRIMARY KEY,
    title        TEXT NOT NULL,
    author       TEXT,
    product_url  TEXT NOT NULL,
    first_seen   TEXT NOT NULL,
    last_seen    TEXT NOT NULL,
    purchased    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS wishlist_book (
    wishlist_id INTEGER NOT NULL REFERENCES wishlist(id) ON DELETE CASCADE,
    asin        TEXT    NOT NULL REFERENCES book(asin),
    PRIMARY KEY (wishlist_id, asin)
);

CREATE TABLE IF NOT EXISTS price_snapshot (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    asin                TEXT    NOT NULL REFERENCES book(asin),
    observed_at         TEXT    NOT NULL,
    current_price_cents INTEGER,
    list_price_cents    INTEGER,
    availability        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_snap_asin_time
    ON price_snapshot(asin, observed_at DESC);

-- Runtime settings (the Settings tab): key/value. Primary-only per-instance
-- config; sync.export_catalog never touches it, so it does not mirror.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- The Reddit tab (app/reddit.py): posts the user added and the amazon.com
-- books found in each. Primary-only and NOT mirrored (sync.export_catalog names
-- its tables explicitly). Ownership is not stored: it is decided at read time.
CREATE TABLE IF NOT EXISTS reddit_post (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    url              TEXT    NOT NULL UNIQUE,
    title            TEXT,
    added_at         TEXT    NOT NULL,
    checked_at       TEXT,
    status           TEXT    NOT NULL DEFAULT 'queued',  -- queued|fetching|resolving|done|error
    progress_done    INTEGER NOT NULL DEFAULT 0,
    progress_total   INTEGER NOT NULL DEFAULT 0,
    error            TEXT,
    pasted_text      TEXT,                                -- used instead of fetching Reddit
    links_other      INTEGER,                             -- other Amazon storefronts, skipped
    links_unresolved INTEGER                              -- short links that did not resolve
);

CREATE TABLE IF NOT EXISTS reddit_book (
    post_id   INTEGER NOT NULL REFERENCES reddit_post(id) ON DELETE CASCADE,
    asin      TEXT    NOT NULL,
    position  INTEGER NOT NULL,
    link_url  TEXT,
    context   TEXT,                                       -- text around the link in the post
    title     TEXT,
    author    TEXT,
    source    TEXT,                                       -- wishlist|bookbub|amazon|link|none
    note      TEXT,
    PRIMARY KEY (post_id, asin)
);
"""


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn) -> None:
    """In-place upgrades for older databases. Each step is a no-op if already applied."""
    # The Settings tab's key/value table (new in this revision). Idempotent.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)"
    )

    cols = {r[1] for r in conn.execute("PRAGMA table_info(wishlist)").fetchall()}
    if "last_scraped_at" not in cols:
        conn.execute("ALTER TABLE wishlist ADD COLUMN last_scraped_at TEXT")

    book_cols = {r[1] for r in conn.execute("PRAGMA table_info(book)").fetchall()}
    if "purchased" not in book_cols:
        conn.execute("ALTER TABLE book ADD COLUMN purchased INTEGER NOT NULL DEFAULT 0")

    if "previous_item_count" not in cols:
        conn.execute("ALTER TABLE wishlist ADD COLUMN previous_item_count INTEGER")

    # Records the item count of a suspiciously short scrape that
    # `ingest_wishlist` refused. A second consecutive short scrape that AGREES
    # with it confirms the shrink is real and is let through; a normal-sized
    # scrape or a scrape failure clears it. See services.SuspiciousShrink.
    if "pending_shrink_count" not in cols:
        conn.execute("ALTER TABLE wishlist ADD COLUMN pending_shrink_count INTEGER")


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
    finally:
        conn.close()
