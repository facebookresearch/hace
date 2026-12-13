# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""MovieLens-1M and Amazon Reviews 2014 as chronological user sequences with item metadata.

Item ids are contiguous from 1; 0 is padding. Each item carries a title, a release year
(MovieLens only) and a category. `scripts/prepare_recsys.py` writes one JSON file per
dataset with `build`, and the task reads it with `load`.
"""

from __future__ import annotations

import ast
import csv
import gzip
import json
import re
from collections import Counter
from pathlib import Path

DATASETS = ("ml1m", "amz_beauty", "amz_cds", "amz_sports", "amz_toys")
AMAZON = {"amz_beauty": "Beauty", "amz_cds": "CDs_and_Vinyl",
          "amz_sports": "Sports_and_Outdoors", "amz_toys": "Toys_and_Games"}


def _clean(s, n: int) -> str:
    s = re.sub(r"<[^>]+>", " ", str(s or ""))
    return re.sub(r"\s+", " ", s).strip()[:n]


def _sequences(events: dict, min_len: int) -> dict:
    """Sort each user's (time, item) events and collapse immediate repeats."""
    out = {}
    for u, ev in events.items():
        s = []
        for _, i in sorted(ev):
            if not s or s[-1] != i:
                s.append(i)
        if len(s) >= min_len:
            out[u] = s
    return out


def load_movielens(raw: Path, min_len: int = 5):
    meta = {}
    for line in (raw / "movies.dat").open(encoding="latin-1"):
        p = line.rstrip("\n").split("::")
        if len(p) < 3:
            continue
        m = re.match(r"^(.*)\s+\((\d{4})\)\s*$", p[1].strip())
        title, year = (m.group(1).strip(), m.group(2)) if m else (p[1].strip(), "")
        genres = [g for g in p[2].split("|") if g]
        meta[p[0]] = {"title": title, "year": year, "category": " > ".join(genres[:3])}
    events: dict = {}
    for line in (raw / "ratings.dat").open(encoding="latin-1"):
        p = line.rstrip("\n").split("::")
        if len(p) >= 4 and p[1] in meta:
            events.setdefault(p[0], []).append((int(p[3]), p[1]))
    return _sequences(events, min_len), meta


def load_amazon(raw: Path, category: str, core: int = 5, min_len: int = 3):
    """Ratings with iterated `core`-core filtering on users and items, then metadata."""
    rows = []
    with (raw / f"ratings_{category}.csv").open() as fh:
        for r in csv.reader(fh):
            try:
                rows.append((r[0], r[1], int(float(r[3]))))
            except (IndexError, ValueError):
                continue
    while True:
        uc, ic = Counter(r[0] for r in rows), Counter(r[1] for r in rows)
        keep = [r for r in rows if uc[r[0]] >= core and ic[r[1]] >= core]
        if len(keep) == len(rows):
            break
        rows = keep
    events: dict = {}
    for u, i, t in rows:
        events.setdefault(u, []).append((t, i))
    seqs = _sequences(events, min_len)
    want = {i for s in seqs.values() for i in s}
    meta = {}
    for line in gzip.open(raw / f"meta_{category}.json.gz", "rt"):
        try:
            d = ast.literal_eval(line)
        except (ValueError, SyntaxError):
            continue
        a = d.get("asin")
        if a in want:
            cats = d.get("categories") or []
            meta[a] = {"title": _clean(d.get("title") or d.get("brand"), 120), "year": "",
                       "category": _clean(" > ".join(cats[0][-3:]) if cats and cats[0] else "",
                                          80)}
    return seqs, meta


def build(dataset: str, raw: str | Path) -> dict:
    """Map raw ids to contiguous item ids (sorted raw ids, from 1)."""
    raw = Path(raw)
    if dataset == "ml1m":
        seqs, meta = load_movielens(raw)
    else:
        seqs, meta = load_amazon(raw, AMAZON[dataset])
    ids = {a: n + 1 for n, a in enumerate(sorted({i for s in seqs.values() for i in s}))}
    empty = {"title": "", "year": "", "category": ""}
    return {"n_items": len(ids),
            "seqs": {u: [ids[i] for i in s] for u, s in seqs.items()},
            "items": {str(n): meta.get(a, empty) for a, n in ids.items()}}


def load(dataset: str, data_dir: str | Path) -> dict:
    p = Path(data_dir) / f"{dataset}.json"
    if not p.exists():
        raise FileNotFoundError(f"{p}; run scripts/prepare_recsys.py --dataset {dataset}")
    d = json.loads(p.read_text())
    d["items"] = {int(k): v for k, v in d["items"].items()}
    return d


def leave_two_out(seqs: dict) -> tuple[dict, dict, dict]:
    """History without the last two interactions, the second to last, and the last."""
    tr, va, te = {}, {}, {}
    for u, s in seqs.items():
        if len(s) >= 3:
            tr[u], va[u], te[u] = s[:-2], s[-2], s[-1]
    return tr, va, te


def pad_left(s: list, L: int) -> list:
    s = s[-L:]
    return [0] * (L - len(s)) + s
