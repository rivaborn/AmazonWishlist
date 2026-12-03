# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Self-hosted FastAPI app that watches Amazon **ebook** wishlists and surfaces deals, the full catalog, missing-price items, and price-drop history on a small server-rendered web UI (port 9060). Single-user, no auth on the UI. SQLite for storage, APScheduler for the daily cron, two interchangeable scraper backends.

`README.md` is the authoritative operator manual (env vars, deploy, login flow, troubleshooting, data model, status API). Read it before changing deploy/runtime behaviour. `Wishlist.md` is the original feature spec/changelog — useful for intent, not current state.

## Commands

```bash
# Local dev (from repo root)
python -m venv .venv && .venv/Scripts/activate   # Windows; use source .venv/bin/activate on Linux
pip install -r requirements.txt
uvicorn app.main:app --reload --port 9060        # open http://localhost:9060/

# Tests — there is no pytest suite. The single test is an end-to-end smoke
# test that runs every page + ingest + drop math against a fake payload (no network):
python scripts/_smoke.py                          # exit 0 = pass; uses a throwaway temp DB
# It also runs a full mirror round-trip with no network: two SQLite files in one
# process (it monkeypatches `app.db.DB_PATH`, which `connect()` reads per call).
python scripts/_css_check.py                      # UI design-token discipline (see below)

# Production deploy on Ubuntu (idempotent — re-run after every change):
git pull && sudo bash scripts/install_systemd.sh # rsyncs to /opt/amazon-wishlist, refreshes venv, restarts unit
journalctl -u amazon-wishlist -f                  # service logs
sudo tail -f /opt/amazon-wishlist/data/scrape.log # scrape-specific rotating log
```

There is no linter/formatter config and no type-checker in CI; `# type: ignore` comments are used at a few call sites where dataclass/Literal typing is loose.

## Architecture

Request/scrape flow, top to bottom:

- **`app/main.py`** — FastAPI app + `lifespan` that calls `init_db()`, `start_scheduler()`, then `resume_if_interrupted()` (picks up a scrape a restart killed mid-run). Mounts three routers: `pages` (HTML), `api` (JSON + form posts), `login`.
- **`app/scheduler.py`** — APScheduler `BackgroundScheduler` in **server-local time** (`timezone=None`), one cron job `run_full_scrape` at `SCRAPE_HOUR:SCRAPE_MINUTE`. Also configures the rotating file log here.
- **`app/services.py`** — the core. Owns: the lock-guarded scrape-progress dict (module-level, single-process app) which is **mirrored to `data/scrape_progress.json` on every update** so a run survives a restart; `run_full_scrape(resume=False)` (the orchestrator); `resume_if_interrupted()`; `ingest_wishlist()`; and all the read-side query helpers that back the pages.
- **`app/scraper.py`** (httpx) and **`app/scraper_playwright.py`** (Playwright) — the two scraper backends. Same input/output contract: `fetch_wishlist(url, *, list_label) -> list[ScrapedItem]`. The Playwright module **reuses** `_parse_item_row`, `_is_antibot_stub`, `_next_page_url`, `_save_diagnostic`, `_amazon_root` from `scraper.py` — the page DOM is identical logged-in vs anonymous, only fetching differs. Keep parsing logic in `scraper.py` and import it; don't fork it.
- **`app/login_session.py`** — the in-app interactive Amazon login (see below).
- **`app/db.py`** — SQLite schema + `_migrate()` (additive `ALTER TABLE` steps, each a no-op if already applied) + a `connect()` context manager (WAL, `foreign_keys=ON`, autocommit `isolation_level=None`).
- **`app/routes/`** — thin HTTP layer; all real logic is in `services`/`login_session`. `pages.py` renders Jinja templates from `app/templates/`; `api.py` handles form posts and the scrape/purchased JSON endpoints; `login.py` proxies to the login-session singleton.

### Scraper-path selection (important invariant)

`config.use_playwright()` is re-evaluated **on every scrape run** and returns true iff `data/storage_state.json` exists and is >200 bytes. So dropping in (or `mv`-ing away) that file flips the backend between authenticated/anonymous with no restart. `run_full_scrape()` opens **one** Playwright context for the whole run (chromium spin-up is expensive) and falls back to httpx if Playwright import/launch fails — it logs `Scraper path: playwright|httpx` at the top of each run.

### The "never clobber good data" rule (most important behavioural invariant)

