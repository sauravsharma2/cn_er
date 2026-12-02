"""Matching of the entries against the CN pool, batch by batch.

One scan of the pool does both passes:
    exact : pool key == entry key                         -> score 100, char_difference 0
    fuzzy : Chinese keys only, same location + legal form, 1-2 different characters
            in the core name (see fuzzy.py)
Fuzzy pairs are kept only for entries with no exact match, and per entry only the
highest score (fewest differences); ties are all kept. Everything else in a
batch is discarded, so memory stays flat however large the pool is.
"""
import logging
import time
from pathlib import Path

import pandas as pd

from src.code.encoding_fix import decode_bytes
from src.code.fuzzy import FuzzyIndex, score
from src.code.get_cases import _fix_encoding, _rename, clean_columns
from src.code.match_key import display_name, make_key
from src.db_connexion.data_extraction import connect_db, fetch, load_query
from utils import config

log = logging.getLogger(__name__)

PAIR_COLS = ["OriginalId", "MatchedId", "score", "char_difference"]


# ---------------------------------------------------------------- pool batches
def _sql_batches(batch_size: int):
    """Yield (batch_no, [(id, native_bytes), ...]) from SQL Server."""
    sql = load_query(config.POOL_BATCH_QUERY)
    conn = connect_db()
    try:
        cur = conn.cursor()
        last_id, batch_no = "", 0
        while True:
            batch_no += 1
            t = time.perf_counter()
            cur.execute(sql, batch_size, last_id)
            rows = cur.fetchall()
            log.info("[3] Pool batch %d fetched: %s rows after id '%s' (%.1fs)",
                     batch_no, f"{len(rows):,}", last_id, time.perf_counter() - t)
            if not rows:
                break
            yield batch_no, [(r[0], r[1]) for r in rows]
            last_id = str(rows[-1][0])
            if len(rows) < batch_size:
                break
    finally:
        conn.close()


def _read_file(path: str) -> pd.DataFrame:
    p = Path(path)
    df = (pd.read_excel(p, dtype=str) if p.suffix.lower() in (".xlsx", ".xls")
          else pd.read_csv(p, dtype=str, encoding="utf-8-sig"))
    df = df.rename(columns=lambda c: str(c).strip().lower().replace(" ", "_"))
    if "nativename" in df.columns and "native_name" not in df.columns:
        df = df.rename(columns={"nativename": "native_name"})
    return df


