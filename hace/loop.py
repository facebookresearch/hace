# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The HACE round (Section 3, Appendix C) and the compared self-improvement methods.

All methods share one loop. They differ in how a harness proposal draws its parent and in how
the agent is updated:

  arm            harness parent                          agent update
  hace           tournament of two archive entries       best verified response (Eq. 5)
  rest_em        harness fixed                           best verified response
  ttt_discover   harness fixed                           self-consistent response
  meta_harness   current harness                         none
  openevolve     uniform over the archive's top four     none
  dgm            whole archive, score / (1 + children)   none

A proposal (H', S') is accepted only when the paired cross-fitted score on a fresh
validation batch improves (Eq. 4). Arms with a fixed harness still propose S' when the task
refits the specialist for every method.
"""

from __future__ import annotations

import json
import math
import random
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import ranking as R

ARMS = ("hace", "rest_em", "ttt_discover", "meta_harness", "openevolve", "dgm")
SEARCHES = {"hace", "meta_harness", "openevolve", "dgm"}
CURRICULA = {"spec_curriculum": ["verified", "unsuccessful", "uncertainty", "uniform"],
             "agent_curriculum": ["all", "top_half"]}


@dataclass
class Config:
    arm: str = "hace"
    rounds: int = 30
    seed: int = 0
    per_round: int = 192          # training instances explored per round
    m: int = 8                    # responses per instance
    val_batch: int = 256          # |B_t| = min(val_batch, |D_val|)
    spec_steps: int = 200
    spec_budget: int = 64         # instances selected for specialist training; 0 = whole pool
    spec_update: bool = True      # whether this arm refits the specialist
    gen_batch: int = 96
    max_new: int = 48
    temperature: float = 1.0
    top_p: float = 0.95
    test_every: int = 5
    out: str = "runs/run.json"


# ---- harness search -----------------------------------------------------------------------

def mutate(h: dict, space: dict, rng: random.Random) -> dict:
    """Change one or two categorical fields to a different value."""
    fields = [f for f in sorted(space) if len(space[f]) > 1]
    new = dict(h)
    for f in rng.sample(fields, min(len(fields), rng.choice((1, 2)))):
        new[f] = rng.choice([v for v in space[f] if v != h[f]])
    return new


def parent(arm: str, archive: list, current: dict, rng: random.Random, children: Counter) -> dict:
    if arm == "meta_harness" or not archive:
        return current
    if arm == "hace":
        if len(archive) == 1:
            return archive[0][0]
        a, b = rng.sample(archive, 2)
        return (a if a[1] >= b[1] else b)[0]
    if arm == "openevolve":
        return rng.choice(sorted(archive, key=lambda e: -e[1])[:4])[0]
    if arm == "dgm":
        scores = [e[1] for e in archive]
        lo, span = min(scores), (max(scores) - min(scores)) or 1.0
        w = [1 / (1 + math.exp(-4 * ((s - lo) / span - 0.5))) / (1 + children[i])
             for i, s in enumerate(scores)]
        i = rng.choices(range(len(archive)), weights=w)[0]
        children[i] += 1
        return archive[i][0]
    raise ValueError(arm)


# ---- curricula ----------------------------------------------------------------------------

def specialist_curriculum(kind, ids, verified, gap, budget, pool, rng):
    """I_t^S. Verified and unsuccessful select in pool order, truncate at the budget and fill
    shortfalls from the remaining instances; uncertainty prefers small top-two margins of
    s + a; uniform samples the specialist's training pool without exploration."""
    if kind == "uniform":
        return list(pool) if not budget or budget >= len(pool) else rng.sample(list(pool), budget)
    budget = budget or len(ids)
    if kind == "uncertainty":
        return sorted(ids, key=lambda i: gap[i])[:budget]
    want = (lambda i: verified[i]) if kind == "verified" else (lambda i: not verified[i])
    first = [i for i in ids if want(i)]
    return (first + [i for i in ids if not want(i)])[:budget]


def best_verified(views, texts, k):
    """Each eligible instance's original response with the largest positive contribution."""
    out = []
    for v, ts in zip(views, texts):
        scored = [(R.contribution(t, v, k), t) for t in ts]
        scored = [(c, t) for c, t in scored if c is not None and c > 0]
        if scored:
            c, t = max(scored, key=lambda x: x[0])
            out.append((c, v.prompt, t))
    return out


def self_consistent(views, texts):
    """TTT-Discover signal: a response whose first pick most samples agree on."""
    out = []
    for v, ts in zip(views, texts):
        firsts = [(R.parse_ranking(t, v) or [None])[0] for t in ts]
        top, n = Counter(f for f in firsts if f is not None).most_common(1)[0] if any(
            f is not None for f in firsts) else (None, 0)
        if top is not None and n >= max(2, math.ceil(len(ts) / 2)):
            out.append((float(n), v.prompt, ts[firsts.index(top)]))
    return out


# ---- the loop -----------------------------------------------------------------------------

