"""Shared Q table for the KAS fused head path (Admin KAS v2 head-speed, CODE-2).

Design (public CAP notes; reimplement — do not paste proprietary kernels):
  Every KAS term is linear in h. Build Q [n_cells, d] once from W_out / G, then one
  GEMM gives cell scores [N, n_cells]. A Triton vocab tile gathers bytes, adds the
  low-rank term, softcaps, and keeps online (max, sumexp). No [N, V] logits tensor.

This module is the G6 skeleton for peak ≤1.43 GiB @ d4096 and the shared-Q / scatter
work (K2). Full fused CE + deterministic backward land under CODE-3 with Vaibhav.

Related: #1069 / #1070.
"""
from __future__ import annotations

from dataclasses import dataclass

import torch

# TSAI head-alone shapes use an 8192-wide cell table in the fused design notes.
DEFAULT_N_CELLS = 8192


@dataclass
class SharedQConfig:
    n_cells: int = DEFAULT_N_CELLS
    dtype: torch.dtype = torch.bfloat16


def empty_Q(d: int, cfg: SharedQConfig | None = None, *, device=None) -> torch.Tensor:
    """Allocate Q [n_cells, d] (storage only). Fill via build_Q once a cell map exists."""
    cfg = cfg or SharedQConfig()
    return torch.empty(cfg.n_cells, d, device=device, dtype=cfg.dtype)


def build_Q_from_cells(cell_rows: torch.Tensor, cfg: SharedQConfig | None = None) -> torch.Tensor:
    """cell_rows: [n_cells, d] already assembled (fp32/bf16). Returns Q for one GEMM.

    Tomorrow / CODE-2: replace assembly with the real W_out/G linear combination.
    """
    cfg = cfg or SharedQConfig()
    if cell_rows.ndim != 2 or cell_rows.shape[0] != cfg.n_cells:
        raise ValueError(f"cell_rows must be [{cfg.n_cells}, d], got {tuple(cell_rows.shape)}")
    return cell_rows.to(dtype=cfg.dtype)


def cell_scores(h: torch.Tensor, Q: torch.Tensor) -> torch.Tensor:
    """One GEMM: h [N, d] @ Q.T -> [N, n_cells]. Prefer bf16 inputs with fp32 accum when on CUDA."""
    if h.ndim != 2 or Q.ndim != 2 or h.shape[-1] != Q.shape[-1]:
        raise ValueError(f"h [N,d] and Q [n_cells,d] required; got {tuple(h.shape)} vs {tuple(Q.shape)}")
    return torch.nn.functional.linear(h.float(), Q.float())


def fused_kas_ce_not_implemented(*_a, **_k):
    """Placeholder for CODE-3 Triton fused softcapped CE (beat 79/100)."""
    raise NotImplementedError(
        "CODE-3: fused KAS CE + softcap + online softmax not landed yet; "
        "coordinate Triton path with Vaibhav on tip g6/w5-kas-head-speed"
    )
