# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Protein function prediction on the CAFA temporal benchmark.

An instance is a (protein, ontology aspect) pair whose new experimental GO terms after t0 are
the labels. The specialist (`specialists.go_head`) scores every GO term from a frozen protein
language model embedding; the reference pool C_i is its top 50 terms in the instance's aspect,
excluding terms known at t0, and Y_i is the set of new terms in that pool. Pools are recomputed
after every specialist update.

Data: `scripts/prepare_cafa.py` then `scripts/embed_proteins.py --backbone ...`.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import json
import random

import numpy as np
import torch

from .. import ranking as R
from ..metrics_protein import cafa_metrics, information_accretion
from ..specialists.go_head import (ASPECTS, DEV, GOSpecialist, Head, child_parent_edges,
                                   parents_in_vocab, train_head)
from .base import Task

BACKBONES = {"esm2_650m": "facebook/esm2_t33_650M_UR50D",
             "prott5_xl": "Rostlab/prot_t5_xl_half_uniref50-enc"}
ASPECT_NAME = {"MFO": "molecular function", "BPO": "biological process",
               "CCO": "cellular component"}
BLEND_GRID = (0.0, 0.25, 0.5, 1.0, 2.0)
POOL = 50

DEFAULTS = {"rounds": 50, "per_round": 192, "m": 4, "val_batch": 256,
            "spec_steps": 750, "spec_budget": 0, "gen_batch": 96}

INSTRUCTION = (
    "Use the protein information, available annotations, and Gene Ontology term descriptions "
    "to select the {k} candidate alternatives most likely to apply to this protein. The "
    "specialist's leading predictions provide additional context.")
OUTPUT = ("Return exactly {k} distinct IDs from Candidate alternatives, ordered from most to "
          "least likely and separated by spaces. Return no other text.")


def add_args(ap):
    ap.add_argument("--backbone", choices=sorted(BACKBONES), default="esm2_650m")
    ap.add_argument("--data_dir", default="data/cafa")
    ap.add_argument("--spec_lr", type=float, default=1e-4)
    ap.add_argument("--spec_bs", type=int, default=256, help="instances per refit step")
    ap.add_argument("--spec_replay", type=int, default=2048,
                    help="head training proteins replayed per refit step; 0 disables replay")
    ap.add_argument("--knn", type=int, default=25, help="homology neighbours; 0 disables")
    ap.add_argument("--n_train", type=int, default=12000)
    ap.add_argument("--n_val", type=int, default=4000)
    ap.add_argument("--n_test", type=int, default=3000)


def build(args) -> Task:
    return ProteinTask(args)


def spec_update(arm: str) -> bool:
    """Only HACE refits the specialist on CAFA."""
    return arm == "hace"


