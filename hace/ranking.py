# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Response parsing, task quality, joint prediction and cross-fitted scoring.

Notation follows the paper. A view is the candidate list shown to the agent, in specialist
order. Its first `offset` entries are the specialist's leading predictions; the rest are the
candidate alternatives, numbered from 1 in the prompt.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field

import torch

LAMBDA_GRID = (0.0, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0)
_INT = re.compile(r"(?<![-\d.])(\d{1,3})(?!\.?\d)")


@dataclass
class View:
    """One instance as seen through a harness.

    s       specialist scores over the view (after any stored calibration), larger is better
    rel     view positions of relevant candidates, Y_i intersected with the view
    n_rel   |Y_i|, relevant candidates in the reference pool (NDCG denominator)
    offset  number of leading predictions shown separately; IDs refer to positions >= offset
    """
    key: object
    prompt: str
    s: torch.Tensor
    rel: set = field(default_factory=set)
    n_rel: int = 0
    offset: int = 0
    top_k: int = 5

    @property
    def n(self) -> int:
        return len(self.s)


def parse_ranking(text: str, view: View) -> list[int]:
    """Ordered distinct view positions named in a response; empty means invalid."""
    out, seen = [], set()
    n_alt = view.n - view.offset
    for m in _INT.finditer(text or ""):
        v = int(m.group(1))
        if 0 < v <= n_alt:
            i = view.offset + v - 1
            if i not in seen:
                seen.add(i)
                out.append(i)
                if len(out) >= view.top_k:
                    break
    return out


def specialist_order(view: View) -> list[int]:
    return sorted(range(view.n), key=lambda i: (-float(view.s[i]), i))


def complete(picks: list[int], view: View) -> list[int]:
    """Picks first, then omitted candidates in specialist order."""
    chosen = set(picks)
    return list(picks) + [i for i in specialist_order(view) if i not in chosen]


def ndcg(order: list[int], rel: set, n_rel: int, k: int) -> float:
    """Binary NDCG@k normalised by the relevant candidates of the reference pool."""
    if n_rel <= 0:
        return 0.0
    dcg = sum(1.0 / math.log2(r + 2) for r, c in enumerate(order[:k]) if c in rel)
    idcg = sum(1.0 / math.log2(r + 2) for r in range(min(k, n_rel)))
    return dcg / idcg


def mean_ndcg(order, view: View, cutoffs) -> float:
    return sum(ndcg(order, view.rel, view.n_rel, k) for k in cutoffs) / len(cutoffs)


def response_quality(text: str, view: View, k: int) -> float | None:
    """q_i^A(tau) at the verification cutoff; None for an invalid response."""
    picks = parse_ranking(text, view)
    if not picks:
        return None
    return ndcg(complete(picks, view), view.rel, view.n_rel, k)


def specialist_quality(view: View, k: int) -> float:
    return ndcg(specialist_order(view), view.rel, view.n_rel, k)


def contribution(text: str, view: View, k: int) -> float | None:
    """r_i(tau) = q^A - q^S (Eq. 1); None when the response is invalid or Y_i is empty."""
    if view.n_rel <= 0:
        return None
    q = response_quality(text, view, k)
    return None if q is None else q - specialist_quality(view, k)


def agent_scores(texts: list[str], view: View) -> torch.Tensor:
    """a_i(c) = 1/log2(u+1) at agent rank u, averaged over the evaluation responses."""
    a = torch.zeros(view.n)
    for t in texts:
        for u, c in enumerate(parse_ranking(t, view)):
            a[c] += 1.0 / math.log2(u + 2)
    return a / max(1, len(texts))


def joint_order(view: View, a: torch.Tensor, lam: float) -> list[int]:
    """Rank by s_i(c) + lambda * a_i(c) (Eq. 3); ties keep specialist order."""
    z = view.s.float() + lam * a.float()
    base = {c: r for r, c in enumerate(specialist_order(view))}
    return sorted(range(view.n), key=lambda c: (-float(z[c]), base[c]))


def fit_lambda(views, scores, cutoffs, grid=LAMBDA_GRID) -> float:
    fit = [(v, a) for v, a in zip(views, scores) if v.n_rel > 0]
    if not fit:
        return 0.0
    return max(grid, key=lambda lam: sum(mean_ndcg(joint_order(v, a, lam), v, cutoffs)
                                         for v, a in fit))


def two_folds(n: int, seed: int) -> tuple[list[int], list[int]]:
    idx = list(range(n))
    random.Random(seed).shuffle(idx)
    return idx[: n // 2], idx[n // 2:]


def crossfit_score(views, scores, cutoffs, folds, grid=LAMBDA_GRID) -> tuple[float, list[float]]:
    """J_B (Eq. 4 score): fit lambda on one fold, evaluate on the other, then swap.

    Returns the instance mean over the batch (empty target sets score zero) and the two
    fitted weights.
    """
    tot, lams = 0.0, []
    for fit_idx, ev_idx in (folds, folds[::-1]):
        lam = fit_lambda([views[i] for i in fit_idx], [scores[i] for i in fit_idx], cutoffs, grid)
        lams.append(lam)
        tot += sum(mean_ndcg(joint_order(views[i], scores[i], lam), views[i], cutoffs)
                   for i in ev_idx)
    return tot / max(1, len(views)), lams
