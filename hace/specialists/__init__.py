# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""Specialist models. The recommendation backbones share `score(seq) -> [B, n_items + 1]`."""

from __future__ import annotations


def build_backbone(kind: str, cfg: dict):
    """A recommendation backbone ("sasrec", "hstu" or "wukong") from its config dict."""
    if kind == "sasrec":
        from .sasrec import SASRec as M, SASRecConfig as C
    elif kind == "hstu":
        from .hstu import HSTU as M, HSTUConfig as C
    elif kind == "wukong":
        from .wukong import Wukong as M, WukongConfig as C
    else:
        raise ValueError(kind)
    return M(C(**cfg))