class ProteinTask(Task):
    name = "protein"
    cutoffs = (5, 10)
    harness_space = {
        "n_known": [0, 5, 10, 20],
        "top_k": [1, 3, 5, 10],
        "promote_from": [0, 5, 10, 20],
        "def_chars": [0, 120, 300],
        "show_aspect": [True, False],
        "show_organism": [True, False],
        "spec_curriculum": ["uniform"],   # every refit uses the whole training pool
    }
    initial_harness = {"n_candidates": POOL, "n_known": 10, "top_k": 5, "promote_from": 10,
                       "def_chars": 120, "show_aspect": True, "show_organism": True,
                       "spec_curriculum": "uniform", "agent_curriculum": "all"}

    def __init__(self, a):
        d = Path(a.data_dir)
        self.terms = json.loads((d / "terms.json").read_text())
        labels = json.loads((d / "train_labels.json").read_text())
        bench = json.loads((d / "benchmark.json").read_text())
        seqs = json.loads((d / "sequences.json").read_text())
        emb = torch.load(d / f"emb_{a.backbone}.pt")
        accs, x = emb["acc"], emb["x"].float()
        aid = {p: i for i, p in enumerate(accs)}
        self.vocab = sorted(self.terms)
        tid = {t: i for i, t in enumerate(self.vocab)}
        self.asp_of = torch.tensor([ASPECTS.index(self.terms[t]["aspect"]) for t in self.vocab])

        # t0 labels only, so no specialist input comes from after t0
        y = torch.zeros(len(accs), len(self.vocab), dtype=torch.bool)
        for p, ts in labels.items():
            if p in aid:
                y[aid[p], [tid[t] for t in ts if t in tid]] = True
        bench = [b for b in bench if b["acc"] in aid]
        bench_accs = sorted({b["acc"] for b in bench})
        brow = {p: r for r, p in enumerate(bench_accs)}

        # the head never trains on a benchmark protein
        is_bench = torch.zeros(len(accs), dtype=torch.bool)
        is_bench[[aid[p] for p in bench_accs]] = True
        pool = (~is_bench & y.any(1)).nonzero().flatten()
        pool = pool[torch.randperm(len(pool), generator=torch.Generator().manual_seed(a.seed))]
        cut = int(0.95 * len(pool))
        idx_tr, idx_va = pool[:cut], pool[cut:]

        self.par = parents_in_vocab(d / "raw" / "go-basic.obo", self.vocab)
        ck = d / f"head_{a.backbone}_s{a.seed}.pt"
        head = Head(x.shape[1], len(self.vocab))
        if ck.exists():
            head.load_state_dict(torch.load(ck, map_location="cpu"))
        else:
            head = train_head(x, y, idx_tr, idx_va, seed=a.seed).cpu()
            torch.save(head.state_dict(), ck)
        self.spec = GOSpecialist(head.to(DEV), x, y, idx_tr,
                                 torch.tensor([aid[p] for p in bench_accs]),
                                 child_parent_edges(self.par, self.vocab), knn=a.knn,
                                 lr=a.spec_lr)
        self.y_tr = y[idx_tr].numpy()
        self.spec_bs, self.spec_replay = a.spec_bs, a.spec_replay

        # all new terms of a benchmark protein, every aspect, for the protein-centric metrics
        self.truth = defaultdict(set)
        inst = []
        for b in bench:
            tg = {tid[t] for t in b["targets"] if t in tid}
            self.truth[brow[b["acc"]]] |= tg
            known = [tid[t] for t in sorted(labels.get(b["acc"], [])) if t in tid]
            s = seqs.get(b["acc"], {})
            inst.append({"acc": b["acc"], "aspect": ASPECTS.index(b["aspect"]),
                         "row": brow[b["acc"]], "xrow": aid[b["acc"]], "targets": tg,
                         "known": known, "name": s.get("name") or b["acc"],
                         "org": s.get("org", "")})

        # instances without a true term in the initial pool are left out of every pool
        self.inst = inst
        self.scores = self.spec.scores(self.spec.head_probs())
        first = self._pools(self.scores, range(len(inst)))
        self.inst = [inst[i] for i in range(len(inst)) if first[i][2]]
        self.pool = {j: first[i] for j, i in
                     enumerate(i for i in range(len(inst)) if first[i][2])}
        self.all_ids = list(range(len(self.inst)))

        # split by protein name, so orthologs and the aspects of one protein share a pool
        fam = defaultdict(list)
        for i, r in enumerate(self.inst):
            fam[r["name"].strip().lower()].append(i)
        names = sorted(fam)
        random.Random(a.seed).shuffle(names)
        f = min(1.0, len(self.inst) / (a.n_train + a.n_val + a.n_test))
        caps = (int(a.n_train * f), int(a.n_val * f), int(a.n_test * f))
        parts = ([], [], [])
        for nm in names:
            j = next((j for j in range(3) if len(parts[j]) < caps[j]), None)
            if j is None:
                break
            parts[j].extend(fam[nm])
        self.train_ids, self.val_ids, self.test_ids = parts
        self._ia = None

    # ---- reference pools --------------------------------------------------------------------

    def _pools(self, s, ids) -> dict:
        """id -> (term indices, specialist scores, pool positions of new terms), top POOL."""
        out = {}
        ids = list(ids)
        for a in range(len(ASPECTS)):
            grp = [i for i in ids if self.inst[i]["aspect"] == a]
            if not grp:
                continue
            z = s[[self.inst[i]["row"] for i in grp]]
            z[:, self.asp_of != a] = -float("inf")
            for r, i in enumerate(grp):
                z[r, self.inst[i]["known"]] = -float("inf")
            val, top = z.topk(POOL, dim=1)
            for r, i in enumerate(grp):
                c = top[r].tolist()
                tg = self.inst[i]["targets"]
                out[i] = (c, val[r], {q for q, j in enumerate(c) if j in tg})
        return out

    def _spec_quality(self, pools) -> float:
        """Mean specialist NDCG over the cutoffs, instances with a nonempty Y_i."""
        q = [sum(R.ndcg(list(range(POOL)), rel, len(rel), k) for k in self.cutoffs)
             / len(self.cutoffs) for _, _, rel in pools.values() if rel]
        return sum(q) / max(1, len(q))

    def _refresh(self, calib_ids) -> None:
        """Re-fit the blend weight on `calib_ids` (specialist alone), then recompute pools."""
        probs = self.spec.head_probs()
        if self.spec.votes is not None and calib_ids:
            fit = {w: self._spec_quality(self._pools(self.spec.scores(probs, w), calib_ids))
                   for w in sorted(set(BLEND_GRID) | {self.spec.knn_w})}
            best = max(fit.values())
            if fit[self.spec.knn_w] < best:
                self.spec.knn_w = next(w for w in BLEND_GRID if fit[w] == best)
        self.scores = self.spec.scores(probs)
        self.pool = self._pools(self.scores, self.all_ids)

    # ---- Task interface ---------------------------------------------------------------------

    def _term(self, j: int, h: dict) -> str:
        t = self.terms[self.vocab[j]]
        s = t["name"]
        d = (t.get("def") or "").strip()
        if h["def_chars"] and d:
            s += " — " + d[:h["def_chars"]] + ("…" if len(d) > h["def_chars"] else "")
        return s

    def _prompt(self, r: dict, cands: list, h: dict) -> str:
        k, off = h["top_k"], min(h["promote_from"], len(cands))
        info = [f"Protein: {r['name']}"]
        if h["show_organism"] and r["org"]:
            info.append(f"Organism: {r['org']}")
        if h["show_aspect"]:
            info.append(f"Target ontology aspect: {ASPECT_NAME[ASPECTS[r['aspect']]]}")
        if h["n_known"]:
            known = [self.terms[self.vocab[j]]["name"] for j in r["known"][:h["n_known"]]]
            info.append("Available annotations: " + ("; ".join(known) or "none"))
        parts = [INSTRUCTION.format(k=k), "Protein information\n" + "\n".join(info)]
        if off:
            parts.append("Specialist's leading predictions\n"
                         + "\n".join("- " + self._term(j, h) for j in cands[:off]))
        parts.append("Candidate alternatives\n" + "\n".join(
            f"{n}. {self._term(j, h)}" for n, j in enumerate(cands[off:], 1)))
        parts.append("Output\n" + OUTPUT.format(k=k))
        return "\n\n".join(parts)

    def views(self, ids, harness) -> list[R.View]:
        out = []
        n = harness["n_candidates"]
        for i in ids:
            c, p, rel = self.pool[i]
            c, p = c[:n], p[:n].float()
            rel = {q for q in rel if q < n}
            out.append(R.View(key=i, prompt=self._prompt(self.inst[i], c, harness),
                              s=(p - p.mean()) / (p.std() + 1e-6), rel=rel, n_rel=len(rel),
                              offset=min(harness["promote_from"], len(c)),
                              top_k=harness["top_k"]))
        return out

    def train_specialist(self, ids, steps: int, seed: int, calib_ids) -> float:
        """Eq. 2: BCE on each selected instance's labels (new terms and t0 terms), masked to its
        aspect, plus replay of the head's training proteins; then recalibrate and re-pool."""
        rows = [self.inst[i] for i in ids]
        loss = self.spec.refit([r["xrow"] for r in rows],
                               [sorted(r["targets"] | set(r["known"])) for r in rows],
                               [r["aspect"] for r in rows], self.asp_of, steps,
                               self.spec_bs, self.spec_replay, seed)
        self._refresh(list(calib_ids))
        return loss

    def spec_snapshot(self):
        return self.spec.snapshot(), self.scores, self.pool

    def spec_restore(self, snap) -> None:
        self.spec.restore(snap[0])
        self.scores, self.pool = snap[1], snap[2]

    def report(self, views, scores, lam) -> dict:
        """NDCG@5/10 and their mean (`score`), Recall@10, and Fmax, AUPR, Smin of the joint
        prediction. For the CAFA metrics the joint score s + lam * a of each pool is mapped
        back to the probability scale (s is the standardised pool score), which leaves terms
        outside the pool at the specialist's score; rows are test proteins and the truth is
        every new term of the protein."""
        out = super().report(views, scores, lam)
        rec = [len(set(R.joint_order(v, a, lam)[:10]) & v.rel) / v.n_rel if v.n_rel else 0.0
               for v, a in zip(views, scores)]
        out["recall10"] = sum(rec) / max(1, len(rec))

        joint = self.scores.clone()
        for v, a in zip(views, scores):
            c, p, _ = self.pool[v.key]
            row = self.inst[v.key]["row"]
            joint[row, c[:v.n]] += (p[:v.n].float().std() + 1e-6) * lam * a.float()
        rows = sorted({self.inst[v.key]["row"] for v in views})
        truth = np.zeros((len(rows), len(self.vocab)), dtype=bool)
        for r, b in enumerate(rows):
            truth[r, list(self.truth[b])] = True
        if self._ia is None:
            self._ia = information_accretion(self.y_tr, self.par, self.vocab)
        out.update(cafa_metrics(joint[rows].numpy(), truth, self._ia))
        return out
