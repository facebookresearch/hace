# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Residual energy head on frozen CHGNet descriptors.

CHGNet (Deng et al., 2023) stays frozen. Its single-point energy, turned into a predicted
energy above the convex hull, is the base prediction `e0`. A small network on the frozen
CHGNet crystal features (plus composition fractions) adds a residual, so the specialist
predicts `e0 + head(x)`. The output layer starts at zero, so the untrained head reproduces
CHGNet exactly. Only the head is trained (Eq. 2).
"""

from __future__ import annotations

import copy

import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

DEV = "cuda" if torch.cuda.is_available() else "cpu"


class ResidualEnergyHead:
    """Predicted energy above hull (eV/atom) for every structure row."""

    def __init__(self, feat: np.ndarray, e0: np.ndarray, hidden: int = 512, lr: float = 1e-4,
                 batch: int = 512, huber: float = 0.2, seed: int = 0):
        torch.manual_seed(seed)
        self.x = torch.tensor(feat, dtype=torch.float32, device=DEV)
        self.e0 = torch.tensor(e0, dtype=torch.float32, device=DEV)
        d = self.x.shape[1]
        self.net = nn.Sequential(nn.LayerNorm(d), nn.Linear(d, hidden), nn.GELU(),
                                 nn.Dropout(0.1), nn.Linear(hidden, 1)).to(DEV)
        nn.init.zeros_(self.net[-1].weight)
        nn.init.zeros_(self.net[-1].bias)
        self.opt = torch.optim.AdamW(self.net.parameters(), lr=lr, weight_decay=1e-2)
        self.batch, self.huber = batch, huber

    @torch.no_grad()
    def predict(self) -> np.ndarray:
        self.net.eval()
        out = torch.cat([self.net(self.x[i:i + 8192]).squeeze(-1)
                         for i in range(0, len(self.x), 8192)])
        return (self.e0 + out).cpu().numpy()

    def fit(self, rows, target: np.ndarray, steps: int, seed: int) -> float:
        """Huber loss of the corrected prediction against the DFT energy above hull."""
        rows = torch.as_tensor(np.asarray(rows), dtype=torch.long, device=DEV)
        if len(rows) == 0 or steps <= 0:
            return 0.0
        y = torch.tensor(target, dtype=torch.float32, device=DEV)
        g = torch.Generator().manual_seed(seed)
        self.net.train()
        loss = torch.zeros(())
        for _ in range(steps):
            b = rows[torch.randperm(len(rows), generator=g)[:self.batch].to(DEV)]
            pred = self.e0[b] + self.net(self.x[b]).squeeze(-1)
            loss = F.huber_loss(pred, y[b], delta=self.huber)
            self.opt.zero_grad(set_to_none=True)
            loss.backward()
            self.opt.step()
        return float(loss.detach())

    def snapshot(self):
        return copy.deepcopy(self.net.state_dict()), copy.deepcopy(self.opt.state_dict())

    def restore(self, snap) -> None:
        self.net.load_state_dict(snap[0])
        self.opt.load_state_dict(snap[1])
