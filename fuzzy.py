"""Fuzzy lookup for Chinese keys - differences counted in the CORE name only.

A key is split into   location prefix | core | legal-form suffix
    深圳市腾讯计算机系统有限公司 -> 深圳市 | 腾讯计算机系统 | 有限公司
    长宏国际有限公司             ->        | 长宏国际       | 有限公司

Rule (agreed 2 Dec 2026, "option 2")
    * location prefix and legal suffix must be IDENTICAL
    * same core length, differences only inside the core:
        core >= FUZZY_LONG_LEN (6) : up to 2 differing characters
        core >= FUZZY_MIN_LEN  (4) : up to 1
        core <  FUZZY_MIN_LEN      : no fuzzy (exact only)
    * score (information only) is on the full name: 1 difference in 8 -> 87.5

Location names come from the china-region package (province / city / district,
full and short forms, e.g. 广东省 / 广东, 深圳市 / 深圳); they are stripped from the
start, longest first, repeatedly. Legal forms are a fixed list, stripped once
from the end. Industry words (科技, 贸易, 国际 ...) stay in the core.

How it stays fast
    Each core is cut into 2k+1 segments (k = allowed differences). Two cores of
    the same length with at most k differences share at least k+1 identical
    segments, so the index stores every (k+1)-combination of segments together
    with the (location, legal form) group. A pool key is looked up with the same
    combinations; candidates are compared all at once with numpy.
"""
import logging
import os
from collections import defaultdict
from itertools import combinations

import numpy as np
import pandas as pd

from src.code.text_utils import short_name

log = logging.getLogger(__name__)

_SMALL = 64          # buckets up to this size stay Python lists, bigger ones numpy arrays

# legal forms, matched at the END of the key, longest first, stripped once
LEGAL_SUFFIXES = sorted({
    "集团股份有限公司", "股份有限公司", "有限责任公司", "集团有限公司", "有限合伙企业",
    "普通合伙企业", "合伙企业", "有限合伙", "股份公司", "集团公司", "有限公司",
    "分公司", "总公司", "子公司", "公司", "集团",
}, key=len, reverse=True)

_PLACEHOLDERS = {"市辖区", "县", "省直辖县级行政区划", "自治区直辖县级行政区划"}


class NameSplitter:
    """key -> (location prefix, core, legal suffix)."""

    def __init__(self):
        self.places = set()
        try:
            import china_region
            path = os.path.join(os.path.dirname(china_region.__file__), "region.csv")
            t = pd.read_csv(path, dtype=str).fillna("")
            for col in ("province", "city", "county"):
                for name in t[col].unique():
                    if not name or name in _PLACEHOLDERS:
                        continue
                    self.places.add(name)
                    s = short_name(name)
                    if len(s) >= 2:
                        self.places.add(s)
        except Exception as e:                   # no table -> no location stripping
            log.warning("[3] china-region table not available, location prefixes not stripped: %s", e)
        self.max_place = max((len(p) for p in self.places), default=0)
        log.info("[3] Name splitter: %s location names, %s legal forms",
                 f"{len(self.places):,}", len(LEGAL_SUFFIXES))

    def split(self, key: str):
        prefix, rest = "", key
        changed = True
        while changed and rest:
            changed = False
            for n in range(min(self.max_place, len(rest) - 1), 1, -1):   # keep >= 1 char
                if rest[:n] in self.places:
                    prefix, rest = prefix + rest[:n], rest[n:]
                    changed = True
                    break
        suffix = ""
        for s in LEGAL_SUFFIXES:
            if rest.endswith(s) and len(rest) > len(s):
                suffix, rest = s, rest[:-len(s)]
                break
        return prefix, rest, suffix


class FuzzyIndex:
    def __init__(self, keys, min_len: int = 4, long_len: int = 6, splitter: NameSplitter | None = None):
        self.min_len, self.long_len = min_len, long_len
        self.splitter = splitter or NameSplitter()
        self._combos = {k: list(combinations(range(2 * k + 1), k + 1)) for k in (1, 2)}
        self.groups = {}                         # (prefix, suffix) -> group id

        full, gids, cores = defaultdict(list), defaultdict(list), defaultdict(list)
        for key in keys:
            prefix, core, suffix = self.splitter.split(key)
            if len(core) < min_len:
                continue
            g = self.groups.setdefault((prefix, suffix), len(self.groups))
            n = len(core)
            full[n].append(key)
            gids[n].append(g)
            cores[n].append(core)
        self.keys = dict(full)
        self.lengths = set(full)
        self.gid = {n: np.array(v, dtype=np.int32) for n, v in gids.items()}
        self.matrix = {n: np.array([[ord(c) for c in k] for k in ks], dtype=np.uint32)
                       for n, ks in cores.items()}

        buckets = defaultdict(list)
        for n, ks in cores.items():
            for row, core in enumerate(ks):
                for sig in self._sigs(core, gids[n][row]):
                    buckets[sig].append(row)
        self.index = {}
        for sig, rows in buckets.items():
            if len(rows) == 1:
                self.index[sig] = rows[0]
            elif len(rows) <= _SMALL:
                self.index[sig] = rows
            else:
                self.index[sig] = np.array(rows, dtype=np.int32)

    def __len__(self):
        return sum(len(v) for v in self.keys.values())

    def max_diff(self, core_len: int) -> int:
        return 2 if core_len >= self.long_len else 1

    def _sigs(self, core, g):
        n = len(core)
        k = self.max_diff(n)
        m = 2 * k + 1
        bounds = [round(i * n / m) for i in range(m + 1)]
        segs = [core[bounds[i]:bounds[i + 1]] for i in range(m)]
        for combo in self._combos[k]:
            yield hash((g, n, combo, tuple(segs[i] for i in combo)))

    def lookup(self, key):
        """-> [(entry_key, char_difference)] with 1 <= difference <= allowed (core only)."""
        prefix, core, suffix = self.splitter.split(key)
        n = len(core)
        if n < self.min_len or n not in self.lengths:
            return []
        g = self.groups.get((prefix, suffix))
        if g is None:
            return []
        small, big = [], []
        for sig in self._sigs(core, g):
            hit = self.index.get(sig)
            if hit is None:
                continue
            if isinstance(hit, int):
                small.append(hit)
            elif isinstance(hit, list):
                small.extend(hit)
            else:
                big.append(hit)
        if not small and not big:
            return []
        if small:
            big.append(np.array(small, dtype=np.int32))
        cand = big[0] if len(big) == 1 else np.concatenate(big)

        k = self.max_diff(n)
        vec = np.frombuffer(core.encode("utf-32-le"), dtype=np.uint32)
        diff = (self.matrix[n][cand] != vec).sum(axis=1)
        ok = (diff > 0) & (diff <= k) & (self.gid[n][cand] == g)   # same location + legal form
        if not ok.any():
            return []
        keys = self.keys[n]
        found = {}
        for row, d in zip(cand[ok].tolist(), diff[ok].tolist()):
            found[keys[row]] = d
        return list(found.items())


def score(length: int, diff: int) -> float:
    """Similarity in % on the full name (information only): 1 difference in 8 -> 87.5."""
    return round(100.0 * (length - diff) / length, 1) if length else 0.0
    
