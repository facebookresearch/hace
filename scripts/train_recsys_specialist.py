# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Train the initial recommendation specialist to convergence.

    python scripts/train_recsys_specialist.py --dataset amz_toys --backbone sasrec --seed 0

Every user's history excluding the last two interactions is the training data. Each step
cuts each sequence at a random position and applies next-item cross-entropy over the item
vocabulary. Every second epoch, HR@10 on the second to last interaction selects the
checkpoint; training stops after `patience` evaluations without improvement.
"""

from __future__ import annotations

import argparse
import dataclasses
import random
import sys
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as F

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hace.data_recsys import DATASETS, leave_two_out, load, pad_left  # noqa: E402
from hace.specialists import build_backbone  # noqa: E402

DEV = "cuda" if torch.cuda.is_available() else "cpu"


@torch.no_grad()
def evaluate(model, hist, target, users, L, bs=512):
    """Full-catalogue HR@k and NDCG@k, excluding padding and history items."""
    model.eval()
    ks = (5, 10)
    hr, nd = dict.fromkeys(ks, 0.0), dict.fromkeys(ks, 0.0)
    for b in range(0, len(users), bs):
        ch = users[b:b + bs]
        lg = model.score(torch.tensor([pad_left(hist[u], L) for u in ch], device=DEV)).float()
        lg[:, 0] = -float("inf")
        for r, u in enumerate(ch):
            lg[r, torch.tensor(hist[u], device=DEV)] = -float("inf")
        y = torch.tensor([target[u] for u in ch], device=DEV)
        rank = (lg > lg.gather(1, y[:, None])).sum(1) + 1
        for k in ks:
            hit = rank <= k
            hr[k] += float(hit.sum())
            nd[k] += float((1 / torch.log2(rank[hit].float() + 1)).sum())
    n = max(1, len(users))
    return {**{f"hr{k}": hr[k] / n for k in ks}, **{f"ndcg{k}": nd[k] / n for k in ks}}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", choices=DATASETS, required=True)
    ap.add_argument("--backbone", choices=("sasrec", "hstu", "wukong"), required=True)
    ap.add_argument("--data_dir", default="data/recsys")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--max_len", type=int, default=50)
    ap.add_argument("--epochs", type=int, default=120)
    ap.add_argument("--patience", type=int, default=8)
    ap.add_argument("--lr", type=float, default=1e-3)
    ap.add_argument("--bs", type=int, default=256)
    ap.add_argument("--eval_users", type=int, default=4000)
    ap.add_argument("--out", default="", help="default checkpoints/recsys/<backbone>_<dataset>"
                                              "_s<seed>.pt")
    a = ap.parse_args()
    random.seed(a.seed)
    np.random.seed(a.seed)
    torch.manual_seed(a.seed)

    data = load(a.dataset, a.data_dir)
    tr, va, te = leave_two_out(data["seqs"])
    users = sorted(tr)
    L = a.max_len
    model = build_backbone(a.backbone, {"n_items": data["n_items"], "max_len": L}).to(DEV)
    opt = torch.optim.AdamW(model.parameters(), lr=a.lr, weight_decay=0.0)
    rng = random.Random(a.seed)
    best, state, bad = -1.0, None, 0
    for ep in range(a.epochs):
        model.train()
        order = [u for u in users if len(tr[u]) >= 2]
        rng.shuffle(order)
        tot = nb = 0
        for b in range(0, len(order), a.bs):
            xs, ys = [], []
            for u in order[b:b + a.bs]:
                c = rng.randint(1, len(tr[u]) - 1)
                xs.append(pad_left(tr[u][:c], L))
                ys.append(tr[u][c])
            loss = F.cross_entropy(model.score(torch.tensor(xs, device=DEV)),
                                   torch.tensor(ys, device=DEV))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
            opt.step()
            tot += loss.item()
            nb += 1
        if ep % 2 == 1:
            r = evaluate(model, tr, va, users[:a.eval_users], L)["hr10"]
            if r > best:
                best, bad = r, 0
                state = {k: v.detach().clone() for k, v in model.state_dict().items()}
            else:
                bad += 1
            print(f"epoch {ep} loss {tot / max(1, nb):.4f} val HR@10 {r:.4f} best {best:.4f}",
                  flush=True)
            if bad >= a.patience:
                break
    if state is not None:
        model.load_state_dict(state)
    test = evaluate(model, {u: tr[u] + [va[u]] for u in users}, te, users, L)
    print("test", {k: round(v, 4) for k, v in test.items()}, flush=True)
    out = Path(a.out or f"checkpoints/recsys/{a.backbone}_{a.dataset}_s{a.seed}.pt")
    out.parent.mkdir(parents=True, exist_ok=True)
    torch.save({"kind": a.backbone, "cfg": dataclasses.asdict(model.cfg),
                "state": model.state_dict()}, out)
    print(f"saved {out}", flush=True)


if __name__ == "__main__":
    main()