def _file_batches(path: str, batch_size: int):
    """Same as _sql_batches but from a CSV/Excel file (offline tests)."""
    df = _read_file(path)
    rows = list(zip(df["id"], df["native_name"]))
    for i in range(0, len(rows), batch_size):
        chunk = rows[i:i + batch_size]
        log.info("[3] Pool batch %d read from file: %s rows", i // batch_size + 1, f"{len(chunk):,}")
        yield i // batch_size + 1, chunk


# ---------------------------------------------------------------- matching
def match_against_pool(entries: pd.DataFrame, pool_file: str | None = None) -> tuple:
    """
    entries must carry columns id, _key and _kind.

    Returns (pairs, pool_ids):
        pairs    DataFrame OriginalId / MatchedId / score / char_difference,
                 exact + fuzzy, after the ex-id dedupe
        pool_ids sorted list of matched pool ids
    """
    keyed = entries.dropna(subset=["_key"])
    key_to_ids = keyed.groupby("_key")["id"].apply(list).to_dict()
    chinese_keys = (keyed.loc[keyed["_kind"] == "chinese", "_key"].unique()
                    if getattr(config, "FUZZY_ENABLED", True) else [])

    t = time.perf_counter()
    fuzzy = FuzzyIndex(chinese_keys,
                       min_len=getattr(config, "FUZZY_MIN_LEN", 4),
                       long_len=getattr(config, "FUZZY_LONG_LEN", 6))
    log.info("[3] Exact index: %s keys | fuzzy index: %s Chinese keys, %s signatures (%.1fs)",
             f"{len(key_to_ids):,}", f"{len(fuzzy):,}", f"{len(fuzzy.index):,}",
             time.perf_counter() - t)

    batch_size = getattr(config, "POOL_BATCH_SIZE", 2_500_000)
    batches = _file_batches(pool_file, batch_size) if pool_file else _sql_batches(batch_size)

    # fuzzy is kept best-only while scanning: per entry, only the candidates with the
    # fewest differences (= highest score) survive; ties are all kept
    exact, total_rows, t_all = [], 0, time.perf_counter()
    has_exact = set()
    best = {}                                   # oid -> [min_diff, {pid: score}]
    for batch_no, rows in batches:
        t = time.perf_counter()
        n_exact = n_fuzzy = 0
        for pid, raw in rows:
            if pid is None:
                continue
            pid = str(pid).strip()
            if pid[3:4] == "*":                 # never a direct entry on the pool side
                continue
            native, _flag = decode_bytes(raw)
            key, kind = make_key(display_name(native))
            if key is None:
                continue
            for oid in key_to_ids.get(key, ()):
                if oid != pid:
                    exact.append((oid, pid, 100.0, 0))
                    has_exact.add(oid)
                    n_exact += 1
            if kind == "chinese" and fuzzy.lengths:
                for other, diff in fuzzy.lookup(key):
                    sc = score(len(key), diff)
                    for oid in key_to_ids[other]:
                        if oid == pid or oid in has_exact:
                            continue
                        cur = best.get(oid)
                        if cur is None or diff < cur[0]:
                            best[oid] = [diff, {pid: sc}]
                        elif diff == cur[0]:
                            cur[1][pid] = sc
                        else:
                            continue
                        n_fuzzy += 1
        total_rows += len(rows)
        log.info("[3] Pool batch %d: %s rows -> exact %s, fuzzy (best so far) %s | running total "
                 "exact %s, entries with fuzzy %s, %s pool rows (%.1fs)", batch_no, f"{len(rows):,}",
                 f"{n_exact:,}", f"{n_fuzzy:,}", f"{len(exact):,}", f"{len(best):,}",
                 f"{total_rows:,}", time.perf_counter() - t)

    log.info("[3] Pool scan done: %s rows in %.1f min", f"{total_rows:,}",
             (time.perf_counter() - t_all) / 60)

    ex = pd.DataFrame(exact, columns=PAIR_COLS).drop_duplicates(subset=["OriginalId", "MatchedId"])
    # fuzzy only for entries without any exact match (an exact match can arrive in a
    # later batch than the fuzzy one, so filter again here)
    fz = pd.DataFrame([(oid, pid, sc, d) for oid, (d, cands) in best.items() if oid not in has_exact
                       for pid, sc in cands.items()], columns=PAIR_COLS)
    log.info("[4] Fuzzy (highest score only, ties kept): %s pairs for %s entries "
             "(%s entries dropped: they have an exact match)", f"{len(fz):,}",
             f"{fz['OriginalId'].nunique():,}", f"{sum(1 for o in best if o in has_exact):,}")

    df = dedupe_ex_ids(pd.concat([ex, fz], ignore_index=True))
    return df, sorted(df["MatchedId"].unique().tolist())


def dedupe_ex_ids(pairs: pd.DataFrame) -> pd.DataFrame:
    """
    When one OriginalId matches both CN123 and CN123! keep the current id.
    An ex-id ('!') with no current counterpart is kept.
    """
    if pairs.empty:
        return pairs.reset_index(drop=True)
    work = pairs.copy()
    work["_base"] = work["MatchedId"].str.rstrip("!")
    work["_is_ex"] = work["MatchedId"].str.endswith("!")
    before = len(work)
    work = (work.sort_values(["OriginalId", "_base", "_is_ex", "char_difference"], kind="stable")
                .drop_duplicates(subset=["OriginalId", "_base"], keep="first"))
    log.info("[4] Ex-id dedupe: %s pairs -> %s (%s ex-ids dropped)",
             f"{before:,}", f"{len(work):,}", f"{before - len(work):,}")
    return work[PAIR_COLS].sort_values(["OriginalId", "MatchedId"]).reset_index(drop=True)


# ---------------------------------------------------------------- matched pool rows
def load_pool_rows(ids: list, pool_file: str | None = None) -> pd.DataFrame:
    """Full rows (id, name, native_name, nrlinks) for the matched pool ids."""
    if not ids:
        return pd.DataFrame(columns=["id", "name", "native_name", "nrlinks", "encoding_flag"])
    if pool_file:
        df = _read_file(pool_file)
        df = df[df["id"].isin(set(ids))]
        from_sql = False
    else:
        log.info("[5] Fetching full rows for %s matched pool ids via #TempIds", f"{len(ids):,}")
        df = fetch(config.POOL_BY_IDS_QUERY, ids=ids)
        from_sql = True

    df = clean_columns(_fix_encoding(_rename(df), from_sql))
    log.info("[5] Matched pool rows loaded: %s", f"{len(df):,}")
    return df.drop_duplicates(subset=["id"]).reset_index(drop=True)


# ---------------------------------------------------------------- original vs original
def match_originals(entries: pd.DataFrame, exclude: set) -> pd.DataFrame:
    """Entries not in `exclude` (the Unique + Multiple OriginalIds) matched among
    themselves on the exact key. One row per pair (id < matched id)."""
    pool = entries[~entries["id"].isin(exclude)].dropna(subset=["_key"])
    rows = []
    for _key, ids in pool.groupby("_key")["id"]:
        ids = sorted(set(ids))
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                rows.append((a, b, 100.0, 0))
    out = pd.DataFrame(rows, columns=PAIR_COLS)
    log.info("[4] Original vs Original: %s entries checked -> %s pairs (%s ids)",
             f"{len(pool):,}", f"{len(out):,}",
             f"{len(set(out['OriginalId']) | set(out['MatchedId'])):,}")
    return out
    
