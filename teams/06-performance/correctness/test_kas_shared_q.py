"""CPU shape/API tests for kernels/kas_shared_q (CODE-2 skeleton). Related: #1069 / #1070."""
from __future__ import annotations

import pytest
import torch

from kernels.kas_shared_q import (
    DEFAULT_N_CELLS,
    SharedQConfig,
    build_Q_from_cells,
    cell_scores,
    empty_Q,
    fused_kas_ce_not_implemented,
)


def test_empty_Q_shape():
    Q = empty_Q(64, SharedQConfig(n_cells=128, dtype=torch.float32))
    assert Q.shape == (128, 64)
    assert Q.dtype == torch.float32


def test_build_and_gemm():
    cfg = SharedQConfig(n_cells=32, dtype=torch.float32)
    cells = torch.randn(32, 16)
    Q = build_Q_from_cells(cells, cfg)
    h = torch.randn(8, 16)
    scores = cell_scores(h, Q)
    assert scores.shape == (8, 32)
    expected = h @ cells.T
    torch.testing.assert_close(scores, expected, rtol=1e-5, atol=1e-5)


def test_default_n_cells():
    assert DEFAULT_N_CELLS == 8192
    Q = empty_Q(4)
    assert Q.shape == (8192, 4)


def test_fused_placeholder():
    with pytest.raises(NotImplementedError, match="CODE-3"):
        fused_kas_ce_not_implemented()