A wishlist's membership (`wishlist_book`) is **replaced wholesale** inside `ingest_wishlist()` only on a *successful* scrape. When a scrape fails, we must NOT ingest an empty/partial list, or we'd wipe items the wishlist still has. The scrapers encode this with three exception types raised instead of returning a short list:

- `BotDetected` — a recognized block page on the **first** page. Two shapes, one chokepoint (`_classify_block_page`): the anti-automation stub (`_is_antibot_stub`: body < 30KB + captcha/automation marker) and Amazon's **503 "Dogs of Amazon" error page** (`_is_amazon_error_page`: `ref=cs_503`/`500_503.png`/"Sorry! Something went wrong!"). The 503 page is the sneaky one: it carries no pagination token, so unrecognized it makes pagination end mid-list looking exactly like a natural end-of-list — that forged end signal is what truncated wishlist 6 from 496 to 10 on 2026-08-19. Teach new block shapes to the classifier, not to the loops.
- `FetchFailed` — HTTP/network error, *or* anti-bot/zero-rows on a **later** page (partial pagination is treated as failure, not truncation).
- `LoginExpired` — Playwright only; saved session is logged out. Aborts the whole run (no point continuing with a dead session).

- `SuspiciousShrink` — raised by `ingest_wishlist()`, not by a scraper: the fetch succeeded but came back below `INGEST_SHRINK_FLOOR` (0.8) of the stored membership. Pagination can end early *without* erroring, and the ingest replaces membership wholesale, so a short-but-clean scrape silently drops everything it missed (2026-08-10: list 5 ingested 320 of 554; 2026-08-12: list 7 ingested 170 of 407). The first short scrape is refused and recorded in `wishlist.pending_shrink_count`; a **second consecutive** short scrape confirms the shrink is real and is accepted — but only if it **agrees** with the first (the two counts within `INGEST_SHRINK_FLOOR` of each other; two different truncation points are an unstable scrape, not a prune) — so a genuinely pruned list recovers within a day instead of stranding. Any normal-sized scrape clears the marker, and so does any scrape **failure** (`run_full_scrape`'s failure handlers call `_clear_pending_shrink`): "consecutive" means back-to-back completed scrapes.

`run_full_scrape()` catches each, marks that wishlist's count 0, advances progress, and leaves the prior DB state intact. Any page yielding zero rows or the anti-bot stub gets its raw HTML dumped to `data/diagnostics/<timestamp>_<label>.html` for selector debugging. **If you touch the scrapers, preserve this: failures raise, successes return the full list.**

⚠️ **The corollary nobody expects: a failed scrape makes the `/wishlists` row look healthier, not worse.** Preserving prior state means `previous_item_count`, the membership count *and* `last_scraped_at` all stay put, so a list bot-blocked for a week still renders a perfectly matched Previous/Current pair. Those two columns are a scrape-*size* sanity check, never a change log. The only column that moves is the age — hence the `stale` flag computed in `list_wishlists()`. Anything new that reports wishlist health must key off `stale_hours`, not off the counts.

### Pagination: end-of-list is not "no next link"

Amazon keeps issuing fresh `paginationToken`s well past the end of a wishlist, each re-serving rows already collected — so `_next_page_url()` never dries up, the `seen_urls` guard never matches (every token is unique), and dedupe-by-ASIN absorbs the repeats invisibly. Before this was fixed a 520-item list burned all 100 pages every night, ~75 of them pure duplicates; four lists doing that is ~300 wasted requests/day against a throwaway account, which is request budget spent buying anti-bot blocks. Two bounds, both in `config.py` and shared by **both** scrapers:

- **`MAX_STALE_PAGES`** (3) — stop after N consecutive pages **full of rows already held**. This is the real end-of-list signal; the counter resets on any page that adds something. Pages with **zero rows** are a different phenomenon (soft-block or selector drift — end-of-list pages HAVE rows) and are counted separately by `_PaginationTracker` (in `scraper.py`, shared by both loops): N consecutive of them raises `FetchFailed`, and a zero-row **first** page raises immediately in both scrapers.
- **`MAX_PAGES_PER_WISHLIST`** (100) — the hard budget. Exiting on it *while a next page is still offered* means we hold a prefix, so `_check_pagination_complete()` (in `scraper.py`, imported by the Playwright path) raises `FetchFailed`. Reaching the cap is never a successful scrape.

### Pacing (anti-bot)

`run_full_scrape()` paces wishlist starts to at most one per `SCRAPE_PER_WISHLIST_SECONDS` (default 3600s) and jitters per-page requests by `REQUEST_DELAY_MIN..MAX`. During the pacing gap, progress shows `waiting=true` + `next_starts_at`. The gap is computed from the **wall-clock** `last_started_at` (persisted), not a monotonic clock, so it's honoured across a restart. Set `WISHLIST_PER_LIST_SECONDS=0` to disable pacing for one-off local testing. Blocked pages get bounded in-place retries via `_block_retry_delay` (shared policy in scraper.py): the 503 error page is a transient and retries up to `WISHLIST_503_RETRIES`; the anti-automation stub retries at most once and only mid-list — never on page 1, where it means the visit was refused. `run_full_scrape` orders each run **most-dated first** (`_scrape_order`: sort by `last_scraped_at`, falling back to `added_at` for never-scraped lists) — blocks cluster by hour and the 00:00 slot is the safest, so the list that most needs a scrape gets it; yesterday's failure is today's stalest and is promoted automatically (this replaced the blind daily rotation on 2026-08-21). Resume keeps the persisted order.

### Resume after restart (progress persistence)

A full run takes hours (1 list/hour), so it overlaps `apt-daily-upgrade`; a security upgrade to a linked lib (e.g. `libssl`) makes `needrestart` restart the service mid-scrape. To survive that, `_progress` is mirrored to `data/scrape_progress.json` on **every** `_progress_update()` (atomic tmp+`os.replace`), including the remaining-wishlist queue `pending_ids` and `last_started_at`. On startup `resume_if_interrupted()` (called from `lifespan`) reloads the file and, if `pending_ids` is non-empty and the run is younger than `RESUME_MAX_AGE_SEC`, relaunches `run_full_scrape(resume=True)` in a daemon thread to scrape **only** the unfinished lists. Invariant making `pending_ids` a reliable "was interrupted" signal: a normal finish drains it via `_complete_wishlist()`, and a `LoginExpired` abort clears it — so only an abrupt process death leaves it populated. Don't increment `done`/`items_total` by hand; route per-wishlist completion through `_complete_wishlist()` so the queue and counters stay in sync.

### "Update Owned Books" progress (`owned_update.py`)

The Settings tab's button and the monthly cron share `trigger_owned_update()`, which runs the operation in a daemon thread behind a lock and narrates it into the same `_STATUS` dict the page reads — `GET /api/owned/status` is that dict, polled once a second for the bar and the activity window (`app/templates/settings.html`). Three rules keep the bar honest:

- **`step` counts *completed* steps and `_phase()` banks the previous one on entry**, so each step needs exactly one call and the count can never run ahead of the work; `_run()` sets `step = total_steps` on success, which is what lands the bar on 100%. `_total_steps()` is derived from `GRIMMORY_LIBRARIES` (5 fixed steps + one per library), so the bar is **determinate from the first paint** — add or remove a `_phase()` call and you must move that number with it, or the bar over/undershoots.
- **The long middle of the run is not ours.** `build_grimmory_db.build()` takes an optional `on_progress(kind, msg)` (`"phase"` advances, `"note"` only logs) which `_relay` adapts; it is the only reason the per-library fetches show up at all. Both CLI callers leave it unset, so the script's behaviour is unchanged.
- **The log is capped and drops the oldest lines**, so a client must redraw it rather than append by index — and `owned_update_status()` hands back a *copy* of the list, because the worker appends to it while the response is being serialised.

Unlike the scrape there is **no on-disk mirror and no resume**: a run is minutes, so a restart mid-run just loses the commentary. Don't add one without also deciding what a half-applied run means — `_mark_owned_purchased()` has already committed by the time the deals refresh runs.

### In-app login stack (`login_session.py`)

The Login tab logs into a **separate, throwaway** Amazon account whose session powers the authenticated scraper. `LoginSessionManager` is a lock-guarded singleton allowing one session at a time. Start spawns, in order: `Xvfb` (virtual display) → Playwright-driven **headful** Chromium on that display → `x11vnc` → `websockify` (wraps VNC as a WebSocket and serves the bundled noVNC client at `WISHLIST_VNC_PORT`). The browser embeds noVNC in an iframe; the user logs into Amazon by hand. Save calls `context.storage_state(path=…)` writing `data/storage_state.json` atomically (tmp + `os.replace`, chmod 0600); teardown kills all subprocesses. A watchdog thread tears the stack down after `WISHLIST_LOGIN_IDLE_TIMEOUT` idle (the page sends heartbeats while active). Note: `DISPLAY` must be set in `os.environ` *before* `sync_playwright().start()` — the driver forks and captures env at that moment.

### Mirror mode (`WISHLIST_ROLE=primary|secondary`)

Two instances, one at each location, but only **one may scrape** — two IPs hitting the same throwaway account is the traffic pattern all the pacing above exists to avoid. A secondary pulls the primary's data into its own SQLite (`app/sync.py` holds both ends of the wire so the payload formats can't drift; `app/sync_client.py` is the pull loop; `app/routes/sync.py` is the HTTP surface). No auth, matching the rest of the app — the export endpoints serve the whole DB, so port 9060 must be firewalled to the peer.

