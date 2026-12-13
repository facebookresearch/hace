# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Mean-pooled protein language model embeddings for every sequence in a prepared CAFA dir.

    python scripts/embed_proteins.py --data_dir data/cafa --backbone esm2_650m
    python scripts/embed_proteins.py --data_dir data/cafa --backbone prott5_xl

Writes <data_dir>/emb_<backbone>.pt = {"acc": [...], "x": float32 (n, d)}. Special tokens are
excluded from the mean: ESM-2 adds <cls> and <eos>, ProtT5 appends </s>. ProtT5 reads
space-separated residues with U, Z, O, B mapped to X, and only its encoder is used.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import torch

MODELS = {"esm2_650m": "facebook/esm2_t33_650M_UR50D",
          "prott5_xl": "Rostlab/prot_t5_xl_half_uniref50-enc"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data_dir", default="data/cafa")
    ap.add_argument("--backbone", choices=sorted(MODELS), default="esm2_650m")
    ap.add_argument("--model", default="", help="HF hub id overriding the backbone default")
    ap.add_argument("--bs", type=int, default=16)
    ap.add_argument("--max_len", type=int, default=1022)
    a = ap.parse_args()
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    name = a.model or MODELS[a.backbone]
    t5 = a.backbone == "prott5_xl"
    if t5:
        from transformers import T5EncoderModel, T5Tokenizer
        tok = T5Tokenizer.from_pretrained(name, do_lower_case=False, legacy=True)
        net = T5EncoderModel.from_pretrained(name, dtype=torch.float16 if dev == "cuda" else torch.float32)
    else:
        from transformers import AutoModel, AutoTokenizer
        tok = AutoTokenizer.from_pretrained(name)
        net = AutoModel.from_pretrained(name, dtype=torch.float16 if dev == "cuda" else torch.float32)
    net = net.to(dev).eval()

    seqs = json.loads((Path(a.data_dir) / "sequences.json").read_text())
    accs = sorted(seqs, key=lambda p: (-min(len(seqs[p]["seq"]), a.max_len), p))
    x = torch.zeros(len(accs), net.config.hidden_size)
    for i in range(0, len(accs), a.bs):
        raw = [seqs[p]["seq"][:a.max_len] for p in accs[i:i + a.bs]]
        if t5:
            raw = [" ".join(re.sub(r"[UZOB]", "X", r)) for r in raw]
        enc = tok(raw, return_tensors="pt", padding=True, truncation=True,
                  max_length=a.max_len + 2).to(dev)
        with torch.no_grad():
            h = net(**enc).last_hidden_state
        m = enc["attention_mask"].unsqueeze(-1).to(h.dtype)
        if not t5:
            m[:, 0] = 0
        m[torch.arange(len(raw)), enc["attention_mask"].sum(1) - 1] = 0
        x[i:i + len(raw)] = ((h * m).sum(1) / m.sum(1).clamp_min(1)).float().cpu()
        if (i // a.bs) % 200 == 0:
            print(f"{i + len(raw)}/{len(accs)}", flush=True)
    assert torch.isfinite(x).all(), "non-finite embeddings"
    out = Path(a.data_dir) / f"emb_{a.backbone}.pt"
    torch.save({"acc": accs, "x": x}, out)
    print(f"wrote {out} {tuple(x.shape)}")


if __name__ == "__main__":
    main()
