# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Protein-centric CAFA metrics: Fmax, AUPR and Smin (Jiang et al., 2016)."""

from __future__ import annotations

import numpy as np


def information_accretion(y: np.ndarray, parents: dict, vocab: list) -> np.ndarray:
    """IA(t) = -log2 P(t | all parents of t), from a binary training label matrix."""
    idx = {t: i for i, t in enumerate(vocab)}
    ia = np.zeros(len(vocab))
    for t, i in idx.items():
        par = [idx[p] for p in parents.get(t, []) if p in idx]
        p_t = y[:, i].mean()
        if par:
            mask = y[:, par].min(axis=1) > 0
            if mask.any():
                p_t = y[mask, i].mean()
        ia[i] = -np.log2(min(max(p_t, 1e-9), 1.0))
    return ia


def cafa_metrics(scores: np.ndarray, truth: np.ndarray, ia: np.ndarray | None = None,
                 n_thresh: int = 51) -> dict:
    """Fmax, AUPR and Smin over thresholds in [0.01, 0.99].

    scores, truth: (n_proteins, n_terms). Precision averages over proteins with at least one
    prediction at the threshold, recall over proteins with at least one true term.
    """
    best_f, best_s, prs = 0.0, float("inf"), []
    pos = truth > 0
    ntrue = pos.sum(1).astype(float)
    for t in np.linspace(0.01, 0.99, n_thresh):
        pred = scores >= t
        tp = (pred & pos).sum(1).astype(float)
        npred = pred.sum(1).astype(float)
        has = npred > 0
        prec = float((tp[has] / npred[has]).mean()) if has.any() else 0.0
        rec = float((tp[ntrue > 0] / ntrue[ntrue > 0]).mean()) if (ntrue > 0).any() else 0.0
        if prec + rec > 0:
            best_f = max(best_f, 2 * prec * rec / (prec + rec))
        prs.append((rec, prec))
        if ia is not None:
            ru = ((pos & ~pred) @ ia).mean()
            mi = ((pred & ~pos) @ ia).mean()
            best_s = min(best_s, float(np.hypot(ru, mi)))
    prs.sort()
    r, p = np.array(prs).T
    aupr = float(np.sum(np.diff(r) * (p[1:] + p[:-1]) / 2))
    return {"fmax": best_f, "aupr": aupr, "smin": None if ia is None else best_s}


if __name__ == "__main__":
    sc = np.array([[0.9, 0.8, 0.1], [0.9, 0.2, 0.2]])
    tr = np.array([[1, 1, 0], [1, 0, 0]])
    good, bad = cafa_metrics(sc, tr), cafa_metrics(1 - sc, tr)
    assert abs(good["fmax"] - 1.0) < 1e-9, good
    assert bad["fmax"] < good["fmax"] and bad["aupr"] < good["aupr"], (good, bad)
    ia = information_accretion(np.array([[1, 1, 0], [1, 0, 0]]), {"b": ["a"], "c": ["a"]},
                               ["a", "b", "c"])
    assert ia[0] == 0 and abs(ia[1] - 1.0) < 1e-9, ia
    assert cafa_metrics(sc, tr, ia)["smin"] == 0.0
    print("ok")
