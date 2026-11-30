"""CPU tests for G6 kas_fold_opts (Admin KAS speed path). Related: #1069 / #1070."""
from __future__ import annotations

import torch

from models.kas_fold_opts import fold_once, linear_ce_from_fold, mtp_reuse_losses
from models.kas_v2 import KASCodec, KASHead


def _tiny_head(V=64, d=32):
    rows = torch.zeros(V, 32, dtype=torch.uint8)
    lengths = torch.ones(V, dtype=torch.long)
    for i in range(V):
        L = 1 + (i % 4)
        lengths[i] = L
        rows[i, :L] = (torch.arange(L) % 256).to(torch.uint8)
    return KASHead(rows, lengths, d, KASCodec())


def test_fold_bf16_matches_fp32_ce():
    head = _tiny_head()
    h = torch.randn(16, 32)
    y = torch.randint(0, 64, (16,))
    W32, b = fold_once(head, dtype="fp32")
    W16, b16 = fold_once(head, dtype="bf16")
    assert W16.dtype == torch.bfloat16
    loss32 = linear_ce_from_fold(h, W32, b, y, chunks=2)
    loss16 = linear_ce_from_fold(h, W16, b16, y, chunks=2)
    assert abs(float(loss32 - loss16)) < 5e-2


def test_mtp_reuse_shares_one_fold():
    head = _tiny_head()
    h_ntp = torch.randn(8, 32)
    h_mtp = torch.randn(7, 32)
    y_ntp = torch.randint(0, 64, (8,))
    y_mtp = torch.randint(0, 64, (7,))
    loss, parts = mtp_reuse_losses(
        head, h_ntp, y_ntp, h_mtp, y_mtp, dtype="fp32", chunks=2, mtp_weight=0.3,
    )
    assert parts["mtp_reuse"] == "Y"
    assert "loss_ntp" in parts and "loss_mtp" in parts
    assert loss.ndim == 0
    assert torch.isfinite(loss)


def test_kas_fold_config_allows_fused():
    from models.config import ModelConfig
    cfg = ModelConfig(head_mode="kas_v2", kas_fold=True, ce_impl="fused", embedding="ke2",
                      tie_embeddings=False, reversible=False)
    assert cfg.kas_fold is True
    assert cfg.ce_impl == "fused"
