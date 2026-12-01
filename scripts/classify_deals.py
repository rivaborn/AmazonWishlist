#!/usr/bin/env python
"""Sort BookBub deals into one category each (host-side pass, no Amazon traffic).

The nightly verify pass (``scripts/verify_deals.py``) reads each deal's Amazon
page, stores its raw category list in ``deal.amazon_categories`` and applies
the keyword rules (``app.categorize.classify_from_amazon``). That pass runs
inside the VPN namespace, where the LLM gateway is unreachable, so a deal the
rules could not place keeps ``category`` NULL. This script finishes the job on
the host: for each such deal it re-runs the rules on the stored categories and
then asks the local LLM (``LLM_MODEL`` / ``LLM_BASE_URL``) to choose from the
fixed list using the title, author, description and Amazon categories.

``scripts/bookbub_daily.py`` runs it as step 3 after the verify pass; it is
also safe to run by hand at any time (e.g. after changing the rules, with
``--reclassify``).

Usage (from the repo root):

    python scripts/classify_deals.py [--db PATH] [--limit N] [--rules-only] [--reclassify]

Options:
    --db          Deals database (default: DEALS_DB = data/deals.db).
    --limit       Classify at most N deals.
    --rules-only  Never call the LLM (rules over the stored Amazon categories only).
    --reclassify  Re-decide every non-hidden deal, not only undecided ones. A deal
                  the new pass cannot place keeps its previous category.

Exit codes: 0 = success; 1 = error.
"""
from __future__ import annotations

import argparse
import logging
import sqlite3
import sys
from pathlib import Path

# `python scripts/classify_deals.py` puts scripts/ on sys.path[0], so make the
# repo root importable the same way a caller at the root would have it.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import categorize, deals_db  # noqa: E402
from app.config import DEALS_DB, LLM_MODEL  # noqa: E402

log = logging.getLogger("classify_deals")


def classify_deals(db: str | Path, *, limit: int | None = None, rules_only: bool = False,
                   reclassify: bool = False, model: str | None = None,
                   verbose: bool = False) -> dict:
    """Classify the selected deals in ``db``; commits per row.

    Returns ``{"seen", "rules", "llm", "none", "changed"}`` counts. ``model``
    defaults to ``LLM_MODEL``; ``rules_only`` disables the LLM entirely.
    """
    model = None if rules_only else (model if model is not None else LLM_MODEL)
    summary = {"seen": 0, "rules": 0, "llm": 0, "none": 0, "changed": 0}
    conn = deals_db.connect(db)
    try:
        deals_db.ensure_schema(conn)
        rows = deals_db.unclassified_deals(conn, limit=limit, include_classified=reclassify)
        for r in rows:
            summary["seen"] += 1
            cat, source = categorize.classify(
                r["title"], r["author"], r["description"], r["amazon_categories"], model
            )
            summary[source] += 1
            if cat and cat != r["category"]:
                deals_db.update_category(conn, r["id"], None, cat)
                conn.commit()
                summary["changed"] += 1
            if verbose:
                print(f"id={r['id']} {source:5} {cat or categorize.UNCATEGORIZED:28} "
                      f"{(r['title'] or '')[:60]}")
    finally:
        conn.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sort BookBub deals into one category each.")
    ap.add_argument("--db", type=Path, default=DEALS_DB,
                    help=f"Deals database (default: {DEALS_DB}).")
    ap.add_argument("--limit", type=int, default=None, help="Classify at most N deals.")
    ap.add_argument("--rules-only", action="store_true", help="Never call the LLM.")
    ap.add_argument("--reclassify", action="store_true",
                    help="Re-decide every non-hidden deal, not only undecided ones.")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not args.db.exists():
        print(f"ERROR: deals database not found: {args.db}", file=sys.stderr)
        return 1
    try:
        s = classify_deals(args.db, limit=args.limit, rules_only=args.rules_only,
                           reclassify=args.reclassify, verbose=True)
    except sqlite3.Error as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    llm = "off" if args.rules_only or not LLM_MODEL else LLM_MODEL
    print(f"classified {s['seen']} deal(s): {s['rules']} by rules, {s['llm']} by LLM ({llm}), "
          f"{s['none']} undecided; {s['changed']} updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
