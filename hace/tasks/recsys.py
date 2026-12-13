# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Sequential recommendation on MovieLens-1M and Amazon Beauty, CDs, Sports and Toys.

An instance is a user. The specialist (SASRec, HSTU or Wukong) scores the item vocabulary
from the user's history. The reference pool C_i is its top `n_candidates` items, excluding
padding and items in the input history, and is recomputed after every specialist update.
Y_i is the held-out target when it lies in C_i and is empty otherwise.

Users are partitioned into disjoint train, validation and test pools. Train and validation
users predict their second to last interaction from the history before it; test users
predict their last interaction from a history that includes the second to last.
"""

from __future__ import annotations

import copy
import random

import torch
import torch.nn.functional as F

from .. import ranking as R
from ..data_recsys import DATASETS, leave_two_out, load, pad_left
from ..specialists import build_backbone
from .base import Task

DEV = "cuda" if torch.cuda.is_available() else "cpu"

# Appendix C.3; the rest of Config keeps its shared defaults.
DEFAULTS = {"m": 8, "spec_steps": 200, "per_round": 192}

# Prompts of Appendix "Harness Engineering", recommendation.
RANK = ("Use the user's interaction history and the available item metadata to select the "
        "{k} candidate alternatives that best match the user's preferences.")
CONTEXT = " The specialist's leading predictions provide additional context."
RANK_OUT = ("Return exactly {k} distinct IDs from Candidate alternatives, ordered from best "
            "to worst and separated by spaces. Return no other text.")
SINGLE = ("Use the user's interaction history and the available item metadata to identify "
          "the best candidate alternative. Compare it with the lowest ranked item among the "
          "specialist's leading predictions.")
SINGLE_OUT = ("If this alternative is a better match for the user, return its integer ID. "
              "Otherwise, return 0. Return one integer and no other text.")


def add_args(ap):
    ap.add_argument("--dataset", choices=DATASETS, default="amz_toys")
    ap.add_argument("--backbone", choices=("sasrec", "hstu", "wukong"), default="sasrec")
    ap.add_argument("--data_dir", default="data/recsys")
    ap.add_argument("--specialist_ckpt", default="",
                    help="default checkpoints/recsys/<backbone>_<dataset>_s<seed>.pt")
    ap.add_argument("--spec_lr", type=float, default=1e-4)
    ap.add_argument("--spec_bs", type=int, default=0,
                    help="selected users per specialist step; 0 uses all of them")
    ap.add_argument("--spec_replay", type=int, default=256,
                    help="replayed training prefixes per specialist step (Eq. replay); 0 "
                         "disables replay")
    ap.add_argument("--train_users", type=int, default=1500)
    ap.add_argument("--val_users", type=int, default=2000)
    ap.add_argument("--test_users", type=int, default=4000)


def spec_update(arm: str) -> bool:
    return True


def build(args) -> Task:
    return RecTask(args)


class RecTask(Task):
    name = "recsys"
    cutoffs = (5, 10)
    harness_space = {"n_history": [5, 10, 15, 25, 40], "top_k": [1, 3, 5, 10],
                     "promote_from": [0, 5, 10, 20], "show_year": [True, False],
                     "show_genre": [True, False]}
    initial_harness = {"n_candidates": 50, "n_history": 15, "top_k": 5, "promote_from": 10,
                       "n_promote": 1, "show_year": True, "show_genre": True,
                       "spec_curriculum": "verified", "agent_curriculum": "all"}

    def __init__(self, args):
        data = load(args.dataset, args.data_dir)
        self.items = data["items"]
        tr, va, te = leave_two_out(data["seqs"])

        pool = [u for u in sorted(tr) if len(tr[u]) >= 3]
        random.Random(args.seed).shuffle(pool)
        n_tr, n_va, n_te = args.train_users, args.val_users, args.test_users
        f = min(1.0, len(pool) / (n_tr + n_va + n_te))   # small datasets scale all three
        a, b = int(n_tr * f), int(n_tr * f) + int(n_va * f)
        self.train_ids, self.val_ids = pool[:a], pool[a:b]
        self.test_ids = pool[b:] if f < 1 else pool[b:b + n_te]
        # (input history, target)
        self.inst = {u: (tr[u], va[u]) for u in self.train_ids + self.val_ids}
        self.inst.update({u: (tr[u] + [va[u]], te[u]) for u in self.test_ids})
        # replay draws prefixes of the initial specialist's training sequences
        self.tr = tr
        self.replay_users = [u for u in sorted(tr) if len(tr[u]) >= 2]

        path = args.specialist_ckpt or \
            f"checkpoints/recsys/{args.backbone}_{args.dataset}_s{args.seed}.pt"
        ck = torch.load(path, map_location=DEV, weights_only=True)
        self.model = build_backbone(ck["kind"], ck["cfg"]).to(DEV)
        self.model.load_state_dict(ck["state"])
        self.model.eval()
        self.L = ck["cfg"]["max_len"]
        self.opt = torch.optim.AdamW(self.model.parameters(), lr=args.spec_lr, weight_decay=0.0)
        self.spec_bs, self.n_replay = args.spec_bs, args.spec_replay
        self.n_pool = self.initial_harness["n_candidates"]
        self._pools: dict = {}                    # user -> (pool items, standardised scores)

    # ---- reference pools ----------------------------------------------------------------

    @torch.no_grad()
    def pools(self, users):
        """Top-n items of the current specialist and their logits standardised per user."""
        need = [u for u in dict.fromkeys(users) if u not in self._pools]
        self.model.eval()
        for b in range(0, len(need), 256):
            ch = need[b:b + 256]
            lg = self.model.score(torch.tensor([pad_left(self.inst[u][0], self.L) for u in ch],
                                               device=DEV)).float()
            lg[:, 0] = -float("inf")
            for r, u in enumerate(ch):
                lg[r, torch.tensor(self.inst[u][0], device=DEV)] = -float("inf")
            v, idx = lg.topk(self.n_pool, dim=1)
            z = (v - v.mean(1, keepdim=True)) / v.std(1, keepdim=True).clamp_min(1e-6)
            for r, u in enumerate(ch):
                self._pools[u] = (idx[r].tolist(), z[r].cpu())
        return [self._pools[u] for u in users]

    # ---- views and prompts --------------------------------------------------------------

    def item_line(self, i: int, h: dict) -> str:
        m = self.items.get(i, {})
        t = m.get("title") or f"Item {i}"
        if h["show_year"] and m.get("year"):
            t += f" ({m['year']})"
        if h["show_genre"] and m.get("category"):
            t += f" [{m['category']}]"
        return t

    def prompt(self, u, cands: list, h: dict) -> str:
        p, k = h["promote_from"], h["top_k"]
        single = k == 1 and p > 0
        line = lambda i: self.item_line(i, h)
        parts = [SINGLE if single else RANK.format(k=k) + (CONTEXT if p else ""),
                 "Interaction history\n" + "\n".join(
                     "- " + line(i) for i in self.inst[u][0][-h["n_history"]:])]
        if p:
            parts.append("Specialist's leading predictions\n"
                         + "\n".join("- " + line(i) for i in cands[:p]))
        parts.append("Candidate alternatives\n"
                     + "\n".join(f"{j}. {line(i)}" for j, i in enumerate(cands[p:], 1)))
        parts.append("Output\n" + (SINGLE_OUT if single else RANK_OUT.format(k=k)))
        return "\n\n".join(parts)

    def views(self, ids, harness) -> list[R.View]:
        n = harness["n_candidates"]
        out = []
        for u, (cands, z) in zip(ids, self.pools(ids)):
            cands, target = cands[:n], self.inst[u][1]
            rel = {cands.index(target)} if target in cands else set()
            out.append(R.View(key=u, prompt=self.prompt(u, cands, harness), s=z[:n], rel=rel,
                              n_rel=len(rel), offset=harness["promote_from"],
                              top_k=harness["top_k"]))
        return out

    # ---- specialist ---------------------------------------------------------------------

    def train_specialist(self, ids, steps: int, seed: int, calib_ids) -> float:
        """Eq. 2 with the replay term: next-item cross-entropy on the selected users (target =
        second to last interaction) plus `spec_replay` random prefixes of training sequences
        per step, as one batch mean (uniform replay weights up to a constant factor). The
        optimizer persists across rounds. Pools are recomputed lazily afterwards; there is no
        stored calibration, so `calib_ids` is unused."""
        rng = random.Random(seed)
        sel = [u for u in ids if u in self.inst]
        self.model.train()
        tot = nb = 0
        for _ in range(steps):
            sub = rng.sample(sel, self.spec_bs) if 0 < self.spec_bs < len(sel) else sel
            xs = [pad_left(self.inst[u][0], self.L) for u in sub]
            ys = [self.inst[u][1] for u in sub]
            for u in rng.sample(self.replay_users, min(self.n_replay, len(self.replay_users))):
                c = rng.randint(1, len(self.tr[u]) - 1)
                xs.append(pad_left(self.tr[u][:c], self.L))
                ys.append(self.tr[u][c])
            if not xs:
                break
            loss = F.cross_entropy(self.model.score(torch.tensor(xs, device=DEV)),
                                   torch.tensor(ys, device=DEV))
            self.opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), 5.0)
            self.opt.step()
            tot += loss.item()
            nb += 1
        self.model.eval()
        self._pools = {}
        return tot / max(1, nb)

    def spec_snapshot(self):
        return ({k: v.detach().clone() for k, v in self.model.state_dict().items()},
                copy.deepcopy(self.opt.state_dict()), self._pools)

    def spec_restore(self, snap) -> None:
        state, opt, pools = snap
        self.model.load_state_dict(state)
        self.opt.load_state_dict(opt)
        self._pools = pools
        self.model.eval()

    # ---- evaluation ---------------------------------------------------------------------

    def report(self, views, scores, lam) -> dict:
        """NDCG@5, NDCG@10 and HR@10 of the joint ranking; users whose target is outside the
        pool count as misses."""
        out = super().report(views, scores, lam)
        out["hr10"] = sum(bool(v.rel & set(R.joint_order(v, a, lam)[:10]))
                          for v, a in zip(views, scores)) / max(1, len(views))
        return out
