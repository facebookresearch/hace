# Third-party notices

This repository contains no third-party data or model weights. The scripts download them from
their original sources, and each source keeps its own license and terms of use.

## Models (downloaded at run time)

| Model | Source | License |
|---|---|---|
| Gemma 4 E4B (agent) | `google/gemma-4-E4B-it` | see the model card |
| ESM-2 650M | `facebook/esm2_t33_650M_UR50D` | MIT |
| ProtT5-XL | `Rostlab/prot_t5_xl_half_uniref50-enc` | see the model card (ProtTrans, AFL-3.0) |
| CHGNet 0.3.0 | `chgnet` Python package | BSD-3-Clause-LBNL |

## Datasets (downloaded by `scripts/`)

| Dataset | Source | Terms |
|---|---|---|
| MovieLens-1M | GroupLens | research use; no redistribution |
| Amazon reviews (Beauty, CDs, Sports, Toys) | McAuley lab, UCSD | research use |
| Gene Ontology | geneontology.org | CC BY 4.0 |
| GOA annotations | EBI | CC BY 4.0 |
| UniProtKB/Swiss-Prot | uniprot.org | CC BY 4.0 |
| WBM (Matbench Discovery files) | figshare | CC BY 4.0 (WBM), MIT (Matbench Discovery) |

## Reimplemented methods

The specialist architectures are written from their papers:
- SASRec: Kang and McAuley, ICDM 2018.
- HSTU: Zhai et al., ICML 2024. The reference implementation is
  facebookresearch/generative-recommenders, Apache-2.0.
- Wukong: Zhang et al., ICML 2024.

The CAFA metrics follow Jiang et al., Genome Biology 2016.

The compared methods are run in this repository's shared loop, following their published
formulations:
- ReST-EM: Singh et al., 2024.
- TTT-Discover: Yuksekgonul et al., 2026.
- Meta-Harness: Lee et al., 2026.
- OpenEvolve: Sharma, 2025.
- DGM: Zhang et al., 2026.
