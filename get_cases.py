"""Builds the Entries frame from get_cases.sql (or a CSV/Excel for offline tests).

Columns used: id, name, native_name (nativename), and nrlinks when the query has it.
No address columns: address logic was removed on 2 Dec 2026.
"""
import logging
from pathlib import Path

import pandas as pd

from src.code.encoding_fix import decode_bytes, fix_mojibake
from src.db_connexion.data_extraction import fetch
from utils import config

log = logging.getLogger(__name__)

REQUIRED = ["id", "name", "native_name"]
OPTIONAL = ["nrlinks"]                 # added by Saurav in the SQL; blank if missing
TEXT_COLS = ["native_name"]            # may contain Chinese


def _rename(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=lambda c: str(c).strip().lower().replace(" ", "_"))
    if "nativename" in df.columns and "native_name" not in df.columns:
        df = df.rename(columns={"nativename": "native_name"})
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise ValueError(f"Input is missing columns: {missing}")
    for c in OPTIONAL:
        if c not in df.columns:
            df[c] = pd.NA
    return df[REQUIRED + OPTIONAL].copy()


def _fix_encoding(df: pd.DataFrame, from_sql: bool) -> pd.DataFrame:
    fn = decode_bytes if from_sql else fix_mojibake
    res = df["native_name"].map(fn)
    df["native_name"] = res.str[0]
    df["encoding_flag"] = res.str[1].replace("", pd.NA)
    counts = df["encoding_flag"].value_counts()
    if not counts.empty:
        log.info("Encoding:\n%s", counts.to_string())
    return df


def clean_columns(df: pd.DataFrame) -> pd.DataFrame:
    for c in ["id", "name"] + TEXT_COLS:
        df[c] = df[c].astype("string").str.strip().replace({"": pd.NA})
    return df


def get_cases(input_file: str | None = None, ids=None) -> pd.DataFrame:
    if input_file:
        p = Path(input_file)
        log.info("Reading entries from %s", p)
        df = (pd.read_excel(p, dtype=str) if p.suffix.lower() in (".xlsx", ".xls")
              else pd.read_csv(p, dtype=str, encoding="utf-8-sig"))
        from_sql = False
    else:
        query = config.GET_CASES_BY_IDS_QUERY if ids else config.GET_CASES_QUERY
        df = fetch(query, ids=ids)
        from_sql = True

    df = _rename(df)
    df = _fix_encoding(df, from_sql)
    df = clean_columns(df)

    if config.TEST_LIMIT:
        df = df.head(config.TEST_LIMIT)
    log.info("Entries: %d rows", len(df))
    return df.reset_index(drop=True)
