# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""HSTU: hierarchical sequential transduction units, dense retrieval form.

Zhai et al., "Actions Speak Louder than Words: Trillion-Parameter Sequential Transducers for
Generative Recommendations", ICML 2024 (arXiv:2402.17152). A dense reimplementation of the
published block: one fused U, V, Q, K projection with SiLU, pointwise SiLU attention
normalised by length instead of softmax, a learned relative position bias, gating of the
normalised attention output by U, and a residual. User and item embeddings are l2
normalised and scored with temperature 0.05, as in the paper's retrieval setting.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
import torch.nn.functional as F
from torch import Tensor, nn


@dataclass
class HSTUConfig:
    n_items: int
    d_model: int = 64
    n_blocks: int = 4
    n_heads: int = 4
    dv: int = 16
    dqk: int = 16
    max_len: int = 50
    dropout: float = 0.5
    num_buckets: int = 128
    temperature: float = 0.05


class HSTUBlock(nn.Module):
    def __init__(self, cfg: HSTUConfig) -> None:
        super().__init__()
        self.nh, self.dv, self.dqk = cfg.n_heads, cfg.dv, cfg.dqk
        self.split = (cfg.dv * cfg.n_heads, cfg.dv * cfg.n_heads,
                      cfg.dqk * cfg.n_heads, cfg.dqk * cfg.n_heads)
        self.uvqk = nn.Linear(cfg.d_model, sum(self.split))
        self.out = nn.Linear(cfg.dv * cfg.n_heads, cfg.d_model)
        self.ln_in = nn.LayerNorm(cfg.d_model)
        self.ln_attn = nn.LayerNorm(cfg.dv * cfg.n_heads)
        self.drop = nn.Dropout(cfg.dropout)
        self.rab = nn.Parameter(torch.zeros(cfg.num_buckets))
        pos = torch.arange(cfg.max_len)
        half = cfg.num_buckets // 2
        rel = (pos[None, :] - pos[:, None]).clamp(-half + 1, half)
        self.register_buffer("bucket", rel + half - 1)

    def forward(self, x: Tensor, mask: Tensor) -> Tensor:
        """mask: [B, L, L], True where attention is not allowed."""
        b, ell, _ = x.shape
        u, v, q, k = F.silu(self.uvqk(self.ln_in(x))).split(self.split, dim=-1)
        heads = lambda t, d: t.view(b, ell, self.nh, d).transpose(1, 2)
        qh, kh, vh = heads(q, self.dqk), heads(k, self.dqk), heads(v, self.dv)
        logits = qh @ kh.transpose(-1, -2) + self.rab[self.bucket[:ell, :ell]]
        attn = (F.silu(logits) / ell).masked_fill(mask[:, None], 0.0)
        av = (attn @ vh).transpose(1, 2).reshape(b, ell, self.dv * self.nh)
        return x + self.drop(self.out(self.ln_attn(av) * u))


class HSTU(nn.Module):
    def __init__(self, cfg: HSTUConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.item = nn.Embedding(cfg.n_items + 1, cfg.d_model, padding_idx=0)
        self.pos = nn.Embedding(cfg.max_len, cfg.d_model)
        self.blocks = nn.ModuleList(HSTUBlock(cfg) for _ in range(cfg.n_blocks))
        self.ln_final = nn.LayerNorm(cfg.d_model)
        self.drop = nn.Dropout(cfg.dropout)
        nn.init.normal_(self.item.weight, std=0.02)
        nn.init.normal_(self.pos.weight, std=0.02)
        with torch.no_grad():
            self.item.weight[0].zero_()

    def encode(self, seq: Tensor) -> Tensor:
        """seq: [B, L] item ids, left-padded with 0. Returns the l2-normalised last position."""
        ell = seq.shape[1]
        pad = seq.eq(0)
        x = self.item(seq) * (self.cfg.d_model ** 0.5) + self.pos.weight[:ell]
        x = self.drop(x.masked_fill(pad[..., None], 0.0))
        causal = torch.triu(torch.ones(ell, ell, dtype=torch.bool, device=seq.device), 1)
        mask = causal[None] | pad[:, None, :]          # padding keys never contribute
        for blk in self.blocks:
            x = blk(x, mask)
        return F.normalize(self.ln_final(x)[:, -1], dim=-1)

    def score(self, seq: Tensor) -> Tensor:
        """Logits over the item vocabulary, [B, n_items + 1]; index 0 is padding."""
        w = F.normalize(self.item.weight, dim=-1)
        return self.encode(seq) @ w.t() / self.cfg.temperature
