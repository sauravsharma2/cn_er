"""China direct entries - native-name matching against the CN pool.

Steps
  1. Fetch entries (SQL or file) + encoding fix
  2. Build simplified_chinese_name and the match key for every entry
  3. Scan the pool in batches: exact match (all keys) + fuzzy match (Chinese keys,
     same length, 1-2 different characters) in the same scan
  4. Fuzzy kept only where no exact match; ex-id dedupe (CN123 beats CN123!);
     Original vs Original on the entries left over
  5. Fetch full rows for the matched pool ids; simplified + pinyin names
  6. Build sheets: Entries, Propositions, Unique_Matches, Multiple_Matches,
     Original_vs_Original, NoMatch; add LinkType + OwnershipLink to the pair sheets
  7. Write the workbook

Usage (project root, venv active)
  python main.py                                     full run from SQL Server
  python main.py --limit 1000                        first 1000 entries
  python main.py --ids-file ids.txt                  selected entries via #TempIds
  python main.py --skip-ownership                    no Links / UO_links fetch
  python main.py --skip-fuzzy                        exact match only
  python main.py --input sample/entries.csv --pool-file sample/pool.csv    offline test
"""
import argparse
import logging
import sys
import time
from pathlib import Path

import pandas as pd

from src.code.get_cases import get_cases
from src.code.match_key import display_name, make_key
from src.code.match_output import build_sheets, to_block, write_workbook
from src.code.matcher import load_pool_rows, match_against_pool, match_originals
from src.code.ownership import apply_ownership
from src.code.text_utils import to_pinyin
from utils import config

log = logging.getLogger("main")


def _args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", help="entries CSV/Excel instead of SQL (offline test)")
    ap.add_argument("--pool-file", help="pool CSV/Excel instead of SQL (offline test)")
    ap.add_argument("--ids-file", help="text file, one entry id per line")
    ap.add_argument("--limit", type=int, help="keep only the first N entries")
    ap.add_argument("--batch-size", type=int, help="pool rows per batch (default from config)")
    ap.add_argument("--output", help="output .xlsx path")
    ap.add_argument("--skip-ownership", action="store_true", help="don't fetch ownership links")
    ap.add_argument("--skip-fuzzy", action="store_true", help="exact match only")
    return ap.parse_args()


def _names(df: pd.DataFrame, label: str) -> pd.DataFrame:
    """simplified_chinese_name + pinyin_name for one frame."""
    if df.empty:
        return df.assign(simplified_chinese_name=pd.Series(dtype=object),
                         pinyin_name=pd.Series(dtype=object))
    t = time.perf_counter()
    df = df.copy()
    if "_display" in df.columns:
        df["simplified_chinese_name"] = df["_display"]
    else:
        df["simplified_chinese_name"] = df["native_name"].map(display_name)
    df["pinyin_name"] = df["simplified_chinese_name"].map(to_pinyin)
    log.info("[5] %s: simplified + pinyin for %s names (%.1fs)", label,
             f"{df['simplified_chinese_name'].notna().sum():,}", time.perf_counter() - t)
    return df


def run(a) -> int:
    t0 = time.perf_counter()
    if a.limit:
        config.TEST_LIMIT = a.limit
    if a.batch_size:
        config.POOL_BATCH_SIZE = a.batch_size
    if a.skip_fuzzy:
        config.FUZZY_ENABLED = False
        log.info("[0] --skip-fuzzy: exact match only")

    # ---- 1. entries
    log.info("[1] Fetching entries...")
    ids = None
    if a.ids_file:
        ids = [l.strip() for l in Path(a.ids_file).read_text(encoding="utf-8").splitlines() if l.strip()]
        log.info("[1] %s ids read from %s", f"{len(ids):,}", a.ids_file)
    entries = get_cases(a.input, ids=ids)
    log.info("[1] Entries fetched: %s rows", f"{len(entries):,}")
    if entries.empty:
        log.warning("[1] No entries returned - nothing to do.")
        return 0
    entries = entries.drop_duplicates(subset=["id"]).reset_index(drop=True)

    # ---- 2. match keys
    log.info("[2] Building match keys...")
    entries["_display"] = entries["native_name"].map(display_name)
    keys = entries["_display"].map(make_key)
    entries["_key"] = keys.str[0]
    entries["_kind"] = keys.str[1]
    kinds = entries["_kind"].value_counts()
    log.info("[2] Match keys: chinese=%s | english=%s | generic (skipped)=%s | blank (skipped)=%s",
             *(f"{kinds.get(k, 0):,}" for k in ("chinese", "english", "generic", "blank")))

    # ---- 3 + 4. pool scan (exact + fuzzy), ex-id dedupe, original vs original
    log.info("[3] Scanning the pool in batches of %s...", f"{config.POOL_BATCH_SIZE:,}")
    pairs, pool_ids = match_against_pool(entries, pool_file=a.pool_file)
    matched = set(pairs["OriginalId"])
    log.info("[4] Pool pairs after dedupe: %s | entries matched: %s | pool ids matched: %s",
             f"{len(pairs):,}", f"{len(matched):,}", f"{len(pool_ids):,}")
    orig_pairs = match_originals(entries, exclude=matched)

    # ---- 5. names for entries + matched pool rows
    pool_rows = load_pool_rows(pool_ids, pool_file=a.pool_file)
    missing = set(pool_ids) - set(pool_rows["id"])
    if missing:
        log.warning("[5] %s matched pool ids not found on re-fetch; their columns will be blank",
                    f"{len(missing):,}")
    entries_named = _names(entries, "Entries")
    pool_named = _names(pool_rows, "Matched pool")

    # ---- 6. sheets + ownership
    reason = {}
    for i, kind in zip(entries["id"], entries["_kind"]):
        if i not in matched:
            reason[i] = {"blank": "blank_native_name", "generic": "generic_name"}.get(kind, "no_match")
    sheets = build_sheets(to_block(entries_named), to_block(pool_named), pairs, orig_pairs, reason)

    if a.pool_file or a.skip_ownership:
        log.info("[6] Ownership skipped (%s): rows get 'No ownership data'",
                 "offline test" if a.pool_file else "--skip-ownership")
        sheets = apply_ownership(sheets, ownership={})
    else:
        sheets = apply_ownership(sheets)

    # ---- 7. write
    out = Path(a.output) if a.output else Path(getattr(config, "MATCH_OUTPUT_FILE",
                                                       config.OUTPUT_DIR / "china_direct_entries_matches.xlsx"))
    write_workbook(sheets, out)

    m, s = divmod(time.perf_counter() - t0, 60)
    h, m = divmod(m, 60)
    log.info("[DONE] %s in %dh %dm %.0fs", out, h, m, s)
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S", stream=sys.stdout)
    try:
        sys.exit(run(_args()))
    except Exception:
        log.exception("[ERROR] run failed")
        sys.exit(1)
