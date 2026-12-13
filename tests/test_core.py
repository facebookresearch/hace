# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Core checks with a toy task and a scripted agent. No model downloads; runs on CPU."""

import math
import random

import torch

from hace import ranking as R
from hace.loop import ARMS, Config, Loop, mutate, parent, specialist_curriculum
from hace.tasks.base import Task


def view(s, rel, n_rel=None, offset=0, top_k=5):
    return R.View(key=0, prompt="p", s=torch.tensor(s, dtype=torch.float), rel=set(rel),
                  n_rel=len(rel) if n_rel is None else n_rel, offset=offset, top_k=top_k)


def test_parse_and_complete():
    v = view([5, 4, 3, 2, 1], rel={3}, offset=2, top_k=2)
    assert R.parse_ranking("2 1 3", v) == [3, 2]          # IDs 2,1 -> positions 3,2; top_k=2
    assert R.parse_ranking("0", v) == []                 # keep / abstain -> invalid
    assert R.parse_ranking("9 99", v) == []              # out of range
    assert R.complete([3], v) == [3, 0, 1, 2, 4]


def test_ndcg_reference_pool_denominator():
    v = view([3, 2, 1], rel={2}, n_rel=2)                # one of two relevant items is in view
    best = R.ndcg([2, 0, 1], v.rel, v.n_rel, 10)
    assert math.isclose(best, 1 / (1 + 1 / math.log2(3)))
    assert R.ndcg([0, 1, 2], set(), 0, 10) == 0.0


def test_contribution_sign():
    v = view([3, 2, 1], rel={2})
    assert R.contribution("3", v, 10) > 0                # agent puts the target first
    assert R.contribution("1", v, 10) == 0               # same as specialist order
    assert R.contribution("x", v, 10) is None            # invalid


def test_lambda_zero_recovers_specialist():
    v = view([3, 2, 1], rel={2})
    a = R.agent_scores(["3", "3"], v)
    assert R.joint_order(v, a, 0.0) == R.specialist_order(v)
    assert R.joint_order(v, a, 8.0)[0] == 2


def test_crossfit_uses_opposite_fold():
    views = [view([3, 2, 1], rel={2}) for _ in range(4)]
    good = [R.agent_scores(["3"], v) for v in views]
    J, lams = R.crossfit_score(views, good, (5, 10), R.two_folds(4, 0))
    assert all(l > 0 for l in lams) and math.isclose(J, 1.0)


def test_curricula():
    ids = [0, 1, 2, 3]
    ver = {0: False, 1: True, 2: False, 3: True}
    gap = {0: .5, 1: .1, 2: .9, 3: .3}
    rng = random.Random(0)
    assert specialist_curriculum("verified", ids, ver, gap, 3, ids, rng) == [1, 3, 0]
    assert specialist_curriculum("unsuccessful", ids, ver, gap, 1, ids, rng) == [0]
    assert specialist_curriculum("uncertainty", ids, ver, gap, 2, ids, rng) == [1, 3]
    assert sorted(specialist_curriculum("uniform", ids, {}, {}, 0, ids, rng)) == ids


def test_parent_rules():
    rng = random.Random(0)
    arch = [({"x": 0}, 0.1), ({"x": 1}, 0.9)]
    cur = {"x": 2}
    assert parent("meta_harness", arch, cur, rng, None) is cur
    picks = [parent("hace", arch, cur, rng, None)["x"] for _ in range(20)]
    assert set(picks) == {1}                             # tournament of two picks the better one
    h = mutate({"a": 1, "b": True}, {"a": [1, 2], "b": [True, False]}, rng)
    assert h != {"a": 1, "b": True}


class ToyTask(Task):
    """Each instance has 6 candidates; the target is candidate (key % 6). The specialist
    scores are noisy, and a refit moves them toward the label of the trained instances."""
    name = "toy"
    cutoffs = (3, 5)
    harness_space = {"promote_from": [0, 1, 2], "top_k": [1, 3]}
    initial_harness = {"promote_from": 1, "top_k": 3, "spec_curriculum": "verified",
                       "agent_curriculum": "all"}

    def __init__(self):
        self.train_ids, self.val_ids, self.test_ids = list(range(60)), list(range(60, 90)), list(range(90, 120))
        g = torch.Generator().manual_seed(0)
        self.noise = {i: torch.randn(6, generator=g) for i in range(120)}
        self.skill = 0.0

    def views(self, ids, h):
        out = []
        for i in ids:
            s = self.noise[i].clone()
            s[i % 6] += self.skill
            out.append(R.View(key=i, prompt=f"target {i % 6} offset {h['promote_from']}", s=s,
                              rel={i % 6}, n_rel=1, offset=h["promote_from"], top_k=h["top_k"]))
        return out

    def train_specialist(self, ids, steps, seed, calib_ids):
        self.skill += 0.05 * len(ids) / 60
        return 0.0

    def spec_snapshot(self):
        return self.skill

    def spec_restore(self, snap):
        self.skill = snap


class OracleAgent:
    """Names the target with probability p, otherwise a random alternative."""
    def __init__(self, p=0.6):
        self.p, self.rng, self.trained = p, random.Random(0), 0

    def generate(self, prompts, m, **kw):
        out = []
        for pr in prompts:
            tgt, off = int(pr.split()[1]), int(pr.split()[3])
            rs = []
            for _ in range(m):
                c = tgt if self.rng.random() < self.p else self.rng.randrange(6)
                rs.append(str(c - off + 1) if c >= off else "0")
            out.append(rs)
        return out

    def sft(self, prompts, responses, seed=0):
        self.trained += len(prompts)
        self.p = min(0.95, self.p + 0.01)
        return 0.1


def test_every_arm_runs(tmp_path):
    for arm in ARMS:
        agent = OracleAgent()
        cfg = Config(arm=arm, rounds=3, per_round=20, m=4, val_batch=20, spec_budget=10,
                     test_every=3, out=str(tmp_path / f"{arm}.json"))
        log = Loop(ToyTask(), agent, cfg).run()
        assert len(log) == 3 and "test" in log[-1]
        if arm in ("hace", "rest_em", "ttt_discover"):
            assert agent.trained > 0
        else:
            assert agent.trained == 0


def test_rejected_proposal_restores_specialist(tmp_path):
    task = ToyTask()
    task.train_specialist = lambda ids, steps, seed, calib_ids: setattr(task, "skill", -5.0)
    log = Loop(task, OracleAgent(), Config(rounds=2, per_round=20, m=4, val_batch=20,
                                           test_every=0, out=str(tmp_path / "r.json"))).run()
    assert not any(r["accepted"] for r in log) and task.skill == 0.0
