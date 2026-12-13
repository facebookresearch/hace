# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

#!/usr/bin/env python3
"""Build the WBM crystal stability instances and the frozen CHGNet inputs of the specialist.

    python scripts/prepare_wbm.py --out data/wbm

Steps:
  1. Download the Matbench Discovery WBM summary and the unrelaxed WBM structures.
  2. Group structures by chemical system and keep systems with at least `min_structures`.
  3. Fit elemental reference energies by least squares on WBM structures outside every kept
     system, so a CHGNet single-point energy per atom becomes a formation energy.
  4. Run CHGNet on every structure of the kept systems: energy and pooled crystal features.
  5. Per system, rank by predicted formation energy, deduplicate on (formula, prototype),
     keep up to `n_keep` candidates, and keep the system if it has at least `min_candidates`
     and both stable and unstable candidates (stable: DFT energy above hull <= 0).

Outputs in --out:
  instances.json   per system: rows into structures.npz, formulas and prototypes, in CHGNet order
  structures.npz   material_id, feat (CHGNet crystal features + composition fractions),
                   e0 (CHGNet predicted energy above hull), hull (DFT energy above hull)
"""

from __future__ import annotations

import argparse
import io
import json
import re
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path

import numpy as np

SUMMARY_URL = "https://figshare.com/files/71653870"   # Matbench Discovery wbm-summary.csv.gz
ATOMS_URL = "https://figshare.com/files/48169597"     # wbm-initial-atoms.extxyz.zip
HULL = "e_above_hull_mp2020_corrected_ppd_mp"
EFORM = "e_form_per_atom_mp2020_corrected"
N_Z = 100