class Loop:
    def __init__(self, task, agent, cfg: Config):
        assert cfg.arm in ARMS, cfg.arm
        self.task, self.agent, self.cfg = task, agent, cfg
        self.rng = random.Random(cfg.seed)
        self.space = {**CURRICULA, **task.harness_space}
        self.harness = dict(task.initial_harness)
        self.archive: list[tuple[dict, float]] = []
        self.children: Counter = Counter()
        self.log: list[dict] = []

    def respond(self, views):
        if not views:
            return []
        c = self.cfg
        return self.agent.generate([v.prompt for v in views], c.m, max_new=c.max_new,
                                   temperature=c.temperature, top_p=c.top_p, batch=c.gen_batch)

    def score(self, ids, harness, folds):
        views = self.task.views(ids, harness)
        a = [R.agent_scores(ts, v) for v, ts in zip(views, self.respond(views))]
        J, lams = R.crossfit_score(views, a, self.task.cutoffs, folds)
        return J, lams, views, a

    def test(self, val_views, val_scores):
        """Final evaluation: lambda fitted on the validation batch, applied to the test pool."""
        lam = R.fit_lambda(val_views, val_scores, self.task.cutoffs)
        views = self.task.views(self.task.test_ids, self.harness)
        a = [R.agent_scores(ts, v) for v, ts in zip(views, self.respond(views))]
        return {"lambda": lam, **self.task.report(views, a, lam)}

    def round(self, t: int) -> dict:
        task, c, rng = self.task, self.cfg, self.rng
        k = task.k_verify(self.harness)
        searches = c.arm in SEARCHES
        refits = c.spec_update
        rec = {"round": t, "harness": dict(self.harness)}

        # 1. harness proposal
        h_new = mutate(parent(c.arm, self.archive, self.harness, rng, self.children),
                       self.space, rng) if searches else dict(self.harness)

        # 2. paired validation batch, incumbent scored first with A_t fixed
        val = rng.sample(task.val_ids, min(c.val_batch, len(task.val_ids)))
        folds = R.two_folds(len(val), seed=c.seed * 100003 + t)
        accepted = False
        if searches or refits:
            J_old, _, v_old, a_old = self.score(val, self.harness, folds)
            snap = task.spec_snapshot() if refits else None
            if refits:
                # 3. exploration under (S_t, H', A_t) and the specialist curriculum
                ids = rng.sample(task.train_ids, min(c.per_round, len(task.train_ids)))
                kind = h_new["spec_curriculum"]
                verified, gap = {}, {}
                if kind != "uniform":
                    views = task.views(ids, h_new)
                    for i, v, ts in zip(ids, views, self.respond(views)):
                        verified[i] = any((R.contribution(x, v, task.k_verify(h_new)) or 0) > 0
                                          for x in ts)
                        z = sorted((v.s + R.agent_scores(ts, v)).tolist(), reverse=True)
                        gap[i] = z[0] - z[1] if len(z) > 1 else 0.0
                chosen = specialist_curriculum(kind, ids, verified, gap, c.spec_budget,
                                               task.spec_pool, rng)
                in_batch = set(val)
                calib = [i for i in task.val_ids if i not in in_batch]
                rec["spec_loss"] = task.train_specialist(chosen, c.spec_steps,
                                                         seed=c.seed * 7919 + t, calib_ids=calib)
                rec["spec_selected"] = len(chosen)
            # 4. joint selection (Eq. 4)
            J_new, _, v_new, a_new = self.score(val, h_new, folds)
            accepted = J_new > J_old
            rec.update(J_current=J_old, J_proposal=J_new, accepted=accepted)
            if accepted:
                self.harness = h_new
                self.archive.append((dict(h_new), J_new))
                v_ret, a_ret = v_new, a_new
            else:
                if refits:
                    task.spec_restore(snap)
                v_ret, a_ret = v_old, a_old
        else:
            v_ret = a_ret = None

        # 5. agent learning on fresh responses under the retained pair
        if c.arm in ("hace", "rest_em", "ttt_discover"):
            ids = rng.sample(task.train_ids, min(c.per_round, len(task.train_ids)))
            views = task.views(ids, self.harness)
            texts = self.respond(views)
            if c.arm == "ttt_discover":
                pairs = self_consistent(views, texts)
            else:
                pairs = best_verified(views, texts, task.k_verify(self.harness))
                if c.arm == "hace" and self.harness["agent_curriculum"] == "top_half" and pairs:
                    pairs = sorted(pairs, key=lambda x: -x[0])[:max(1, len(pairs) // 2)]
            rec["agent_examples"] = len(pairs)
            if pairs:
                rec["agent_loss"] = self.agent.sft([p for _, p, _ in pairs],
                                                   [r for _, _, r in pairs], seed=c.seed + t)

        if c.test_every and (t + 1) % c.test_every == 0 or t + 1 == c.rounds:
            if v_ret is None:
                _, _, v_ret, a_ret = self.score(val, self.harness, folds)
            rec["test"] = self.test(v_ret, a_ret)
        return rec

    def run(self) -> list[dict]:
        out = Path(self.cfg.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if self.cfg.arm in SEARCHES:
            val = self.rng.sample(self.task.val_ids, min(self.cfg.val_batch, len(self.task.val_ids)))
            J0, *_ = self.score(val, self.harness, R.two_folds(len(val), self.cfg.seed))
            self.archive.append((dict(self.harness), J0))
        for t in range(self.cfg.rounds):
            t0 = time.time()
            rec = self.round(t)
            rec["seconds"] = round(time.time() - t0, 1)
            self.log.append(rec)
            print(json.dumps({k: v for k, v in rec.items() if k != "harness"}), flush=True)
            out.write_text(json.dumps({"config": vars(self.cfg), "task": self.task.name,
                                       "harness": self.harness, "archive": self.archive,
                                       "rounds": self.log}, indent=1, default=str))
        return self.log
