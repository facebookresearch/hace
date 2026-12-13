# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Build the CAFA-style temporal protein function benchmark from public sources.

    python scripts/prepare_cafa.py --out data/cafa

Sources: the GO ontology (go-basic.obo), the per-species GOA annotation files of the EBI, and
reviewed UniProtKB/Swiss-Prot for sequences, names and organisms. Annotations with the
experimental evidence codes of CAFA are propagated to ancestors over is_a and part_of. An
annotation dated on or before t0 is known; a (protein, aspect) pair enters the benchmark if it
gains new terms after t0 (CAFA no-knowledge, limited-knowledge and partial-knowledge settings).

Outputs in --out:
  terms.json         GO id -> name, definition, aspect, proteins at t0 (the scored vocabulary)
  train_labels.json  accession -> GO terms known at t0
  benchmark.json     [{acc, aspect, setting, targets (new after t0), known}]
  sequences.json     accession -> {seq, name, org, len}
  meta.json          build parameters and counts
  raw/               downloaded files
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import shutil
import urllib.request
from collections import defaultdict
from pathlib import Path

OBO = "https://purl.obolibrary.org/obo/go/go-basic.obo"
GOA = "https://ftp.ebi.ac.uk/pub/databases/GO/goa/{sp}/goa_{low}.gaf.gz"
SWISSPROT = ("https://rest.uniprot.org/uniprotkb/stream?query=reviewed:true&format=tsv"
             "&fields=accession,sequence,protein_name,organism_name,length")
SPECIES = ["HUMAN", "MOUSE", "RAT", "ZEBRAFISH", "FLY", "WORM", "YEAST",
           "ARABIDOPSIS", "DICTY", "CHICKEN", "COW", "PIG", "DOG"]
EXP_CODES = {"EXP", "IDA", "IPI", "IMP", "IGI", "IEP", "TAS", "IC"}
ASPECT = {"F": "MFO", "P": "BPO", "C": "CCO"}
NAMESPACE = {"molecular_function": "MFO", "biological_process": "BPO",
             "cellular_component": "CCO"}


def fetch(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"downloading {url}", flush=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=600) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp.replace(dest)
    return dest


def parse_obo(path: Path):
    """Live terms: name, definition, namespace, and is_a / part_of parents."""
    name, definition, ns, parents, obsolete = {}, {}, {}, defaultdict(set), set()
    cur = None
    for line in open(path, encoding="utf-8", errors="replace"):
        line = line.rstrip("\n")
        if line.startswith("["):
            cur = None
        elif line.startswith("id: GO:"):
            cur = line[4:].strip()
        elif cur is None:
            continue
        elif line.startswith("name: "):
            name[cur] = line[6:].strip()
        elif line.startswith("def: "):
            m = re.match(r'def: "(.*?)"(?: \[|$)', line)
            if m:
                definition[cur] = m.group(1)
        elif line.startswith("namespace: "):
            ns[cur] = NAMESPACE.get(line[11:].strip())
        elif line.startswith("is_a: GO:"):
            parents[cur].add(line[6:].split("!")[0].strip())
        elif line.startswith("relationship: part_of GO:"):
            parents[cur].add(line[24:].split("!")[0].strip())
        elif line.startswith("is_obsolete: true"):
            obsolete.add(cur)
    for o in obsolete:
        for d in (name, definition, ns, parents):
            d.pop(o, None)
    return name, definition, ns, parents


def ancestors(term, parents, memo):
    """Reflexive transitive closure over the parent map."""
    if term not in memo:
        seen, stack = set(), [term]
        while stack:
            t = stack.pop()
            if t in seen:
                continue
            seen.add(t)
            if t in memo:
                seen |= memo[t]
            else:
                stack.extend(parents.get(t, ()))
        memo[term] = seen
    return memo[term]


