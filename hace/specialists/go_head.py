# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""GO term specialist: a prediction head on frozen protein language model embeddings, blended
with a k-nearest-neighbour homology vote and made consistent with the ontology.

Score of term t for protein p:  (sigmoid(head(x_p))_t + w * vote_p,t) / (1 + w), then every
term is raised to at least the score of its best descendant (is_a and part_of). The blend
weight w is the stored calibration of the specialist.
"""

from __future__ import annotations

import copy
import random
from collections import defaultdict
from pathlib import Path

import torch
import torch.nn.functional as F
from torch import nn

DEV = "cuda" if torch.cuda.is_available() else "cpu"
ASPECTS = ("MFO", "BPO", "CCO")


class Head(nn.Module):
    def __init__(self, d_in: int, n_terms: int, hidden: int = 1024, p: float = 0.2):
        super().__init__()
        self.net = nn.Sequential(nn.LayerNorm(d_in), nn.Linear(d_in, hidden), nn.GELU(),
                                 nn.Dropout(p), nn.Linear(hidden, n_terms))

    def forward(self, x):
        return self.net(x)


def train_head(x, y, idx_tr, idx_va, epochs=30, lr=1e-3, bs=256, seed=0, patience=3) -> Head:
    """Initial specialist: BCE on t0 labels, early stopped on held-out mean average precision."""
    torch.manual_seed(seed)
    head = Head(x.shape[1], y.shape[1]).to(DEV)
    opt = torch.optim.AdamW(head.parameters(), lr=lr, weight_decay=1e-2)
    best, state, bad = -1.0, None, 0
    for _ in range(epochs):
        head.train()
        perm = idx_tr[torch.randperm(len(idx_tr))]
        for i in range(0, len(perm), bs):
            b = perm[i:i + bs]
            loss = F.binary_cross_entropy_with_logits(head(x[b].to(DEV)), y[b].float().to(DEV))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            opt.step()
        head.eval()
        with torch.no_grad():
            s = head(x[idx_va].to(DEV)).cpu()
        aps = []
        for r in range(min(2000, len(idx_va))):
            pos = y[idx_va[r]].nonzero().flatten()
            if len(pos):
                rank = torch.empty(s.shape[1])
                rank[torch.argsort(s[r], descending=True)] = torch.arange(s.shape[1]).float()
                pr = torch.sort(rank[pos]).values
                aps.append(float(((torch.arange(len(pr)) + 1) / (pr + 1)).mean()))
        m = sum(aps) / max(1, len(aps))
        if m > best:
            best, bad, state = m, 0, copy.deepcopy(head.state_dict())
        else:
            bad += 1
            if bad >= patience:
                break
    head.load_state_dict(state)
    return head


def parents_in_vocab(obo: Path, vocab: list) -> dict:
    """child -> parents over is_a and part_of, restricted to the vocabulary."""
    keep, cur, par = set(vocab), None, defaultdict(set)
    for ln in Path(obo).read_text().splitlines():
        ln = ln.strip()
        if ln == "[Term]":
            cur = None
        elif ln.startswith("id: GO:"):
            cur = ln[4:]
        elif cur and ln.startswith("is_a: GO:"):
            par[cur].add(ln[6:].split()[0])
        elif cur and ln.startswith("relationship: part_of GO:"):
            par[cur].add(ln.split()[2])
    return {c: [p for p in ps if p in keep] for c, ps in par.items() if c in keep}


def child_parent_edges(par: dict, vocab: list) -> list[tuple[int, int]]:
    """(child, parent) index pairs ordered so each child's edges come after all its
    descendants' edges, so one pass propagates maxima to every ancestor."""
    idx = {t: i for i, t in enumerate(vocab)}
    n_kids = defaultdict(int)
    for c, ps in par.items():
        for p in ps:
            n_kids[p] += 1
    queue = [t for t in vocab if n_kids[t] == 0]
    edges, done = [], 0
    while queue:
        t = queue.pop()
        done += 1
        for p in par.get(t, []):
            edges.append((idx[t], idx[p]))
            n_kids[p] -= 1
            if n_kids[p] == 0:
                queue.append(p)
    assert done == len(vocab), "GO restricted to the vocabulary must be acyclic"
    return edges