def fetch(url: str, path: Path) -> Path:
    """Download `url` to `path` once; `url` may also be a local file."""
    if Path(url).is_file():
        return Path(url)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req) as r, open(path.with_suffix(".part"), "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        path.with_suffix(".part").rename(path)
    return path


def system_of(formula: str) -> str:
    return "-".join(sorted(set(re.findall(r"[A-Z][a-z]?", formula))))


def load_structures(path: Path, keep: set) -> dict:
    """material_id -> pymatgen Structure, for the requested ids."""
    from ase.io import read
    from pymatgen.io.ase import AseAtomsAdaptor
    out = {}
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            text = zf.read(name).decode()
            for atoms in read(io.StringIO(text), index=":", format="extxyz"):
                mid = atoms.info.get("material_id") or Path(name).stem
                if mid in keep:
                    out[mid] = AseAtomsAdaptor.get_structure(atoms)
    return out


def chgnet_pass(net, structures, bs: int, feats: bool):
    """CHGNet single-point energy per atom and, optionally, the pooled crystal feature."""
    e, f = np.zeros(len(structures)), []
    for i in range(0, len(structures), bs):
        chunk = structures[i:i + bs]
        preds = net.predict_structure(chunk, task="e", return_crystal_feas=feats,
                                      batch_size=len(chunk))
        preds = [preds] if isinstance(preds, dict) else preds
        for j, p in enumerate(preds):
            e[i + j] = float(np.asarray(p["e"]).reshape(-1)[0])
            if feats:
                f.append(np.asarray(p["crystal_fea"], dtype=np.float32).reshape(-1))
        if (i // bs) % 100 == 0:
            print(f"  CHGNet {i + len(chunk)}/{len(structures)}", flush=True)
    return e, (np.stack(f) if feats else None)


def fractions(structures) -> np.ndarray:
    x = np.zeros((len(structures), N_Z), dtype=np.float32)
    for r, s in enumerate(structures):
        for z in s.atomic_numbers:
            x[r, z - 1] += 1.0 / len(s)
    return x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/wbm")
    ap.add_argument("--summary_url", default=SUMMARY_URL, help="URL or local path")
    ap.add_argument("--atoms_url", default=ATOMS_URL, help="URL or local path")
    ap.add_argument("--chgnet", default="0.3.0", help="CHGNet model version")
    ap.add_argument("--proto_col", default="wyckoff_spglib",
                    help="summary column shown to the agent as the structure prototype")
    ap.add_argument("--min_structures", type=int, default=10)
    ap.add_argument("--min_candidates", type=int, default=8)
    ap.add_argument("--n_keep", type=int, default=40)
    ap.add_argument("--proto_len", type=int, default=48)
    ap.add_argument("--n_ref_fit", type=int, default=30000)
    ap.add_argument("--bs", type=int, default=64)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    out = Path(a.out)

    import pandas as pd
    import torch
    from chgnet.model import CHGNet

    df = pd.read_csv(fetch(a.summary_url, out / "raw" / "wbm-summary.csv.gz"))
    df = df.dropna(subset=[HULL, EFORM]).reset_index(drop=True)
    df["system"] = df["formula"].map(system_of)
    df[a.proto_col] = df[a.proto_col].fillna("").astype(str)
    size = df.groupby("system")["material_id"].transform("size")
    kept = df[size >= a.min_structures].reset_index(drop=True)
    held = df[size < a.min_structures]
    held = held.sample(n=min(a.n_ref_fit, len(held)), random_state=a.seed)
    print(f"  {kept['system'].nunique()} systems, {len(kept)} structures; "
          f"{len(held)} held-out structures for the elemental references", flush=True)

    sts = load_structures(fetch(a.atoms_url, out / "raw" / "wbm-initial-atoms.extxyz.zip"),
                          set(kept["material_id"]) | set(held["material_id"]))
    kept = kept[kept["material_id"].isin(sts)].reset_index(drop=True)
    held = held[held["material_id"].isin(sts)]

    dev = "cuda" if torch.cuda.is_available() else "cpu"
    net = CHGNet.load(model_name=a.chgnet, use_device=dev)
    net.eval()

    # elemental references: e_chgnet - x . mu ~= e_form_dft on held-out structures
    s_held = [sts[m] for m in held["material_id"]]
    e_held, _ = chgnet_pass(net, s_held, a.bs, feats=False)
    mu, *_ = np.linalg.lstsq(fractions(s_held), e_held - held[EFORM].to_numpy(), rcond=None)

    s_kept = [sts[m] for m in kept["material_id"]]
    e_kept, crys = chgnet_pass(net, s_kept, a.bs, feats=True)
    comp = fractions(s_kept)
    e_form = e_kept - comp @ mu
    # predicted energy above hull: subtract the MP hull energy at the same composition
    e0 = e_form - (kept[EFORM].to_numpy() - kept[HULL].to_numpy())

    insts, used = [], []
    for system, g in kept.groupby("system", sort=True):
        seen, order = set(), []
        for r in sorted(g.index, key=lambda r: e_form[r]):
            key = (kept.at[r, "formula"], kept.at[r, a.proto_col][:a.proto_len])
            if key not in seen:
                seen.add(key)
                order.append(r)
                if len(order) >= a.n_keep:
                    break
        stable = [kept.at[r, HULL] <= 0 for r in order]
        if len(order) < a.min_candidates or all(stable) or not any(stable):
            continue
        insts.append({"system": system, "rows": order,
                      "formula": [kept.at[r, "formula"] for r in order],
                      "prototype": [kept.at[r, a.proto_col][:a.proto_len] for r in order]})
        used += order

    # keep only structures that appear in an instance, and renumber rows
    used = sorted(set(used))
    new = {r: q for q, r in enumerate(used)}
    for i in insts:
        i["rows"] = [new[r] for r in i["rows"]]
    out.mkdir(parents=True, exist_ok=True)
    np.savez(out / "structures.npz",
             material_id=kept["material_id"].to_numpy()[used].astype(str),
             feat=np.concatenate([crys, comp], axis=1)[used],
             e0=e0[used].astype(np.float32),
             hull=kept[HULL].to_numpy()[used].astype(np.float32))
    (out / "instances.json").write_text(json.dumps(insts))
    print(f"  wrote {len(insts)} instances over {len(used)} structures to {out}", flush=True)


if __name__ == "__main__":
    main()