def read_gaf(path: Path):
    """(accession, term, aspect, date) for experimental, non-negated UniProtKB annotations."""
    out = []
    with gzip.open(path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            c = line.rstrip("\n").split("\t")
            if line.startswith("!") or len(c) < 15 or c[0] != "UniProtKB":
                continue
            if c[6] in EXP_CODES and "NOT" not in c[3].split("|") and c[8] in ASPECT:
                out.append((c[1], c[4], ASPECT[c[8]], c[13][:8]))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/cafa")
    ap.add_argument("--t0", default="20230101", help="annotation cutoff date, YYYYMMDD")
    ap.add_argument("--min_term_freq", type=int, default=50,
                    help="a term is scored if at least this many proteins carry it at t0")
    ap.add_argument("--max_len", type=int, default=1022, help="longest sequence kept")
    ap.add_argument("--goa_url", default=GOA, help="per-species GAF URL template ({sp}, {low})")
    ap.add_argument("--species", default=",".join(SPECIES))
    a = ap.parse_args()
    out = Path(a.out)
    raw = out / "raw"

    name, definition, ns, parents = parse_obo(fetch(OBO, raw / "go-basic.obo"))
    rows = []
    for sp in a.species.split(","):
        rows += read_gaf(fetch(a.goa_url.format(sp=sp, low=sp.lower()), raw / f"goa_{sp.lower()}.gaf.gz"))
    print(f"{len(rows)} experimental annotations", flush=True)

    # propagate within the aspect, keeping the earliest supporting date per (protein, term)
    memo, dated = {}, defaultdict(dict)
    for acc, term, asp, date in rows:
        if term not in name:
            continue
        for t in ancestors(term, parents, memo):
            if ns.get(t) == asp and (t not in dated[acc] or date < dated[acc][t]):
                dated[acc][t] = date

    freq = defaultdict(int)
    for d in dated.values():
        for t, date in d.items():
            freq[t] += date <= a.t0
    vocab = sorted(t for t, c in freq.items() if c >= a.min_term_freq)
    vset = set(vocab)

    before, after = defaultdict(set), defaultdict(set)
    for acc, d in dated.items():
        for t, date in d.items():
            if t in vset:
                (before if date <= a.t0 else after)[(acc, ns[t])].add(t)
    bench = []
    for (acc, asp), gained in after.items():
        new = gained - before.get((acc, asp), set())
        if not new:
            continue
        any_known = any((acc, x) in before for x in ASPECT.values())
        setting = "NK" if not any_known else ("PK" if (acc, asp) in before else "LK")
        bench.append({"acc": acc, "aspect": asp, "setting": setting, "targets": sorted(new),
                      "known": sorted(before.get((acc, asp), set()))})

    # one streamed pass over reviewed Swiss-Prot, filtered locally
    want, seqs = set(dated), {}
    with open(fetch(SWISSPROT, raw / "swissprot.tsv"), encoding="utf-8", errors="replace") as f:
        next(f, None)
        for row in f:
            p = row.rstrip("\n").split("\t")
            if len(p) >= 5 and p[0] in want and p[1] and p[4].isdigit():
                seqs[p[0]] = {"seq": p[1], "name": p[2], "org": p[3], "len": int(p[4])}
    bench = [b for b in bench if b["acc"] in seqs and seqs[b["acc"]]["len"] <= a.max_len]
    counts = defaultdict(int)
    for b in bench:
        counts[b["setting"]] += 1

    (out / "terms.json").write_text(json.dumps(
        {t: {"name": name[t], "def": definition.get(t, ""), "aspect": ns[t], "n_at_t0": freq[t]}
         for t in vocab}))
    (out / "train_labels.json").write_text(json.dumps(
        {acc: sorted(t for t, date in d.items() if t in vset and date <= a.t0)
         for acc, d in dated.items()}))
    (out / "benchmark.json").write_text(json.dumps(bench))
    (out / "sequences.json").write_text(json.dumps(seqs))
    (out / "meta.json").write_text(json.dumps(
        {"t0": a.t0, "species": a.species, "evidence_codes": sorted(EXP_CODES),
         "min_term_freq": a.min_term_freq, "max_len": a.max_len, "n_terms": len(vocab),
         "n_benchmark": len(bench), "settings": dict(counts),
         "propagated_over": ["is_a", "part_of"]}, indent=2))
    print(f"{len(vocab)} terms, {len(bench)} benchmark protein-aspects {dict(counts)}, "
          f"{len(seqs)} sequences -> {out}")


if __name__ == "__main__":
    main()
