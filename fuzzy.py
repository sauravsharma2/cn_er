"""Fuzzy lookup for Chinese keys: same length, a few differing characters.

Rule (agreed 2 Dec 2026)
    key length >= FUZZY_LONG_LEN (6) : up to 2 differing characters
    key length <  FUZZY_LONG_LEN     : up to 1
    key length <  FUZZY_MIN_LEN  (4) : no fuzzy (exact only) - 1 change in a
                                       1-3 character name is a different name

How it stays fast (no pair-by-pair comparison against every entry)
    Each key is cut into 2k+1 segments (k = allowed differences). Two keys of the
    same length with at most k differences share at least k+1 identical segments,
    so the index stores every (k+1)-combination of segments. A pool key is looked
    up with the same combinations; the candidates are then compared all at once
    with numpy (keys of one length are held as a characters matrix), so even very
    common name patterns (深圳市...有限公司) stay cheap.
"""
from collections import defaultdict
from itertools import combinations

import numpy as np

_SMALL = 64          # buckets up to this size stay Python lists, bigger ones numpy arrays


class FuzzyIndex:
    def __init__(self, keys, min_len: int = 4, long_len: int = 6):
        self.min_len, self.long_len = min_len, long_len
        self._combos = {k: list(combinations(range(2 * k + 1), k + 1)) for k in (1, 2)}

        by_len = defaultdict(list)
        for key in keys:
            if len(key) >= min_len:
                by_len[len(key)].append(key)
        self.keys = dict(by_len)
        self.lengths = set(by_len)
        self.matrix = {L: np.array([[ord(c) for c in k] for k in ks], dtype=np.uint32)
                       for L, ks in by_len.items()}

        buckets = defaultdict(list)
        for ks in by_len.values():
            for row, key in enumerate(ks):
                for sig in self._sigs(key):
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

    def max_diff(self, length: int) -> int:
        return 2 if length >= self.long_len else 1

    def _sigs(self, key):
        n = len(key)
        k = self.max_diff(n)
        m = 2 * k + 1
        bounds = [round(i * n / m) for i in range(m + 1)]
        segs = [key[bounds[i]:bounds[i + 1]] for i in range(m)]
        for combo in self._combos[k]:
            yield hash((n, combo, tuple(segs[i] for i in combo)))

    def lookup(self, key):
        """-> [(entry_key, char_difference)] with 1 <= difference <= allowed."""
        n = len(key)
        if n < self.min_len or n not in self.lengths:
            return []
        small, big = [], []
        for sig in self._sigs(key):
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
        vec = np.frombuffer(key.encode("utf-32-le"), dtype=np.uint32)
        diff = (self.matrix[n][cand] != vec).sum(axis=1)
        ok = (diff > 0) & (diff <= k)
        if not ok.any():
            return []
        keys = self.keys[n]
        found = {}
        for row, d in zip(cand[ok].tolist(), diff[ok].tolist()):
            found[keys[row]] = d
        return list(found.items())


def score(length: int, diff: int) -> float:
    """Similarity in % (information only): 1 difference in 8 characters -> 87.5."""
    return round(100.0 * (length - diff) / length, 1) if length else 0.0
