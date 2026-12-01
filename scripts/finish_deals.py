#!/usr/bin/env python
"""Finish the BookBub verify pass on the host, after the VPN tunnel is down.

The nightly re-verify (``scripts/verify_deals.py``) runs inside the ``wlvpn``
network namespace, where the LLM gateway (a LAN service) is unreachable. So
that pass only downloads and saves; it never calls the LLM:

* a page whose price selectors missed is recorded ``unknown`` with its page
  text parked in ``deal.llm_pending_text``;
* each book's raw Amazon categories go to ``deal.amazon_categories``, with the
  keyword-rule decision (if any) in ``deal.category``.

This script completes the work sequentially, once that pass has exited:

1. **Prices** -- for each parked page, ask the LLM for the price
   (``amazon_price.llm_price_from_text``), re-classify the deal
   (``deals_db.classify_deal``: current / expired) and record it. The parked
   text is cleared either way; a price the LLM cannot read leaves the deal
   ``unknown``, which the next nightly pass re-checks anyway.
2. **Categories** -- ``classify_deals.classify_deals``: rules, then the LLM,
   for every deal still undecided.

``scripts/bookbub_daily.py`` runs it as step 3, after the verify unit (and the
tunnel with it) has stopped. Also safe to run by hand.

Usage (from the repo root):

    python scripts/finish_deals.py [--db PATH]

Exit codes: 0 = success; 1 = error.
"""
from __future__ import annotations

import argparse
import datetime
import logging
import sqlite3
import sys
from pathlib import Path

# `python scripts/finish_deals.py` puts scripts/ on sys.path[0]; make the repo
# root importable too, as for the other scripts.
_SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRIPTS.parent))
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from app import amazon_price, deals_db  # noqa: E402
from app.config import DEALS_DB, DEAL_STATUS_UNKNOWN, LLM_MODEL  # noqa: E402

import classify_deals  # noqa: E402

log = logging.getLogger("finish_deals")


def finish_prices(db: str | Path, *, model: str | None = None, read_price=None) -> dict:
    """Resolve every parked page's price with the LLM; commits per row.

    ``read_price(text, model) -> str | None`` is injectable for tests (default
    ``amazon_price.llm_price_from_text``). Returns ``{"pending", "resolved",
    "current", "expired", "unreadable"}`` counts. With no model configured the
    parked text is still cleared: nothing would ever read it.
    """
    model = LLM_MODEL if model is None else model
    read_price = read_price or amazon_price.llm_price_from_text
    out = {"pending": 0, "resolved": 0, "current": 0, "expired": 0, "unreadable": 0}
    conn = deals_db.connect(db)
    try:
        deals_db.ensure_schema(conn)
        for d in deals_db.llm_pending_deals(conn):
            out["pending"] += 1
            price = read_price(d["page_text"], model) if model else None
            status, _cents = deals_db.classify_deal(d["deal_price"], price)
            if price is not None and status != DEAL_STATUS_UNKNOWN:
                deals_db.mark_verified(
                    conn, d["id"], status=status, current_price=price,
                    at=datetime.datetime.now().isoformat(timespec="seconds"),
                )
                out["resolved"] += 1
                out[status] += 1
                log.info("id=%s price via LLM %s -> %s  %s", d["id"], price, status,
                         (d["title"] or "")[:60])
            else:
                out["unreadable"] += 1
            deals_db.set_llm_pending(conn, d["id"], None)
            conn.commit()
    finally:
        conn.close()
    return out


def finish(db: str | Path, *, model: str | None = None) -> dict:
    """Step 1 (prices) then step 2 (categories). Returns both summaries."""
    prices = finish_prices(db, model=model)
    log.info("prices: %d parked page(s), %d resolved by LLM (%d current, %d expired), "
             "%d left unknown", prices["pending"], prices["resolved"], prices["current"],
             prices["expired"], prices["unreadable"])
    cats = classify_deals.classify_deals(db, model=model)
    log.info("categories: %d undecided deal(s), %d by rules, %d by LLM, %d still undecided",
             cats["seen"], cats["rules"], cats["llm"], cats["none"])
    return {"prices": prices, "categories": cats}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Finish the BookBub verify pass on the host (LLM prices, then categories).")
    ap.add_argument("--db", type=Path, default=DEALS_DB,
                    help=f"Deals database (default: {DEALS_DB}).")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if not args.db.exists():
        print(f"ERROR: deals database not found: {args.db}", file=sys.stderr)
        return 1
    try:
        finish(args.db)
    except sqlite3.Error as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
