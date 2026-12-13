# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Wukong: stacked factorization-machine network, adapted to next-item retrieval.

Zhang et al., "Wukong: Towards a Scaling Law for Large-Scale Recommendation", ICML 2024
(arXiv:2403.02545). Each layer places a factorization-machine block (FMB) beside a linear
compression block (LCB) and adds their merged output to a residual. The FMB is
MLP(LN(FM(X))) with a low-rank projection of the feature axis, as in the paper.

The published model scores user-item pairs from tabular features. Here each history position
is one feature embedding, so the stack forms interactions between the items a user consumed;
the last position is l2 normalised and scored against the item table with temperature 0.05,
the same retrieval protocol as the HSTU specialist.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F
from torch import Tensor, nn


@dataclass
class WukongConfig:
    n_items: int
    d_model: int = 256
    n_layers: int = 3
    n_fm: int = 16          # rank of the projection in the FMB
    d_lcb: int = 128        # width of the LCB
    max_len: int = 50
    dropout: float = 0.2
    temperature: float = 0.05


class WukongLayer(nn.Module):
    def __init__(self, cfg: WukongConfig) -> None:
        super().__init__()
        n = cfg.max_len
        self.norm = nn.LayerNorm(cfg.d_model)
        self.fm_proj = nn.Linear(n, cfg.n_fm, bias=False)
        self.fm_norm = nn.LayerNorm(cfg.n_fm)
        self.fm_mlp = nn.Sequential(nn.Linear(cfg.n_fm, cfg.d_model), nn.ReLU(),
                                    nn.Linear(cfg.d_model, cfg.d_model))
        self.lcb = nn.Sequential(nn.Linear(n, cfg.d_lcb, bias=False),
                                 nn.Linear(cfg.d_lcb, n, bias=False))
        self.merge = nn.Linear(2 * cfg.d_model, cfg.d_model)
        self.drop = nn.Dropout(cfg.dropout)

    def forward(self, x: Tensor) -> Tensor:                     # x: [B, n, D]
        z = self.norm(x)
        zt = z.transpose(1, 2)                                   # [B, D, n]
        p = self.fm_proj(zt).transpose(1, 2)                     # [B, n_fm, D]
        inter = p @ z.transpose(1, 2) / (z.shape[-1] ** 0.5)     # [B, n_fm, n]
        fm = self.fm_mlp(self.fm_norm(inter.transpose(1, 2)))    # [B, n, D]
        lc = self.lcb(zt).transpose(1, 2)                        # [B, n, D]
        return x + self.drop(self.merge(torch.cat([fm, lc], dim=-1)))


class Wukong(nn.Module):
    def __init__(self, cfg: WukongConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.item = nn.Embedding(cfg.n_items + 1, cfg.d_model, padding_idx=0)
        self.pos = nn.Embedding(cfg.max_len, cfg.d_model)
        self.blocks = nn.ModuleList(WukongLayer(cfg) for _ in range(cfg.n_layers))
        self.ln = nn.LayerNorm(cfg.d_model)
        self.drop = nn.Dropout(cfg.dropout)
        nn.init.normal_(self.item.weight, std=0.02)
        nn.init.normal_(self.pos.weight, std=0.02)
        with torch.no_grad():
            self.item.weight[0].zero_()

    def encode(self, seq: Tensor) -> Tensor:
        """seq: [B, max_len] item ids, left-padded with 0. Padding rows are re-zeroed after
        every layer so they do not enter the interactions."""
        pad = seq.eq(0)[..., None]
        x = self.item(seq) * (self.cfg.d_model ** 0.5) + self.pos.weight[:seq.shape[1]]
        x = self.drop(x.masked_fill(pad, 0.0))
        for blk in self.blocks:
            x = blk(x).masked_fill(pad, 0.0)
        return F.normalize(self.ln(x)[:, -1], dim=-1)

    def score(self, seq: Tensor) -> Tensor:
        """Logits over the item vocabulary, [B, n_items + 1]; index 0 is padding."""
        w = F.normalize(self.item.weight, dim=-1)
        return self.encode(seq) @ w.t() / self.cfg.temperature
