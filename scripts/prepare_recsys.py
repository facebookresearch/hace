# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Download and preprocess the recommendation datasets.

    python scripts/prepare_recsys.py --dataset all --data_dir data/recsys

MovieLens-1M comes from GroupLens; the Amazon Reviews 2014 ratings and metadata come from
the McAuley lab release (He and McAuley, WWW 2016). Raw files are kept under
`<data_dir>/raw/<dataset>/` and the processed sequences are written to
`<data_dir>/<dataset>.json`.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hace.data_recsys import AMAZON, DATASETS, build  # noqa: E402

ML1M_URL = "https://files.grouplens.org/datasets/movielens/ml-1m.zip"
AMAZON_URL = "https://snap.stanford.edu/data/amazon/productGraph/categoryFiles"


def fetch(url: str, dest: Path) -> None:
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}", flush=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    urllib.request.urlretrieve(url, tmp)
    tmp.rename(dest)


def raw_files(dataset: str, root: Path, args) -> Path:
    d = root / "raw" / dataset
    if dataset == "ml1m":
        z = d / "ml-1m.zip"
        fetch(args.ml1m_url, z)
        if not (d / "ml-1m" / "ratings.dat").exists():
            with zipfile.ZipFile(z) as f:
                f.extractall(d)
        return d / "ml-1m"
    c = AMAZON[dataset]
    for name in (f"ratings_{c}.csv", f"meta_{c}.json.gz"):
        fetch(f"{args.amazon_url}/{name}", d / name)
    return d


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", choices=DATASETS + ("all",), default="all")
    ap.add_argument("--data_dir", default="data/recsys")
    ap.add_argument("--ml1m_url", default=ML1M_URL)
    ap.add_argument("--amazon_url", default=AMAZON_URL)
    args = ap.parse_args()
    root = Path(args.data_dir)
    for ds in DATASETS if args.dataset == "all" else (args.dataset,):
        d = build(ds, raw_files(ds, root, args))
        (root / f"{ds}.json").write_text(json.dumps(d))
        n = sum(len(s) for s in d["seqs"].values())
        titled = sum(1 for v in d["items"].values() if v["title"])
        print(f"{ds}: {len(d['seqs'])} users, {d['n_items']} items, {n} interactions, "
              f"{titled} titled items", flush=True)


if __name__ == "__main__":
    main()
