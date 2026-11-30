"""Lab 5 design task 1(b): the V4 body with Team 4's KAS v2 head (models/kas_v2.py), unpatched.

V4 is `The-School-of-AI/LLM` at commit V4_COMMIT. Its 2B run (`configs/train_2b.yaml`, no `model.model_name`, so
`scripts/save_init_model.py` picks the "1b" class) builds `lightninglm/models/recurrence_model_1b_non_rev.py:Model1B`:
gated DeltaNet + GSA in a DDDGDDDG pattern, mHC with 4 streams, dense FFN, MTP block, non-reversible.

This module does not copy V4. It imports Model1B from a checkout of that exact commit and refuses any other commit or
a changed model file (V4 stays unpatched, Raj 28 Nov). Fetch it once with `jobs/fetch_v4.sh`; the path comes from
$G6_V4_ROOT (default ~/.cache/era-perf/v4-LLM-2c18402e).

What changes from V4, and only this:
  - the output head: KASHead instead of V4's lm_head (head="kas_v2"); head="dense" keeps V4's lm_head, as the control;
  - the loss is computed here, as V4's train.py does it (`uses_custom_forward` path):
      x = ids[:, :-2], y_ntp = ids[:, 1:-1], y_mtp = ids[:, 2:]
      loss = CE(head(h_ntp), y_ntp) + 0.3 * CE(head(h_mtp), y_mtp) + aux       (EXP_MTP_WEIGHT unset -> 0.3)
    with the same head for NTP and MTP (V4 shares lm_head), in checkpointed position chunks (memory-bounded; V4 uses
    a fused linear CE, which needs a [V, d] weight that the KAS head does not have).
  - embedding: V4's "standard" nn.Embedding. The 2B run uses V4's Kronecker embedding, which needs V4's tokenizer
    files; Team 5's KASInput is held for Raj (#967 open question 2).
Not patched: no document mask, no position ids, no cu_seqlens (finding in teams/06-performance/results/design3_packing.md).

Precision follows V4's DeepSpeed bf16 mode: the body runs with bf16 weights and no autocast (V4's DeltaNet passes q/k
from F.normalize to fla; under autocast they are fp32 while v is bf16, and fla's kernel refuses mixed dtypes).
The trainer keeps fp32 master weights (jobs/run_v4_baseline_1b.py). The KAS head computes in fp32 by design.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F

V4_REPO = "https://github.com/The-School-of-AI/LLM"
V4_COMMIT = "2c18402e6394de37b7d6b1a1655c7ca878ad377f"
V4_MODEL_FILE = "lightninglm/models/recurrence_model_1b_non_rev.py"
FLA_COMMIT = "d792da6dd544d28980205817b20535500c3f243e"   # V4 requirements/stable-cu128.txt
MTP_WEIGHT = 0.3                # V4 train.py: EXP_MTP_WEIGHT unset -> 0.3
IGNORE_INDEX = -100
HEADS = ("kas_v2", "dense")

# V4's 2B shape (Model1B ModelConfig defaults at V4_COMMIT), and how the local bring-up scales it down.
V4_2B_SHAPE = dict(hidden_size=4096, num_layers=8, num_deltanet_layers=6, num_gsa_layers=2, delta_v_heads=32,
                   delta_head_dim=128, delta_gate_dim=384, gsa_num_heads=16, gsa_head_dim=256,
                   shared_expert_intermediate_size=2048, n_streams=4)


# Lab rule 6: trainable V4 parameters that get no gradient in V4's own training call, and why (checked at V4_COMMIT,
# torch 2.14.1, fla d792da6, CUDA). The 1(b) baseline keeps them: V4 stays unpatched. Any other parameter without a
# gradient fails the check in jobs/run_v4_baseline_1b.py.
V4_NO_GRAD = {
    r"^body\.(lambda_r_raw|memory_ln\..*|memory_gate_proj\..*)$":
        "memory injection runs only with prev_memory_stream; V4 train.py passes prev_memory_stream=None",
    r"^body\.layers\.\d+\.attn_block\.sublayer\.(b_proj|gk_proj)\.(weight|bias)$":
        "V4 finding: DeltaNet beta / decay-gate projections. On CUDA V4 computes them with fused_beta_gk_proj_triton "
        "(lightninglm/kernels/triton_fused_proj.py), a forward-only Triton kernel with no autograd backward, so they "
        "never train; with the kernel switched off (torch path) they get gradients",
    r"^body\.(layers\.\d+\.attn_block\.sublayer|mtp_block\.attn)\.(W_Iq|W_Ik|W_Iw)\.weight$":
        "GSA lightning indexer: used only to pick the top-k keys (fused_indexer_topk); the selection is not "
        "differentiable and V4 has no indexer loss",
    r"^body\.(layers\.\d+\.attn_block\.sublayer|mtp_block\.attn)\.gate_bias$":
        "GSA indexer gate bias: read only by fused_indexer_topk (top-k selection), as the indexer weights",
}


def explain_no_grad(names) -> tuple[dict, list]:
    """({name: reason} for names V4_NO_GRAD explains, [names it does not explain])."""
    import re
    explained, unexplained = {}, []
    for n in names:
        reason = next((r for pat, r in V4_NO_GRAD.items() if re.match(pat, n)), None)
        (explained.__setitem__(n, reason) if reason else unexplained.append(n))
    return explained, unexplained


def default_root() -> Path:
    return Path(os.environ.get("G6_V4_ROOT", Path.home() / ".cache" / "era-perf" / f"v4-LLM-{V4_COMMIT[:8]}"))


def _git(root: Path, *args) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def check_v4_checkout(root: Path) -> dict:
    """The checkout is V4_COMMIT and the model file is unchanged. Returns the provenance record."""
    if not (root / V4_MODEL_FILE).is_file():
        raise FileNotFoundError(f"V4 checkout not found at {root}; run jobs/fetch_v4.sh (or set G6_V4_ROOT)")
    head = _git(root, "rev-parse", "HEAD")
    if head != V4_COMMIT:
        raise RuntimeError(f"V4 checkout at {root} is {head}, expected {V4_COMMIT}")
    dirty = _git(root, "status", "--porcelain", "--untracked-files=no", "--", "lightninglm")
    if dirty:
        raise RuntimeError(f"V4 checkout has local changes under lightninglm/ (V4 must stay unpatched):\n{dirty}")
    sha = hashlib.sha256((root / V4_MODEL_FILE).read_bytes()).hexdigest()
    return {"v4_repo": V4_REPO, "v4_commit": head, "v4_model_file": V4_MODEL_FILE, "v4_model_sha256": sha}


def import_model1b(root: Path | None = None):
    """(Model1B, ModelConfig, provenance) from the pinned checkout."""
    root = Path(root) if root is not None else default_root()
    prov = check_v4_checkout(root)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from lightninglm.models import recurrence_model_1b_non_rev as v4    # noqa: E402
    return v4.Model1B, v4.ModelConfig, prov


def v4_config(ModelConfig, vocab_size: int, shape: dict):
    """V4's ModelConfig with the given shape overrides; everything else stays V4's default."""
    c = ModelConfig()
    c.vocab_size = vocab_size
    unknown = [k for k in shape if not hasattr(c, k)]
    if unknown:
        raise KeyError(f"not V4 ModelConfig fields: {unknown}")
    for k, v in shape.items():
        setattr(c, k, v)
    if c.num_deltanet_layers + c.num_gsa_layers != c.num_layers:
        raise ValueError("num_deltanet_layers + num_gsa_layers must equal num_layers")
    # save_init_model.py sets these for every V4 run
    c.moe_backend = "auto"
    c.require_fused_moe_kernel = False
    c.allow_moe_vectorized_fallback = True
    return c


class V4KAS(nn.Module):
    """V4 Model1B body + an output head (kas_v2 or V4's dense lm_head). forward(ids) -> (None, loss, parts)."""

    def __init__(self, *, head: str = "kas_v2", shape: dict | None = None, vocab_size: int = 131072,
                 kas_prior: bool = True, ce_chunks: int = 8, v4_root: Path | None = None, head_bytes=None,
                 kas_fold: bool = False, kas_fold_dtype: str = "fp32"):
        super().__init__()
        if head not in HEADS:
            raise ValueError(f"head={head!r} not in {HEADS}")
        Model1B, ModelConfig, self.provenance = import_model1b(v4_root)
        self.head_mode, self.ce_chunks, self.vocab_size = head, ce_chunks, vocab_size
        self.kas_fold, self.kas_fold_dtype = kas_fold, kas_fold_dtype
        self.v4_cfg = v4_config(ModelConfig, vocab_size, shape or {})
        self.body = Model1B(self.v4_cfg, embedding_type="standard")
        d = self.v4_cfg.hidden_size
        self.prior_identity = None
        if head == "kas_v2":
            from models.kas_v2 import KASCodec, KASHead, initialize_prior, load_kas_table
            rows, lengths = head_bytes if head_bytes is not None else load_kas_table(vocab_size)
            self.kas_codec = KASCodec()
            self.head = KASHead(rows, lengths, d, self.kas_codec)
            if kas_prior:
                self.prior_identity = initialize_prior(self.head, {})
            self.body.lm_head = None        # V4's forward(return_hidden=True) never reads it; no unused [V, d] weight
        else:
            self.head = self.body.lm_head
            self.kas_fold = False

    def body_to(self, dtype):
        """Cast the V4 body to dtype, as DeepSpeed bf16 does (the dense control's lm_head is part of the body).
        The KAS head is not in the body and keeps fp32 parameters."""
        self.body.to(dtype)
        return self

    def _logits(self, h):
        if self.head_mode == "kas_v2":
            return self.head(h.float()).contiguous().float()
        return self.head(h).float()

    def _ce(self, h, y):
        """Mean CE over non-ignored targets, in checkpointed position chunks (bounds the saved [N, V] logits)."""
        h, y = h.reshape(-1, h.shape[-1]), y.reshape(-1)

        def piece(hc, yc):
            return F.cross_entropy(self._logits(hc), yc, reduction="sum", ignore_index=IGNORE_INDEX)

        total = sum(torch.utils.checkpoint.checkpoint(piece, hc, yc, use_reentrant=False)
                    for hc, yc in zip(h.chunk(self.ce_chunks), y.chunk(self.ce_chunks)))
        return total / (y != IGNORE_INDEX).sum().clamp_min(1)

    def forward(self, ids: torch.Tensor):
        """ids: [B, T + 2] token ids. Returns (None, loss, parts) with V4's loss composition."""
        x, y_ntp, y_mtp = ids[:, :-2].contiguous(), ids[:, 1:-1].contiguous(), ids[:, 2:].contiguous()
        h_ntp, h_mtp, aux = self.body(x, next_token_ids=y_ntp, attention_mask=None, return_loss=True,
                                      return_memory=False, prev_memory_stream=None, return_hidden=True)
        if self.kas_fold and self.head_mode == "kas_v2":
            from models.kas_fold_opts import mtp_reuse_losses
            loss, parts = mtp_reuse_losses(
                self.head, h_ntp, y_ntp, h_mtp, y_mtp,
                dtype=self.kas_fold_dtype, chunks=self.ce_chunks, mtp_weight=MTP_WEIGHT,
                ignore_index=IGNORE_INDEX,
            )
        else:
            loss_ntp = self._ce(h_ntp, y_ntp)
            loss = loss_ntp
            parts = {"loss_ntp": loss_ntp.detach(), "mtp_reuse": "N"}
            if h_mtp is not None:
                loss_mtp = self._ce(h_mtp, y_mtp)
                loss = loss + MTP_WEIGHT * loss_mtp
                parts["loss_mtp"] = loss_mtp.detach()
        if aux is not None and aux.numel() > 0:
            aux_term = (aux if aux.numel() == 1 else aux.mean()).squeeze().float()
            loss = loss + aux_term
            parts["aux"] = aux_term.detach()
        return None, loss, parts

    def param_counts(self):
        n = sum(p.numel() for p in self.parameters())
        return n, n        # dense FFN: every parameter is active
