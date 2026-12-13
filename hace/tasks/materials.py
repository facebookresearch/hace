# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Crystal stability prediction on WBM with a CHGNet specialist.

An instance is one chemical system. Its reference pool is fixed when the instance is built
(scripts/prepare_wbm.py): the first `n_candidates` deduplicated WBM structures in CHGNet order.
A candidate is relevant when its DFT energy above the MP convex hull is at most zero. The
specialist score is the negated predicted energy above hull, standardised within the
instance, so lower energy ranks higher. A specialist update changes the scores and the order
of the pool, never its members. Pools are split by chemical system.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import numpy as np
import torch

from .. import ranking as R
from ..specialists.chgnet_head import ResidualEnergyHead
from .base import Task

DEFAULTS = {"m": 8, "per_round": 192, "spec_steps": 200, "val_batch": 256, "rounds": 50}

INSTRUCTION = (
    "Use the chemical system, candidate compositions, and available structural descriptors "
    "to select the {k} candidate alternatives most likely to be thermodynamically stable.")
LEADING = " The specialist's leading predictions provide additional context."
OUTPUT = ("Return exactly {k} distinct IDs from Candidate alternatives, ordered from most to "
          "least likely and separated by spaces.\nUse the IDs at the start of the candidate "
          "rows. Return no other text.")


def add_args(ap):
    ap.add_argument("--data_dir", default="data/wbm",
                    help="output directory of scripts/prepare_wbm.py")
    ap.add_argument("--spec_lr", type=float, default=1e-4)
    ap.add_argument("--spec_bs", type=int, default=512)
    ap.add_argument("--spec_hidden", type=int, default=512)
    ap.add_argument("--split", default="1,4,4",
                    help="train,val,test proportions over chemical systems")


def spec_update(arm: str) -> bool:
    return True          # every method refits the same residual energy head


def build(args) -> "Materials":
    return Materials(args)


def stability_metrics(pred: np.ndarray, true: np.ndarray, thresh: float = 0.0) -> dict:
    """F1 and DAF for the stable class, MAE and R2 of the energy above hull."""
    yp, yt = pred <= thresh, true <= thresh
    tp, fp, fn = int((yp & yt).sum()), int((yp & ~yt).sum()), int((~yp & yt).sum())
    prec, rec = tp / max(tp + fp, 1), tp / max(tp + fn, 1)
    err = pred - true
    return {"f1": 2 * prec * rec / max(prec + rec, 1e-12),
            "daf": prec / max(float(yt.mean()), 1e-12),
            "mae": float(np.abs(err).mean()),
            "r2": 1 - float((err ** 2).sum()) / max(float(((true - true.mean()) ** 2).sum()), 1e-12)}


class Materials(Task):
    name = "materials"
    cutoffs = (3, 5)
    harness_space = {
        "top_k": [1, 2, 3, 5],
        "promote_from": [0, 1, 2, 3],
        "proto_chars": [0, 24, 48],
        "show_elements": [True, False],
        "show_rank": [True, False],
    }
    initial_harness = {"n_candidates": 20, "top_k": 3, "promote_from": 2, "proto_chars": 24,
                       "show_elements": True, "show_rank": True,
                       "spec_curriculum": "verified", "agent_curriculum": "all"}

    def __init__(self, args):
        d = Path(args.data_dir)
        z = np.load(d / "structures.npz")
        self.hull = z["hull"].astype(np.float32)
        n = self.initial_harness["n_candidates"]
        self.inst = []
        for i in json.loads((d / "instances.json").read_text()):
            self.inst.append({"system": i["system"], "rows": i["rows"][:n],
                              "formula": i["formula"][:n], "prototype": i["prototype"][:n]})
        self.head = ResidualEnergyHead(z["feat"], z["e0"], hidden=args.spec_hidden,
                                       lr=args.spec_lr, batch=args.spec_bs, seed=args.seed)
        self.pred = self.head.predict()

        w = [float(x) for x in args.split.split(",")]
        order = list(range(len(self.inst)))
        random.Random(args.seed).shuffle(order)
        n_tr = int(len(order) * w[0] / sum(w))
        n_va = int(len(order) * w[1] / sum(w))
        self.train_ids = order[:n_tr]
        self.val_ids = order[n_tr:n_tr + n_va]
        self.test_ids = order[n_tr + n_va:]

    # ---- views ----------------------------------------------------------------------------

    def views(self, ids, harness) -> list[R.View]:
        return [self._view(i, harness) for i in ids]

    def _view(self, i, h) -> R.View:
        inst = self.inst[i]
        rows = inst["rows"]
        raw = torch.tensor(-self.pred[rows], dtype=torch.float32)
        z = (raw - raw.mean()) / (raw.std() + 1e-6)
        order = sorted(range(len(rows)), key=lambda c: (-float(z[c]), c))
        s = z[order]
        rel = {p for p, c in enumerate(order) if self.hull[rows[c]] <= 0}
        off = min(h["promote_from"], len(order) - 1)

        def line(c, rank, alt):
            txt = inst["formula"][c]
            if h["proto_chars"] and inst["prototype"][c]:
                txt += f"  [{inst['prototype'][c][:h['proto_chars']]}]"
            if alt and h["show_rank"]:
                txt += f"  (specialist rank {rank + 1})"
            return txt

        k = h["top_k"]
        parts = [INSTRUCTION.format(k=k) + (LEADING if off else ""),
                 "Chemical system\nSystem: " + inst["system"]
                 + ("\nElements: " + ", ".join(inst["system"].split("-"))
                    if h["show_elements"] else "")]
        if off:
            parts.append("Specialist's leading predictions\n" + "\n".join(
                "- " + line(c, r, False) for r, c in enumerate(order[:off])))
        parts.append("Candidate alternatives\n" + "\n".join(
            f"{q + 1}. " + line(c, off + q, True) for q, c in enumerate(order[off:])))
        parts.append("Output\n" + OUTPUT.format(k=k))
        return R.View(key=i, prompt="\n\n".join(parts), s=s, rel=rel, n_rel=len(rel),
                      offset=off, top_k=k)

    # ---- specialist -----------------------------------------------------------------------

    def train_specialist(self, ids, steps: int, seed: int, calib_ids) -> float:
        """Eq. 2: the head is fitted on the pool structures of the selected systems only. The
        score is a per-instance standardisation, so there is no stored calibration."""
        rows = sorted({r for i in ids for r in self.inst[i]["rows"]})
        loss = self.head.fit(rows, self.hull, steps, seed)
        self.pred = self.head.predict()
        return loss

    def spec_snapshot(self):
        return self.head.snapshot(), self.pred.copy()

    def spec_restore(self, snap) -> None:
        self.head.restore(snap[0])
        self.pred = snap[1]

    # ---- evaluation -----------------------------------------------------------------------

    def report(self, views, scores, lam) -> dict:
        """Joint NDCG on the test views, plus F1, DAF, MAE and R2 of the specialist alone on
        the unique pool structures of the test systems."""
        out = super().report(views, scores, lam)
        rows = np.array(sorted({r for i in self.test_ids for r in self.inst[i]["rows"]}))
        out.update(stability_metrics(self.pred[rows], self.hull[rows]))
        return out