class GOSpecialist:
    """Head + homology vote + ancestor consistency over a fixed set of proteins.

    x        (n_proteins, d) frozen embeddings
    y        (n_proteins, n_terms) bool t0 labels
    idx_tr   proteins the head was trained on; neighbours and replay come from here
    rows     proteins the specialist scores (benchmark proteins)
    """

    def __init__(self, head: Head, x, y, idx_tr, rows, edges, knn: int = 25, knn_w: float = 1.0,
                 lr: float = 1e-4):
        self.head, self.x, self.y, self.idx_tr, self.rows = head, x, y, idx_tr, rows
        self.edges, self.knn, self.knn_w = edges, knn, knn_w
        self.opt = torch.optim.AdamW(head.parameters(), lr=lr, weight_decay=1e-2)
        self.votes = self._votes() if knn else None

    @torch.no_grad()
    def _votes(self):
        """Similarity-weighted mean of the t0 labels of the k nearest training proteins."""
        xn = F.normalize(self.x.float(), dim=1)
        ref = xn[self.idx_tr].to(DEV)
        yref = self.y[self.idx_tr].to(DEV).float()
        out = torch.zeros(len(self.rows), self.y.shape[1])
        for i in range(0, len(self.rows), 256):
            v, k = (xn[self.rows[i:i + 256]].to(DEV) @ ref.T).topk(self.knn, dim=1)
            w = v.clamp_min(0)
            out[i:i + 256] = ((w.unsqueeze(-1) * yref[k]).sum(1)
                              / w.sum(1, keepdim=True).clamp_min(1e-6)).cpu()
        return out

    @torch.no_grad()
    def head_probs(self):
        self.head.eval()
        return torch.cat([torch.sigmoid(self.head(self.x[self.rows[i:i + 4096]].to(DEV))).cpu()
                          for i in range(0, len(self.rows), 4096)])

    @torch.no_grad()
    def scores(self, probs, knn_w=None):
        """Blended, ancestor-consistent scores over `rows`."""
        w = self.knn_w if knn_w is None else knn_w
        s = probs.to(DEV)
        if self.votes is not None:
            s = (s + w * self.votes.to(DEV)) / (1.0 + w)
        else:
            s = s.clone()
        for c, p in self.edges:
            s[:, p] = torch.maximum(s[:, p], s[:, c])
        return s.cpu()

    def refit(self, prot, targets, aspect, asp_of, steps: int, bs: int, replay: int,
              seed: int) -> float:
        """Eq. 2 plus supervised replay (Eq. replay loss) for a fixed number of steps.

        prot     embedding row of each selected instance's protein
        targets  list of term-index lists, the instance's labels
        aspect   aspect index of each instance; the loss is masked to that aspect
        replay   proteins drawn per step from idx_tr with their t0 labels, uniform weights
        """
        rng = random.Random(seed)
        n, n_terms = len(prot), self.y.shape[1]
        asp_of = asp_of.to(DEV)
        bs = min(bs, n)
        self.head.train()
        tot = 0.0
        for _ in range(steps):
            sel = rng.sample(range(n), bs)
            t = torch.zeros(bs, n_terms, device=DEV)
            for r, j in enumerate(sel):
                t[r, targets[j]] = 1.0
            m = (asp_of.unsqueeze(0) == torch.tensor([aspect[j] for j in sel], device=DEV)
                 .unsqueeze(1)).float()
            logit = self.head(self.x[[prot[j] for j in sel]].to(DEV))
            loss = (F.binary_cross_entropy_with_logits(logit, t, reduction="none") * m).sum() \
                / m.sum().clamp_min(1)
            if replay:
                rep = self.idx_tr[torch.tensor(rng.sample(range(len(self.idx_tr)),
                                                          min(replay, len(self.idx_tr))))]
                loss = loss + F.binary_cross_entropy_with_logits(
                    self.head(self.x[rep].to(DEV)), self.y[rep].float().to(DEV))
            self.opt.zero_grad(set_to_none=True)
            loss.backward()
            nn.utils.clip_grad_norm_(self.head.parameters(), 5.0)
            self.opt.step()
            tot += loss.item()
        self.head.eval()
        return tot / max(1, steps)

    def snapshot(self):
        return (copy.deepcopy(self.head.state_dict()), copy.deepcopy(self.opt.state_dict()),
                self.knn_w)

    def restore(self, snap) -> None:
        self.head.load_state_dict(snap[0])
        self.opt.load_state_dict(snap[1])
        self.knn_w = snap[2]
