# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""The LLM agent: LoRA adapter, sampling, and response-masked fine-tuning (Eq. 5)."""

from __future__ import annotations

import random

import torch
from torch import nn

DEV = "cuda" if torch.cuda.is_available() else "cpu"
ADAPTABLE = {"q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"}


class Agent:
    def __init__(self, path: str, lora_r: int = 16, lora_alpha: int = 32, lr: float = 1e-5,
                 max_len: int = 2560, micro: int = 2):
        from peft import LoraConfig, get_peft_model
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.tok = AutoTokenizer.from_pretrained(path)
        if self.tok.pad_token is None:
            self.tok.pad_token = self.tok.eos_token
        self.tok.padding_side = "left"
        base = AutoModelForCausalLM.from_pretrained(path, dtype=torch.bfloat16, device_map=DEV)
        lin = [n for n, m in base.named_modules()
               if isinstance(m, nn.Linear) and n.split(".")[-1] in ADAPTABLE]
        # text tower only; multimodal checkpoints also carry vision and audio projections
        tgt = [n for n in lin if "language_model" in n] or \
              [n for n in lin if not any(v in n for v in ("vision", "visual", "audio"))]
        if not tgt:
            raise RuntimeError(f"no adaptable linear layers in {path}")
        self.model = get_peft_model(base, LoraConfig(
            r=lora_r, lora_alpha=lora_alpha, lora_dropout=0.0, bias="none",
            task_type="CAUSAL_LM", target_modules=tgt))
        self.opt = torch.optim.AdamW([p for p in self.model.parameters() if p.requires_grad], lr=lr)
        self.max_len, self.micro = max_len, micro
        self._mm = False

    def _chat(self, prompts):
        return self.tok.apply_chat_template(
            [[{"role": "user", "content": p}] for p in prompts], add_generation_prompt=True,
            return_tensors="pt", return_dict=True, padding=True, tokenize=True,
            enable_thinking=False)

    @torch.no_grad()
    def generate(self, prompts: list[str], m: int, max_new: int = 48, temperature: float = 1.0,
                 top_p: float = 0.95, batch: int = 96) -> list[list[str]]:
        """m responses per prompt. Prompts are batched by length; output keeps input order."""
        self.model.eval()
        flat = [(i, p) for i, p in enumerate(prompts) for _ in range(m)]
        order = sorted(range(len(flat)), key=lambda j: len(flat[j][1]))
        texts = [None] * len(flat)
        for b in range(0, len(order), batch):
            idx = order[b:b + batch]
            enc = self._chat([flat[j][1] for j in idx]).to(self.model.device)
            n_in = enc["input_ids"].shape[1]
            seq = self.model.generate(**enc, max_new_tokens=max_new, do_sample=temperature > 0,
                                      temperature=max(temperature, 1e-5), top_p=top_p,
                                      pad_token_id=self.tok.pad_token_id)
            for j, t in zip(idx, self.tok.batch_decode(seq[:, n_in:], skip_special_tokens=True)):
                texts[j] = t
        return [texts[i * m:(i + 1) * m] for i in range(len(prompts))]

    def _forward(self, ids, att):
        kw = {"mm_token_type_ids": torch.zeros_like(ids)} if self._mm else {}
        try:
            return self.model(input_ids=ids, attention_mask=att, **kw).logits
        except ValueError as e:      # multimodal Gemma classes require token types in training
            if "mm_token_type_ids" not in str(e) or self._mm:
                raise
            self._mm = True
            return self._forward(ids, att)

    def sft(self, prompts: list[str], responses: list[str], seed: int = 0) -> float:
        """One pass of Eq. 5: prompt positions masked, per-record mean over response tokens,
        then mean over records. Records longer than max_len keep the first max_len//3 and the
        last tokens, so the response stays intact."""
        if not prompts:
            return 0.0
        self.model.train()
        order = list(range(len(prompts)))
        random.Random(seed).shuffle(order)
        params = [q for q in self.model.parameters() if q.requires_grad]
        tot = nb = 0.0
        for b in range(0, len(order), self.micro):
            idx = order[b:b + self.micro]
            enc = self._chat([prompts[j] for j in idx])
            n_in = enc["input_ids"].shape[1]
            tgt = [self.tok(" " + responses[j].strip(), add_special_tokens=False).input_ids
                   for j in idx]
            w = max(len(t) for t in tgt)
            ids = torch.cat([enc["input_ids"], torch.full((len(idx), w), self.tok.pad_token_id)], 1)
            att = torch.cat([enc["attention_mask"], torch.zeros((len(idx), w), dtype=torch.long)], 1)
            resp = torch.zeros_like(ids, dtype=torch.bool)
            for r, t in enumerate(tgt):
                ids[r, n_in:n_in + len(t)] = torch.tensor(t)
                att[r, n_in:n_in + len(t)] = 1
                resp[r, n_in:n_in + len(t)] = True
            if ids.shape[1] > self.max_len:
                h = self.max_len // 3
                cut = lambda x: torch.cat([x[:, :h], x[:, -(self.max_len - h):]], 1)
                ids, att, resp = cut(ids), cut(att), cut(resp)
            ids, att, resp = ids.to(DEV), att.to(DEV), resp.to(DEV)
            logits = self._forward(ids, att)[:, :-1].float()
            nll = nn.functional.cross_entropy(logits.transpose(1, 2), ids[:, 1:], reduction="none")
            mask = resp[:, 1:].float()
            loss = ((nll * mask).sum(1) / mask.sum(1).clamp_min(1)).mean()
            self.opt.zero_grad(set_to_none=True)
            loss.backward()
            nn.utils.clip_grad_norm_(params, 1.0)
            self.opt.step()
            tot += loss.item()
            nb += 1
        self.model.eval()
        return tot / max(1, nb)