Five invariants. A change that breaks one of these breaks the mirror *silently*:

1. **`price_snapshot` is append-only with a monotonic id, and SQLite is single-writer.** Nothing ever updates or deletes a snapshot or a book (the only `DELETE`s are `services.py`'s `remove_wishlist` and `ingest_wishlist`). So a reader that sees `MAX(id) = M` has necessarily seen every row `<= M` — there is no allocated-but-uncommitted gap — which makes `id > since AND id <= M ORDER BY id` a gap-free window regardless of what the primary does concurrently. **A retention/purge job on `price_snapshot`, or a second process writing the DB, destroys this and the sync goes quietly wrong.**
2. **The cursor is `MAX(price_snapshot.id)` in the database, never a file.** `data/sync_state.json` is advisory telemetry. A file cursor and the rows it describes are two separate writes: written after the commit it replays a page (harmless), written before it skips one permanently (silent, unrecoverable).
3. **A secondary must never insert a local snapshot** — enforced in `ingest_wishlist` (raises `MirrorReadOnly`), not at the routes, because `run_full_scrape` has three callers and `ingest_wishlist` is the only function in the app that writes `price_snapshot`. Applying mirrored rows with explicit ids pushes `sqlite_sequence.price_snapshot` to the mirrored max, so a *local* insert would take `max+1` — exactly the id the primary will next hand to a **different** row. `INSERT OR IGNORE` would then discard the real row while the watermark sailed past it: silent, permanent data loss. `sync._warn_id_collision` logs loudly if it ever happens.
4. **Apply order is fixed by the FKs** (`wishlist` → `book` → `wishlist_book`, then snapshots) **and snapshot pages go strictly ascending.** A partial sync is therefore always a truncated *prefix*, never a set with holes — which is what keeps `prev`-basis drop math honest, since both `_LATEST_BASE`'s `prev` CTE and `price_drop_history` derive their baseline from "the previous `observed_at`". A hole would fabricate a price drop; a short tail merely shows older prices and the next sync fills it in. `export_catalog()` needs its explicit `BEGIN`/`COMMIT` for the same reason — `db.connect()` is `isolation_level=None`, so without it the four reads are four snapshots and can disagree.
5. **The wholesale catalog replace is "never clobber good data" applied to sync**, so the shrink guard is mandatory, and a refused *or* failed catalog aborts the whole run (fetching snapshots for books that were never applied just takes an FK error mid-page). There is a second guard beside it: a `max_snapshot_id` *below* our own means the source's DB was rebuilt or the peer changed, and is refused outright — left alone, `since_id=<our max>` returns nothing forever and the mirror freezes on stale data behind a green "sync OK".

The secondary syncs on a **daily cron** (`SYNC_HOUR`/`SYNC_MINUTE`, default 08:00 local) plus once at startup — not an interval. The hour has to sit past the end of the primary's run: the primary starts at `SCRAPE_HOUR` and paces one list per `SCRAPE_PER_WISHLIST_SECONDS`, so an N-list run ends around `SCRAPE_HOUR + N` hours, and any list scraped after the sync fires simply lands on the next day's sync. That is a freshness lag, never an inconsistency — a sync is always a coherent prefix (invariant 4).

One bug this exposed and fixed: `_now()` writes naive server-**local** time, so a mirror comparing `last_scraped_at` against its own clock got an age off by the timezone offset — and where it was behind the primary the age went negative and `stale` never fired again, disabling the only honest health column on `/wishlists`. The catalog therefore carries `source_now`, and `list_wishlists(now=...)` takes the primary's clock (see `routes/pages.py:_mirror_now`).

### Read-side queries & price math

The page views (`deals`, `all_books_by_price`, `no_price_books`, `price_drop_history`, `purchased_books`) all build off snapshots in `price_snapshot` (append-only). The shared `_LATEST_BASE` CTE pulls the latest snapshot per ASIN plus the previous price and the all-time high, joined to `book` and `wishlist_book` so only books **currently on a wishlist** appear (purchased books are the exception — they show regardless of membership). Drop math (`_row_to_book`) computes dollar/percent drop against a **basis**: `prev` (previous observed price) or `list` (Amazon's strikethrough/list price), selected per-request via the `basis` query param. Prices are stored as integer cents throughout; only format to dollars at the template boundary.

**Clickable sort headings** — every deal/book listing page sorts by any column via `?sort=<col>&dir=asc|desc`. The routes map the sort key to a BookRow getter in `services.sort_book_rows` (its `_SORT_GETTERS`; `None` sorts last, direction just flips asc/desc) and a per-page default-direction map in `routes/pages.py` (the first key is that page's default sort; `_sort_dir`/`_sort_context` normalize the incoming params and build the per-column `sort_links` the headers use, preserving the active filters and `per_page`). Sorting happens on the **full list before pagination**, so every page is consistently ordered. Add a sortable column by adding a key to `_SORT_GETTERS` (services.py) *and* to the page's defaults map (pages.py); the templates call the shared `_sort_header.html` `th()` macro, so no template change is needed for an existing column — only a new column in the table needs its own `th()` call. The BookBub tab sorts through `deals_db.sort_deals` (title/author/price/original/stars/date/category) rather than `sort_book_rows`, since its rows are `current_deals` dicts, not `BookRow`s; keep the two sort implementations in sync.

**BookBub deal categories** (`app/categorize.py`) are decided in two places on purpose: the verify pass runs **inside the `wlvpn` netns**, where the LAN (and so the LLM gateway) is unreachable, so it only stores the raw Amazon list (`deal.amazon_categories`) and applies the pure keyword rules (`classify_from_amazon`); anything undecided stays NULL and the **host-side** `scripts/classify_deals.py` (run by `scripts/finish_deals.py`, step 3 of `bookbub_daily.py`) retries with the LLM fallback. The same split applies to prices: the verify pass calls `read_page(defer_llm=True)` and **never calls the LLM** (a call from the netns would hang to `LLM_TIMEOUT`); a selector miss parks the page text in `deal.llm_pending_text` and `finish_deals.py` resolves it on the host after the verify unit (and its tunnel) has stopped. Keep `classify_from_amazon` network-free. **"Unlikely" is a tag, not a category**: `categorize.UNLIKELY_RULES` (billionaire / mafia / collection — the user adds criteria over time) is matched at *read time* in the `/bookbub-deals` route over the stored title, description and Amazon categories, so a book keeps its genre and also shows the tag, `?category=Unlikely` filters on the tag, and a rule edit applies on the next page load with nothing stored, mirrored or reclassified. Rule order matters (first match wins — a specific phrase must sit above the generic word it contains); after changing rules, `classify_deals.py --reclassify` re-decides from the stored lists with no Amazon traffic.

### Reddit tab (`app/reddit.py`)

Add a Reddit post and the app lists the amazon.com books it links that the user does not own. Four rules:

- **Ownership is decided at read time** (`list_posts` → `ownership`): the wishlist `purchased` flag by ASIN, then `deals_db._is_owned` against `grimmory.db` (index cached by file mtime). Only title, author and their source are stored, so never add an `owned` column; it would go stale on the next Grimmory update.
- **Amazon is the last resort for metadata.** `_known_metadata` tries the wishlist `book` table, earlier Reddit lookups and BookBub `deal` rows before any request. Product-page fetches are jittered by `REQUEST_DELAY_MIN..MAX`, and the first `_classify_block_page` hit stops Amazon requests for the rest of that run. Short links (`amzn.to`, `a.co`) are resolved from the redirect `Location` header only; the Amazon page is never loaded.
- **The context comes from the line above.** r/ebookdeals writes `Title by Author on 1984-05-01` and puts the store buttons `(Amazon) (Apple) (B&N)…` on the next line. `_contexts` and `_anchor_context` skip store-only text (`_is_generic`) and fall back to the nearest preceding real line; `guess_from_context` parses it when Amazon cannot be asked. Its Amazon button is an ISBN **search** link (`smile.amazon.com/s?k=978…`), not `/dp/`: `isbn_from_url` keeps the ISBN-13 as the row's identifier, the preceding line names the book with no request, and only a context-less ISBN is looked up (via its ISBN-10, the print ASIN). Two adjacent links are co-authors and get a comma between them. `_merge_same_books` folds a comment's Kindle link into the post's ISBN row for the same book (title+author by the library rule).
- **Never clobber, again:** a re-fetch that yields no links marks the post `error` and keeps its `reddit_book` rows. A successful one replaces them in one transaction.

Primary-only (the route 403s on a mirror and the nav hides the tab) because it sends requests to Amazon. The tables are not in the sync payload. A post is added by link, by pasted page source, or both: a link is fetched, a source is read as is (Reddit may refuse the server), and with both the two are read together -- a refused fetch then falls back to the source and says so on the post. A source alone is keyed by the post URL it names (`post_url_from_source`), and `normalise_post_url` drops the title slug, so link and source land on the same row; a paste naming no post gets a `pasted:<hash>` key and is never fetched.

### UI: the Bauhaus Geometric design system (`app/static/style.css`)

One stylesheet, no build step, no framework. It opens with a `:root` token block
-- palette, type scale, spacing, rule weights, geometry, motion -- and every rule
below it is built only from those tokens. **Never hard-code a colour or a size in
a component**; add or reuse a token. `scripts/_css_check.py` enforces exactly
that (it fails on a hex/rgb literal or a raw px/rem outside `:root`), plus that
every `var(--x)` resolves and every class a template emits has a rule.

What the system is made of, and the three traps in it:

- **Dark mode swaps `--paper` and `--ink` and nothing else** -- the primaries are
  identical in both themes. So text sitting *on* a coloured block cannot use
  `--ink`/`--paper`: it would invert with the theme and lose contrast. Those
  cases use the pinned `--ink-fixed` / `--paper-fixed` pair (yellow always takes
  ink text, red/blue/green always take paper text).
- **`[hidden] { display: none !important }` near the top is load-bearing.** Any
  `display` a component sets out-specifies the UA's `[hidden]` rule, so the
  panels the templates start hidden (`#scrape-progress`, `#owned-progress`,
  `#owned-log`, `#vnc-wrap`) would otherwise render on every page load.
- **`#owned-summary` is an id**, because the poller addresses it, so the state
  rules that colour its left square (`.owned-running` / `.owned-ok` /
  `.owned-error`) are written as `#owned-summary.owned-error` to match that
  specificity. A bare class there silently loses and every state looks like the
  default blue.

No gradients, shadows, tints or transparency: `opacity` is not how a state is
expressed here. Disabled is "outlined and dashed", de-emphasis is a colour
change, and the indeterminate progress bar is a hard-stop colour band (flat
blocks) sliding along the track, not a fade. Lines are 2px minimum, with one
deliberate exception noted in the Tables section: 1px row rules inside an
already-bordered table read as grid lines rather than hairline decoration.

The favicon in `base.html` is an inline SVG data URI, which cannot read a custom
property -- it is the only place outside `:root` that names a colour, and the
comment there says so. Change it together with `--red`/`--blue`.

## Conventions & gotchas

- **Prices are integer cents** end to end (`*_price_cents`). `_to_cents()` is the only parser.
- **`availability`** is exactly one of `available` | `kindle_unavailable` | `page_404` (see `models.Availability`). `/books` and `/deals` show only `available`; `/no-price` splits the other two.
- **Amazon DOM drift is expected.** If scrapes return 0 items *without* a bot-block status, the selectors in `scraper.py` (`_parse_item_row`, the `NEXT_TOKEN_PATTERNS`/`LEK_TOKEN_RE` pagination tokens) are stale — check `data/diagnostics/` and update them there; the Playwright path inherits the fix automatically.
- **systemd hardening is deliberately soft** (`amazon-wishlist.service`): `PrivateTmp=false`, `ProtectSystem=false` because Chromium's multi-process model (zygote/crashpad, shared `/tmp` sockets) breaks under the stricter settings. Don't "harden" these without testing the Login flow and a Playwright scrape end to end.
- The `PLAYWRIGHT_HOST_PLATFORM_OVERRIDE=ubuntu24.04-x64` env in the service file is a workaround for Playwright's OS-version gate on newer Ubuntu — see README troubleshooting before removing it.
- The `data/` dir (DB, logs, `storage_state.json`, `diagnostics/`, chromium profile) is gitignored and preserved across deploys; never commit it.
