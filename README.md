<p align="center">
  <img src="assets/logo.png" alt="HACE logo" width="110">
</p>

<h1 align="center">Heterogeneous Agentic Coevolution</h1>

<p align="center">
  <a href="https://arxiv.org/abs/2610.16078"><img src="https://img.shields.io/badge/arXiv-2610.16078-b31b1b.svg" alt="arXiv"></a>
  <a href="https://facebookresearch.github.io/hace/"><img src="https://img.shields.io/badge/Project-Page-1f6feb.svg" alt="Project Page"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-CC%20BY--NC%204.0-lightgrey.svg" alt="License: CC BY-NC 4.0"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.10%2B-3776ab.svg" alt="Python 3.10+"></a>
</p>

Source code for our paper ([arXiv:2610.16078](https://arxiv.org/abs/2610.16078)).

**HACE** jointly evolves a *specialized foundation model* and an *LLM agent* through reciprocal
learning. The specialist improves through supervised learning, while the agent trains with
on-policy reinforced self-training, guided by verified performance gains on the current
specialist. The agent's exploration, in turn, selects the experience for the next specialist
update. Evolutionary search over an interaction harness adapts how the two models exchange
information and select training experience as their capabilities evolve.

## Overview

Each round starts from the specialist, harness and agent `(S_t, H_t, A_t)`:

1. **Harness proposal.** Two archived harnesses compete. The one with the higher recorded
   score is mutated in one or two categorical fields, giving `H'`.
2. **Exploration and specialist training.** Under `(S_t, H', A_t)`, the agent ranks the
   specialist's candidates for training instances. A response is verified when it improves
   on the specialist's NDCG in the same view (Eq. 1). The harness curriculum turns these
   outcomes into the training set `I_t^S`. The specialist then trains on the original task
   labels of `I_t^S` (Eq. 2), giving `S'`.
3. **Joint selection.** `(S', H')` and `(S_t, H_t)` are scored on the same validation batch
   and the same two folds. Each state fits its own fusion weight λ on one fold and is
   evaluated on the other (Eq. 3, 4). The proposal is kept only if it scores higher.
   Otherwise the specialist and harness are restored.
4. **Agent learning.** Under the retained pair, the agent produces fresh responses. Each
   instance's response with the largest positive contribution trains the agent with a
   response-masked loss (Eq. 5) through a LoRA adapter.

The compared self-improving methods run in the same loop:

| `--arm` | Harness parent | Agent update |
|---|---|---|
| `hace` | tournament of two archive entries | best verified response |
| `rest_em` | fixed | best verified response |
| `ttt_discover` | fixed | self-consistent response |
| `meta_harness` | current harness | none |
| `openevolve` | uniform over the archive's top four | none |
| `dgm` | whole archive, score / (1 + children) | none |

Specialist refits differ by domain:
- In recommendation and crystal stability, every method refits the specialist.
- In protein function prediction, only HACE refits it.

## Project Structure

```
hace/
├── hace/
│   ├── loop.py              # The round: harness search, curricula, joint selection, compared methods
│   ├── ranking.py           # Response parsing, NDCG, fusion, cross-fitted validation score
│   ├── agent.py             # LoRA agent, sampling, response-masked fine-tuning (Eq. 5)
│   ├── run.py               # Command-line entry point
│   ├── tasks/               # recsys.py, protein.py, materials.py; base.py is the task interface
│   ├── specialists/         # SASRec, HSTU, Wukong, GO prediction head, CHGNet residual energy head
│   ├── data_recsys.py       # User sequences and item metadata
│   └── metrics_protein.py   # Fmax, AUPR, Smin
├── scripts/
│   ├── prepare_recsys.py            # Download and preprocess MovieLens-1M and Amazon
│   ├── train_recsys_specialist.py   # Train the initial SASRec, HSTU or Wukong
│   ├── prepare_cafa.py              # Build the CAFA temporal benchmark from GO, GOA and UniProt
│   ├── embed_proteins.py            # ESM-2 or ProtT5 protein embeddings
│   └── prepare_wbm.py               # WBM instances with CHGNet predictions and descriptors
├── tests/                   # Unit tests with a toy task, no downloads
└── assets/                  # Logo
```

## Installation

```bash
pip install -e .                 # core and recommendation
pip install -e ".[protein]"      # + protein function prediction
pip install -e ".[materials]"    # + crystal stability prediction
```

Each run uses one GPU.

## Models

| Role | Model | Source |
|---|---|---|
| Agent | Gemma 4 E4B (instruction tuned) | [`google/gemma-4-E4B-it`](https://huggingface.co/google/gemma-4-E4B-it) |
| Specialist, recommendation | SASRec | [Kang and McAuley, 2018](https://arxiv.org/abs/1808.09781) |
| Specialist, recommendation | HSTU | [Zhai et al., 2024](https://arxiv.org/abs/2402.17152) |
| Specialist, recommendation | Wukong | [Zhang et al., 2024](https://arxiv.org/abs/2403.02545) |
| Specialist, protein function | ESM-2 650M | [`facebook/esm2_t33_650M_UR50D`](https://huggingface.co/facebook/esm2_t33_650M_UR50D) |
| Specialist, protein function | ProtT5-XL | [`Rostlab/prot_t5_xl_half_uniref50-enc`](https://huggingface.co/Rostlab/prot_t5_xl_half_uniref50-enc) |
| Specialist, crystal stability | CHGNet 0.3.0 | [`chgnet`](https://github.com/CederGroupHub/chgnet) |

The recommendation specialists are trained from scratch with
`scripts/train_recsys_specialist.py`. The protein-language and CHGNet backbones stay frozen,
and only their prediction heads train. `--agent_model` accepts any chat model on the Hugging
Face Hub or a local path.

## Data

| Domain | Dataset | Instance | Source |
|---|---|---|---|
| Recommendation | MovieLens-1M | user | [GroupLens](https://grouplens.org/datasets/movielens/1m/) |
| Recommendation | Amazon Beauty, CDs, Sports, Toys | user | [Amazon reviews 2014](https://cseweb.ucsd.edu/~jmcauley/datasets/amazon/links.html) |
| Protein function | CAFA temporal benchmark | protein and ontology aspect | [Gene Ontology](https://geneontology.org/docs/download-ontology/), [GOA](https://www.ebi.ac.uk/GOA/), [UniProtKB/Swiss-Prot](https://www.uniprot.org/) |
| Crystal stability | WBM | chemical system | [Matbench Discovery](https://matbench-discovery.materialsproject.org/) |

```bash
# Recommendation: data, then the initial specialist
python scripts/prepare_recsys.py --dataset all
python scripts/train_recsys_specialist.py --dataset amz_toys --backbone sasrec --seed 0

# Protein function: benchmark, then embeddings (the head trains on first use)
python scripts/prepare_cafa.py --out data/cafa
python scripts/embed_proteins.py --data_dir data/cafa --backbone esm2_650m   # or prott5_xl

# Crystal stability
python scripts/prepare_wbm.py --out data/wbm
```

The protein benchmark keeps annotations dated up to t0 as known inputs and uses later
experimental annotations as labels. Pools are split by protein name. WBM pools are split by
chemical system.

The two Matbench Discovery files come from figshare. If the scripted download is refused, save
them from a browser and pass the paths with `--summary_url` and `--atoms_url`.

## Usage

```bash
python -m hace.run --task recsys --dataset amz_toys --backbone sasrec --arm hace --seed 0
python -m hace.run --task protein --backbone esm2_650m --arm hace --seed 0
python -m hace.run --task materials --arm hace --seed 0
```

Replace `--arm hace` with another method from the table above. Defaults follow the paper:

| Setting | Value |
|---|---|
| Training instances per round | 192 |
| Responses per instance `m` | 8 (recommendation, crystal stability), 4 (protein function) |
| Sampling | temperature 1.0, top-p 0.95 |
| Validation batch | min(256, \|D_val\|) |
| Fusion weight grid λ | {0, 0.25, 0.5, 1, 2, 4, 8} |
| Agent | LoRA r = 16, α = 32, AdamW 1e-5, gradient clipping 1.0, micro-batch 2 |
| Specialist steps | 200 (recommendation, crystal stability), 750 (protein function), lr 1e-4 |

`python -m hace.run --task <task> --help` lists every option.

Each run writes one JSON file (`--out`, default `runs/run.json`). It holds the configuration,
the per-round records and the final harness and archive. Each record includes the proposal
and current scores, the acceptance decision, the specialist and agent losses, and test
metrics every `--test_every` rounds.

To add a domain, subclass `Task` in [`hace/tasks/base.py`](hace/tasks/base.py). The subclass
provides views over the specialist's candidates, a specialist training step on task labels,
and snapshot and restore.

```bash
pytest tests     # unit tests, CPU only
```

## Citation

```bibtex
@article{ye2026heterogeneous,
  title={Heterogeneous Agentic Coevolution},
  author={Wenqian Ye and Ziwei Guan and Zi Yang and Shivani Modi and Cici Cong Wu and Yunlong He and Yuxin Chen and Zhengyu Zhang and Liang Luo and Venkatesh Ranganathan and Jianhui Sun and Yantao Yao and Wenlin Chen and Buyun Zhang and Ellie Dingqiao Wen and Henry Kautz and Aidong Zhang},
  journal={arXiv preprint arXiv:2610.16078},
  year={2026}
}
```

## License

HACE is CC BY-NC 4.0 licensed, as found in the [LICENSE](LICENSE) file. Datasets, pretrained
models and libraries remain subject to their own terms; see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
