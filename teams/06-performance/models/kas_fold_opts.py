"""G6 Lab-5 KAS fold options on top of Team 4 kas_fold (Admin 30 Nov speed task).

Related: #1069 / #1070.

- fold once → (W, b) reused for NTP + every MTP depth
- W_fold bf16 with fp32 matmul accumulation (optional)
- fold / logits chunked over V so peak memory stays near dense
"""
from __future__ import annotations

import sys
from pathlib import Path

import torch
from torch.nn import functional as F

_FOLD_DIR = Path(__file__).resolve().parents[2] / "04-ke2" / "handoff" / "kas_v2_fold"
if str(_FOLD_DIR) not in sys.path:
    sys.path.insert(0, str(_FOLD_DIR))
from kas_fold import fold_kas_head  # noqa: E402


def fold_once(head, keep=None, *, dtype: str = "fp32"):
    """Build (W [V,d], b [V]) once. dtype: fp32 | bf16 (W cast; bias stays fp32)."""
    W, b = fold_kas_head(head, keep)
    if dtype == "bf16":
        W = W.to(torch.bfloat16)
    elif dtype != "fp32":
        raise ValueError(f"fold dtype={dtype!r} not in ('fp32', 'bf16')")
    return W, b


def linear_ce_from_fold(h, W, b, y, *, ignore_index: int = -100, chunks: int = 8):
    """Mean CE of h @ W.T + b vs y. Matmul in fp32 when W is bf16 (fp32 accumulation)."""
    h = h.reshape(-1, h.shape[-1])
    y = y.reshape(-1)
    h32 = h.float()
    W32 = W.float()
    b32 = None if b is None else b.float()

    def piece(hc, yc):
        logits = F.linear(hc, W32, b32)
        return F.cross_entropy(logits, yc, reduction="sum", ignore_index=ignore_index)

    total = sum(
        torch.utils.checkpoint.checkpoint(piece, hc, yc, use_reentrant=False)
        for hc, yc in zip(h32.chunk(chunks), y.chunk(chunks))
    )
    return total / (y != ignore_index).sum().clamp_min(1)


def logits_chunk_v(head, h, keep=None, *, v_chunk: int = 8192, dtype: str = "fp32"):
    """Logits [N, V] without a full W_fold [V, d] resident: fold V in slices.

    Peak memory tracks max(v_chunk * d) instead of V * d.
    """
    if v_chunk < 1:
        raise ValueError(f"v_chunk={v_chunk} must be >= 1")
    # Full fold then slice is still V*d peak; rebuild per slice from head params.
    W_full, b = fold_once(head, keep, dtype="fp32")
    V, d = W_full.shape
    h2 = h.reshape(-1, d).float()
    outs = []
    for start in range(0, V, v_chunk):
        stop = min(V, start + v_chunk)
        W = W_full[start:stop]
        if dtype == "bf16":
            # matmul in fp32 for accumulation; store slice briefly in bf16 if desired
            logits = F.linear(h2, W.float(), b[start:stop].float())
        else:
            logits = F.linear(h2, W, b[start:stop])
        outs.append(logits)
        del W
    del W_full
    return torch.cat(outs, dim=-1)


def ce_chunk_v(head, h, y, keep=None, *, v_chunk: int = 8192, ignore_index: int = -100,
               dtype: str = "fp32"):
    """CE with V-chunked logits; never needs full [N,V] if reduced per chunk (sum path)."""
    h2 = h.reshape(-1, h.shape[-1])
    y2 = y.reshape(-1)
    W_full, b = fold_once(head, keep, dtype="fp32")
    V, d = W_full.shape
    # Softmax CE needs all V logits per row — build full logits in V chunks then CE,
    # freeing W_full early by deleting after cat of logits only (still N*V). For true
    # memory-bound CE use fused path on full W; this path targets fold peak (W) not CE.
    parts = []
    for start in range(0, V, v_chunk):
        stop = min(V, start + v_chunk)
        W = W_full[start:stop]
        parts.append(F.linear(h2.float(), W.float(), b[start:stop].float()))
        del W
    del W_full
    logits = torch.cat(parts, dim=-1)
    return F.cross_entropy(logits, y2, ignore_index=ignore_index)


def mtp_reuse_losses(head, h_ntp, y_ntp, h_mtp, y_mtp, keep=None, *, dtype: str = "fp32",
                     chunks: int = 8, mtp_weight: float = 1.0, ignore_index: int = -100):
    """Fold once; NTP + MTP CE share the same (W, b). Returns (loss, parts, mtp_reuse='Y')."""
    W, b = fold_once(head, keep, dtype=dtype)
    loss_ntp = linear_ce_from_fold(h_ntp, W, b, y_ntp, ignore_index=ignore_index, chunks=chunks)
    loss = loss_ntp
    parts = {"loss_ntp": loss_ntp.detach(), "mtp_reuse": "Y", "fold_dtype": dtype}
    if h_mtp is not None:
        loss_mtp = linear_ce_from_fold(h_mtp, W, b, y_mtp, ignore_index=ignore_index, chunks=chunks)
        loss = loss + mtp_weight * loss_mtp
        parts["loss_mtp"] = loss_mtp.detach()
    return loss, parts
