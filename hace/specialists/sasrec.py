# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""SASRec: causal self-attention over item ids.

Kang and McAuley, "Self-Attentive Sequential Recommendation", ICDM 2018 (arXiv:1808.09781).
Pre-layer-norm Transformer blocks with learned positions; the last position is scored by dot
product against the item embedding table.
"""

from __future__ import annotations

from dataclasses import dataclass

import torch
from torch import Tensor, nn


@dataclass
class SASRecConfig:
    n_items: int
    d_model: int = 256
    n_layers: int = 2
    n_heads: int = 2
    max_len: int = 50
    dropout: float = 0.2


def attention_mask(seq: Tensor, n_heads: int) -> Tensor:
    """Causal plus padding keys; the diagonal stays visible so no row is fully masked."""
    b, ell = seq.shape
    causal = torch.triu(torch.ones(ell, ell, dtype=torch.bool, device=seq.device), 1)
    m = causal.unsqueeze(0) | seq.eq(0).unsqueeze(1)
    m = m & ~torch.eye(ell, dtype=torch.bool, device=seq.device)
    return m.unsqueeze(1).expand(b, n_heads, ell, ell).reshape(b * n_heads, ell, ell)


class Block(nn.Module):
    def __init__(self, cfg: SASRecConfig) -> None:
        super().__init__()
        self.ln_attn = nn.LayerNorm(cfg.d_model)
        self.attn = nn.MultiheadAttention(cfg.d_model, cfg.n_heads, dropout=cfg.dropout,
                                          batch_first=True)
        self.ln_ffn = nn.LayerNorm(cfg.d_model)
        self.ffn = nn.Sequential(nn.Linear(cfg.d_model, cfg.d_model), nn.GELU(),
                                 nn.Dropout(cfg.dropout), nn.Linear(cfg.d_model, cfg.d_model))
        self.drop = nn.Dropout(cfg.dropout)

    def forward(self, x: Tensor, mask: Tensor) -> Tensor:
        h = self.ln_attn(x)
        a, _ = self.attn(h, h, h, attn_mask=mask, need_weights=False)
        x = x + self.drop(a)
        return x + self.drop(self.ffn(self.ln_ffn(x)))


class SASRec(nn.Module):
    def __init__(self, cfg: SASRecConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self.item = nn.Embedding(cfg.n_items + 1, cfg.d_model, padding_idx=0)
        self.pos = nn.Embedding(cfg.max_len, cfg.d_model)
        self.drop = nn.Dropout(cfg.dropout)
        self.blocks = nn.ModuleList(Block(cfg) for _ in range(cfg.n_layers))
        self.ln_final = nn.LayerNorm(cfg.d_model)
        nn.init.normal_(self.item.weight, std=0.02)
        nn.init.normal_(self.pos.weight, std=0.02)
        with torch.no_grad():
            self.item.weight[0].zero_()

    def encode(self, seq: Tensor) -> Tensor:
        """seq: [B, L] item ids, left-padded with 0. Returns the last position, [B, D]."""
        ell = seq.shape[1]
        x = self.item(seq) * (self.cfg.d_model ** 0.5) + self.pos.weight[:ell]
        x = self.drop(x)
        mask = attention_mask(seq, self.cfg.n_heads)
        for blk in self.blocks:
            x = blk(x, mask)
        return self.ln_final(x)[:, -1]

    def score(self, seq: Tensor) -> Tensor:
        """Logits over the item vocabulary, [B, n_items + 1]; index 0 is padding."""
        return self.encode(seq) @ self.item.weight.t()
