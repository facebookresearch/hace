# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Run HACE or a compared method on one task.

    python -m hace.run --task recsys --dataset amz_toys --backbone sasrec --arm hace \
        --agent_model google/gemma-4-E4B-it --rounds 30 --seed 0

Each task module exposes `add_args(parser)`, `build(args) -> Task` and `DEFAULTS`, the
per-task hyperparameters of Appendix C.3 (overridable from the command line).
"""

from __future__ import annotations

import argparse
import importlib
import random

import numpy as np
import torch

from .agent import Agent
from .loop import ARMS, Config, Loop

TASKS = ("recsys", "protein", "materials")


def main(argv=None):
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--task", choices=TASKS, required=True)
    task_name = pre.parse_known_args(argv)[0].task
    mod = importlib.import_module(f"hace.tasks.{task_name}")

    ap = argparse.ArgumentParser(parents=[pre])
    ap.add_argument("--arm", choices=ARMS, default="hace")
    ap.add_argument("--agent_model", default="google/gemma-4-E4B-it")
    ap.add_argument("--lr", type=float, default=1e-5)
    for f, v in vars(Config()).items():
        if f in ("arm",):
            continue
        default = mod.DEFAULTS.get(f, v)
        if isinstance(v, bool):
            ap.add_argument(f"--{f}", type=int, default=None)
        else:
            ap.add_argument(f"--{f}", type=type(v), default=default)
    mod.add_args(ap)
    args = ap.parse_args(argv)

    cfg = Config(**{f: getattr(args, f) for f in vars(Config()) if f != "spec_update"},
                 spec_update=mod.spec_update(args.arm) if args.spec_update is None
                 else bool(args.spec_update))
    random.seed(cfg.seed)
    np.random.seed(cfg.seed)
    torch.manual_seed(cfg.seed)
    task = mod.build(args)
    agent = Agent(args.agent_model, lr=args.lr)
    Loop(task, agent, cfg).run()


if __name__ == "__main__":
    main()
