"""Matching workbook: Entries, Propositions, Unique_Matches, Multiple_Matches,
Original_vs_Original, NoMatch."""
import logging
import math
import re
import time

import pandas as pd

from utils import config

log = logging.getLogger(__name__)

# one block per side; the matched side repeats it with a "matched_" prefix
BLOCK = ["id", "name", "nativename", "simplified_chinese_name", "pinyin_name"]
PAIR_EXTRA = ["score", "char_difference", "NrLinks1", "NrLinks2"]

# enriched frame column -> block column
_SOURCE = {"id": "id", "name": "name", "native_name": "nativename",
           "simplified_chinese_name": "simplified_chinese_name", "pinyin_name": "pinyin_name",
           "nrlinks": "nrlinks"}

# openpyxl rejects control characters
_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def to_block(enriched: pd.DataFrame) -> pd.DataFrame:
    """Enriched frame -> block columns + nrlinks (kept for the pair sheets), one row per id."""
    out = enriched.rename(columns=_SOURCE)
    for c in BLOCK + ["nrlinks"]:
        if c not in out.columns:
            out[c] = pd.NA
    return out[BLOCK + ["nrlinks"]].drop_duplicates(subset=["id"]).reset_index(drop=True)


def pair_sheet(pairs: pd.DataFrame, block: pd.DataFrame) -> pd.DataFrame:
    """OriginalId / MatchedId / score / char_difference -> full pair sheet."""
    left = block.rename(columns={"id": "OriginalId", "nrlinks": "NrLinks1"})
    right = (block.add_prefix("matched_")
                  .rename(columns={"matched_id": "MatchedId", "matched_nrlinks": "NrLinks2"}))
    out = (pairs.merge(left, on="OriginalId", how="left")
                .merge(right, on="MatchedId", how="left"))
    out = out.rename(columns={"OriginalId": "id", "MatchedId": "matched_id"})
    cols = BLOCK + ["matched_" + c for c in BLOCK] + PAIR_EXTRA
    return out[cols].sort_values(["id", "matched_id"], kind="stable").reset_index(drop=True)


def build_sheets(entries_block, pool_block, pairs, orig_pairs, nomatch_reason):
    """
    entries_block  : block for every entry
    pool_block     : block for every matched pool id
    pairs          : pool pairs (exact + fuzzy) after the ex-id dedupe
    orig_pairs     : entry vs entry pairs
    nomatch_reason : {entry id: reason} for the NoMatch sheet
    """
    both = pd.concat([entries_block, pool_block], ignore_index=True).drop_duplicates(subset=["id"])

    counts = pairs.groupby("OriginalId")["MatchedId"].nunique()
    unique_ids = set(counts[counts == 1].index)
    multi_ids = set(counts[counts >= 2].index)

    propositions = pair_sheet(pairs, both)
    unique = propositions[propositions["id"].isin(unique_ids)].reset_index(drop=True)
    multiple = propositions[propositions["id"].isin(multi_ids)].reset_index(drop=True)
    originals = pair_sheet(orig_pairs, entries_block)

    nomatch = entries_block[entries_block["id"].isin(set(nomatch_reason))][BLOCK].copy()
    nomatch["no_match_reason"] = nomatch["id"].map(nomatch_reason)
    nomatch = nomatch.sort_values("id").reset_index(drop=True)

    def _ef(df):  # exact / fuzzy row counts
        return f"exact {int((df['char_difference'] == 0).sum()):,}, fuzzy {int((df['char_difference'] > 0).sum()):,}"

    log.info("[6] Propositions=%s (%s)", f"{len(propositions):,}", _ef(propositions))
    log.info("[6] Unique_Matches=%s rows, %s ids (%s)", f"{len(unique):,}", f"{len(unique_ids):,}", _ef(unique))
    log.info("[6] Multiple_Matches=%s rows, %s ids (%s)", f"{len(multiple):,}", f"{len(multi_ids):,}", _ef(multiple))
    log.info("[6] Original_vs_Original=%s rows | NoMatch=%s (%s)", f"{len(originals):,}", f"{len(nomatch):,}",
             ", ".join(f"{k} {v:,}" for k, v in nomatch["no_match_reason"].value_counts().items()))

    return {
        "Entries": entries_block[BLOCK].sort_values("id").reset_index(drop=True),
        "Propositions": propositions,
        "Unique_Matches": unique,
        "Multiple_Matches": multiple,
        "Original_vs_Original": originals,
        "NoMatch": nomatch,
    }


def _clean_for_excel(df: pd.DataFrame) -> pd.DataFrame:
    # check every non-numeric column: pandas 3 uses a "str" dtype, so a dtype
    # test (object / "string") can miss text columns
    df = df.copy()
    for c in df.columns:
        if pd.api.types.is_numeric_dtype(df[c]):
            continue
        df[c] = df[c].map(lambda v: _ILLEGAL.sub("", v) if isinstance(v, str) else v)
    return df


def write_workbook(sheets: dict, path) -> None:
    max_rows = getattr(config, "EXCEL_MAX_ROWS", 1_000_000)
    path.parent.mkdir(parents=True, exist_ok=True)
    t = time.perf_counter()
    log.info("[7] Writing %s", path)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        for name, df in sheets.items():
            df = _clean_for_excel(df)
            n = max(1, math.ceil(len(df) / max_rows))
            for i in range(n):
                part = df.iloc[i * max_rows:(i + 1) * max_rows]
                sheet = f"{name}_{i + 1}" if n > 1 else name
                part.to_excel(writer, sheet_name=sheet[:31], index=False, freeze_panes=(1, 0))
                log.info("[7]   %s: %s rows", sheet, f"{len(part):,}")
    log.info("[7] Written in %.1fs", time.perf_counter() - t)
                
