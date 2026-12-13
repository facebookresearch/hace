# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""What a task provides to the loop.

A task owns the specialist, the three disjoint pools and the prompt construction. The loop
only sees instance ids, harness dicts and `ranking.View`s.
"""

from __future__ import annotations

from .. import ranking as R


class Task:
    name = "task"
    cutoffs: tuple = (5, 10)          # K in Eq. (validation score)
    harness_space: dict = {}          # searched presentation fields -> candidate values
    initial_harness: dict = {}        # must also set spec_curriculum and agent_curriculum

    train_ids: list = []              # D_train: exploration, agent and specialist training
    val_ids: list = []                # D_val: joint selection and calibration
    test_ids: list = []               # D_test: final evaluation only

    @property
    def spec_pool(self) -> list:
        """Instances the uniform curriculum samples from."""
        return self.train_ids

    def k_verify(self, harness: dict) -> int:
        """Verification cutoff k_H."""
        return max(self.cutoffs)

    def views(self, ids, harness) -> list[R.View]:
        raise NotImplementedError

    def train_specialist(self, ids, steps: int, seed: int, calib_ids) -> float:
        """Eq. 2 on the selected training instances with their task labels, then refresh the
        reference pools and any stored calibration (fitted on `calib_ids` only)."""
        raise NotImplementedError

    def spec_snapshot(self):
        """Parameters, optimizer state, calibration and cached pools."""
        raise NotImplementedError

    def spec_restore(self, snap) -> None:
        raise NotImplementedError

    def report(self, views, scores, lam) -> dict:
        """Test metrics of the joint prediction at weight lam."""
        out = {}
        for k in sorted(set(self.cutoffs) | {10}):
            out[f"ndcg{k}"] = sum(R.ndcg(R.joint_order(v, a, lam), v.rel, v.n_rel, k)
                                  for v, a in zip(views, scores)) / max(1, len(views))
        out["score"] = sum(out[f"ndcg{k}"] for k in self.cutoffs) / len(self.cutoffs)
        return out
