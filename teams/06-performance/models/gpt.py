"""The lab model: NanoGPT built only from ModelConfig; the choices for each part are below.

  * GQAttention: c_attn = Linear(d, (n_head + 2 * n_kv_head) * hd) gives q, k, v; c_proj = Linear(d, d); both with
    bias. attn_impl "sdpa" uses F.scaled_dot_product_attention(is_causal=True, enable_gqa=True); "eager" repeats
    k, v to n_head heads and computes softmax(q k^T / sqrt(hd) + causal mask) v explicitly; "triton"
    (kernels/attention.py) is the same causal GQA softmax as a flash kernel with a deterministic backward and no
    k, v copies, eager where it is not supported. The attention test reads n_head and n_kv_head.
  * position "rope": q and k rotated over the full head dim, half-split layout (GPT-NeoX / LLaMA), pair
    i = (x[i], x[i + hd/2]), angle t * rope_theta^(-2i / hd); fp32 non-persistent cos / sin buffers.
    "learned": a position table. rope_impl "triton" (kernels/rope.py) rotates in one kernel each way.
  * MLP, h = mlp_ratio * d. "gelu": c_proj(GELU(c_fc(x))), with biases. "swiglu": c_proj(SiLU(c_gate(x)) * c_fc(x)),
    no biases. models.moe experts use the same two forms. swiglu_impl "triton" (kernels/swiglu.py): SiLU(g) * u
    in one kernel each way.
  * Block (pre-LN): f(p) = a + FFN(LN2(p + a)), a = Attn(LN1(p)); FFN = MLP or models.moe.SparseMoE.
    norm "layernorm" (nn.LayerNorm, bias) | "rmsnorm" (models/norm.py, G5 form, weight only), eps norm_eps;
    ln_impl "triton_ln" picks kernels/layer_norm.py or kernels/rms_norm.py (that one also does the p + a of LN2).
    Plain stack: x + f(x). Reversible (models/reversible.py): update(prev, curr) = prev + 2h * f(curr),
    invert(prev_out, curr_out) = curr_out - 2h * f(prev_out). Post-LN would not be invertible.
  * GPT: embedding (table tied with the head, or KE1 / KE2 with an untied head), blocks, ln_f, head, fp32 CE.
    Init (NanoGPT): normal(0, 0.02), biases zero, residual projections normal(0, 0.02 / sqrt(2 * n_layer)).
  * mtp: a second untied head on the same ln_f output predicts token t+2; loss = ntp + mtp, model.loss_parts
    holds both, detached.
  * ce_impl: "torch" materialises the logits; "chunked" and "fused" bound memory, "triton_liger" /
    "triton_cce" use the vendored official Triton kernels (docs/LINEAR_CE.md), and "fused_triton" is ce_impl "fused"
    with one Triton softmax-gradient pass per row (kernels/linear_ce_cublas.py). Memory-bounded modes return
    logits=None when targets are given. Every path averages over non-ignored targets.

Timing markers (roofline and report read these names; keep them):
  region("embed", 2), region("stack", 1), region(f"block{i}", 2), region(f"block{i}.ln1" / ".ln2", 3),
  region(f"block{i}.attn.qkv" / ".attn.sdpa" / ".attn.proj", 3), region(f"block{i}.mlp", 3),
  region("head+loss", 2), region("head+loss.ln_f", 3), region("head+loss.mtp", 3)
  mark(x, "stack", 1) on the embedding output, mark(x, f"block{i}", 2) on each plain block input,
  mark(x, "head+loss", 1) on the stack output
"""
from __future__ import annotations

import contextlib
import math

import torch
import torch.utils.checkpoint
import torch.nn as nn
import torch.nn.functional as F

from models.config import ModelConfig
from kernels.attention import attention as triton_attention, supported as triton_attention_supported
from kernels.layer_norm import TritonLayerNorm
from kernels.rms_norm import TritonRMSNorm
from kernels.rope import rope as triton_rope
from kernels.swiglu import swiglu as triton_swiglu
from models.norm import RMSNorm
from models.linear_ce import (linear_cross_entropy_fused, linear_cross_entropy_cce,
                              linear_cross_entropy_liger)
from kernels.linear_ce_cublas import linear_cross_entropy_cublas
from perfkit.regions import mark, region


# torch >= 2.5: SDPA shares each k / v head with its query heads itself (enable_gqa); older torch needs copies
_SDPA_GQA = tuple(int(v) for v in torch.__version__.split(".")[:2]) >= (2, 5)

IGNORE_INDEX = -100              # a target with this value is left out of the loss and of its divisor (loss masks)
# Packed rows (Lab 5 design 3): [B, T] document id per position, set only inside document_mask(); None = plain causal.
_DOC_IDS: torch.Tensor | None = None
_DOC_POS: torch.Tensor | None = None             # [B, T] position inside the document, or None: document_positions()
_DOC_ALLOW: torch.Tensor | None = None           # cached [B, 1, T, T] bool, True = may attend (causal, same document)


@contextlib.contextmanager
def document_mask(doc_ids: torch.Tensor, pos_ids: torch.Tensor | None = None):
    """Inside this block a position attends only to earlier positions of its own document (eager or sdpa attention),
    and the learned position table restarts at each document. doc_ids: [B, T] integer, one value per document, each
    document contiguous in its row; the #890 packed-row format (1, 2, ... per window, 0 on padding) works as is:
    padding attends only to padding, so no softmax row is empty. pos_ids: [B, T] position inside the document (#890's
    pos_ids); None derives it from doc_ids. RoPE keeps absolute positions: with the mask only offsets inside a document
    meet, so the scores equal those of restarted positions. Wrap forward AND backward: the reversible stack
    recomputes attention in backward."""
    global _DOC_IDS, _DOC_POS, _DOC_ALLOW
    prev = (_DOC_IDS, _DOC_POS, _DOC_ALLOW)
    _DOC_IDS, _DOC_POS, _DOC_ALLOW = doc_ids, pos_ids, None
    try:
        yield
    finally:
        _DOC_IDS, _DOC_POS, _DOC_ALLOW = prev


def _document_allow(T: int, device) -> torch.Tensor:
    """[B, 1, T, T] True where a query may attend a key: causal and same document. Built once per document_mask
    block (every layer, forward and the reversible backward share it)."""
    global _DOC_ALLOW
    if _DOC_ALLOW is None or _DOC_ALLOW.device != torch.device(device) or _DOC_ALLOW.shape[-1] != T:
        d = _DOC_IDS.to(device)
        causal = torch.ones(T, T, dtype=torch.bool, device=device).tril()
        _DOC_ALLOW = causal & (d[:, None, :, None] == d[:, None, None, :])
    return _DOC_ALLOW


def document_positions(doc_ids: torch.Tensor) -> torch.Tensor:
    """[B, T] position of each token inside its document: 0 at every document start."""
    idx = torch.arange(doc_ids.shape[1], device=doc_ids.device).expand_as(doc_ids)
    start = torch.ones_like(doc_ids, dtype=torch.bool)
    start[:, 1:] = doc_ids[:, 1:] != doc_ids[:, :-1]
    return idx - torch.where(start, idx, torch.zeros_like(idx)).cummax(dim=1).values


# never build the full [B*T, V] logits, so forward returns logits=None with targets
MEMORY_BOUNDED_CE_IMPLS = ("chunked", "fused", "triton_liger", "triton_cce", "fused_triton")


def _init_linear(lin: nn.Linear, std: float = 0.02):
    nn.init.normal_(lin.weight, mean=0.0, std=std)
    if lin.bias is not None:
        nn.init.zeros_(lin.bias)


def _residual_std(cfg: ModelConfig) -> float:
    return 0.02 / math.sqrt(2 * cfg.n_layer)


def _layer_norm(cfg: ModelConfig) -> nn.Module:
    triton = cfg.ln_impl == "triton_ln"
    if cfg.norm == "rmsnorm":
        return (TritonRMSNorm if triton else RMSNorm)(cfg.n_embd, cfg.norm_eps)
    return (TritonLayerNorm if triton else nn.LayerNorm)(cfg.n_embd, eps=cfg.norm_eps)


def _silu_mul(impl: str):
    """SiLU(g) * u for swiglu_impl: torch, or the Triton kernel (torch where it is not supported)."""
    return triton_swiglu if impl == "triton" else (lambda g, u: F.silu(g) * u)


def _matmul_weights(module: nn.Module) -> int:
    """Weights of every nn.Linear in an FFN (dense MLP or one expert): 2 * d * h for GELU, 3 * d * h for SwiGLU."""
    return sum(m.weight.numel() for m in module.modules() if isinstance(m, nn.Linear))


def rope_tables(T: int, hd: int, theta: float, device=None):
    """cos, sin [T, hd] fp32 of the RoPE angles t * theta^(-2i / hd), computed in fp64, full width for apply_rope:
    cos = [cos, cos], sin = [-sin, sin] (the sign of the first half is in the table)."""
    inv_freq = theta ** (-torch.arange(0, hd, 2, dtype=torch.float64, device=device) / hd)
    ang = torch.outer(torch.arange(T, dtype=torch.float64, device=device), inv_freq)
    cos, sin = ang.cos(), ang.sin()
    return torch.cat([cos, cos], -1).float(), torch.cat([-sin, sin], -1).float()


def _rotate(x, cos, sin, sign=1.0):
    """x * cos + sign * roll(x, hd/2) * sin. fp32 tables promote a bf16 x, so it is computed in fp32; addcmul writes
    the result in x's dtype itself (out=, same rounding as .to()): 3 kernels, no separate cast."""
    return torch.addcmul(x * cos, x.roll(x.size(-1) // 2, -1), sin, value=sign, out=torch.empty_like(x))


class _Rope(torch.autograd.Function):
    """y = x * cos + R(x) * sin with R = roll by hd/2. R is its own inverse and transpose, and R(sin) = -sin, so
    dx = g * cos + R(g * sin) = g * cos - R(g) * sin: the backward is the rotation by -angle, 3 kernels like the
    forward (autograd's own backward of the forward ops took about twice as many)."""

    @staticmethod
    def forward(ctx, x, cos, sin):
        ctx.save_for_backward(cos, sin)
        return _rotate(x, cos, sin)

    @staticmethod
    def backward(ctx, g):
        cos, sin = ctx.saved_tensors
        return _rotate(g, cos, sin, -1.0), None, None


def apply_rope(x: torch.Tensor, cos: torch.Tensor, sin: torch.Tensor) -> torch.Tensor:
    """Half-split rotation of the last dim. cos, sin: rope_tables rows, broadcastable to x.
    roll(x, hd/2) = [x2, x1], so x * cos + roll(x) * sin = [x1 cos - x2 sin, x2 cos + x1 sin] (the first per-element
    form was 9 kernels per call). The model is launch-bound (host-bound) at d = 256, so the host cost per call counts:
    without grad (the reversible forward and invert, 2 of the 3 calls per layer and step) no autograd.Function."""
    if torch.is_grad_enabled() and x.requires_grad:
        return _Rope.apply(x, cos, sin)
    return _rotate(x, cos, sin)


class GQAttention(nn.Module):
    def __init__(self, cfg: ModelConfig, name: str):
        super().__init__()
        d = cfg.n_embd
        self.n_head, self.n_kv_head, self.name = cfg.n_head, cfg.n_kv_head, name
        self.eager = cfg.attn_impl == "eager"
        self.triton = cfg.attn_impl == "triton"
        self.rope = cfg.position == "rope"
        self.rotate = triton_rope if cfg.rope_impl == "triton" else apply_rope
        if self.rope:
            # fp32 on purpose: train under autocast, not model.to(bf16), which would cast these to bf16 as well and
            # lose the angle precision at large t (test_attention's pairs fail with bf16 tables).
            cos, sin = rope_tables(cfg.block_size, d // cfg.n_head, cfg.rope_theta)
            self.register_buffer("rope_cos", cos[:, None], persistent=False)   # [block_size, 1, hd]: broadcasts over
            self.register_buffer("rope_sin", sin[:, None], persistent=False)   # the heads, no reshape per call
        self.c_attn = nn.Linear(d, (cfg.n_head + 2 * cfg.n_kv_head) * (d // cfg.n_head))
        self.c_proj = nn.Linear(d, d)
        _init_linear(self.c_attn)
        _init_linear(self.c_proj, _residual_std(cfg))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        B, T, C = x.shape
        hd, kv = C // self.n_head, self.n_kv_head
        with region(f"{self.name}.qkv", 3):
            qkv = self.c_attn(x)
            if self.rope:                            # q and k heads side by side: one rotation for both
                qk, v = qkv.split([C + kv * hd, kv * hd], dim=2)   # split: its backward is one cat (two slices: 5 kernels)
                qk = qk.view(B, T, self.n_head + kv, hd)
                cos, sin = self.rope_cos, self.rope_sin
                if T != cos.size(0):
                    cos, sin = cos[:T], sin[:T]
                q, k = self.rotate(qk, cos, sin).split([self.n_head, kv], dim=2)
                v = v.view(B, T, kv, hd)
            else:
                q, k, v = qkv.split([C, kv * hd, kv * hd], dim=2)
                q, k, v = q.view(B, T, self.n_head, hd), k.view(B, T, kv, hd), v.view(B, T, kv, hd)
            q, k, v = q.transpose(1, 2), k.transpose(1, 2), v.transpose(1, 2)
            gqa = kv != self.n_head
            fused = self.triton and triton_attention_supported(q, k, v)
            if gqa and not fused and (self.eager or self.triton or not _SDPA_GQA):   # copy k / v to query heads
                k = k.repeat_interleave(self.n_head // kv, dim=1)
                v = v.repeat_interleave(self.n_head // kv, dim=1)
        with region(f"{self.name}.sdpa", 3):
            docs = _DOC_IDS
            if docs is not None and self.triton:
                raise ValueError("document_mask needs model.attn_impl=eager or sdpa")
            if fused:                                    # [B, H, T, hd] view of [B, T, H, hd]: the copy below is free
                y = triton_attention(q, k, v)
            elif docs is not None and self.eager:        # causal and same document: [B, 1, T, T]
                att = (q @ k.transpose(-2, -1)) / math.sqrt(hd)
                y = F.softmax(att.masked_fill(~_document_allow(T, x.device), float("-inf")), dim=-1) @ v
            elif docs is not None:                       # sdpa with an explicit boolean mask (no flash kernel)
                allow = _document_allow(T, x.device)
                if gqa and _SDPA_GQA:
                    y = F.scaled_dot_product_attention(q, k, v, attn_mask=allow, enable_gqa=True)
                else:
                    y = F.scaled_dot_product_attention(q, k, v, attn_mask=allow)
            elif self.eager or self.triton:
                # True above the diagonal: the future positions a query must not see
                future = torch.triu(torch.ones(T, T, dtype=torch.bool, device=x.device), diagonal=1)
                att = (q @ k.transpose(-2, -1)) / math.sqrt(hd)
                y = F.softmax(att.masked_fill(future, float("-inf")), dim=-1) @ v
            elif gqa and _SDPA_GQA:
                y = F.scaled_dot_product_attention(q, k, v, is_causal=True, enable_gqa=True)
            else:
                y = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        with region(f"{self.name}.proj", 3):
            return self.c_proj(y.transpose(1, 2).contiguous().view(B, T, C))


class MLP(nn.Module):
    def __init__(self, cfg: ModelConfig, name: str):
        super().__init__()
        d, h = cfg.n_embd, cfg.mlp_ratio * cfg.n_embd
        self.name, self.swiglu = name, cfg.activation == "swiglu"
        self.silu_mul = _silu_mul(cfg.swiglu_impl)
        bias = not self.swiglu                       # SwiGLU: no biases (until G5 says otherwise)
        self.c_fc = nn.Linear(d, h, bias=bias)       # gelu: the input projection; swiglu: the "up" (linear) branch
        self.c_proj = nn.Linear(h, d, bias=bias)
        _init_linear(self.c_fc)
        _init_linear(self.c_proj, _residual_std(cfg))
        if self.swiglu:                              # made last, so the GELU model draws the same init as before
            self.c_gate = nn.Linear(d, h, bias=False)
            _init_linear(self.c_gate)

    def forward(self, x):
        with region(self.name, 3):
            if self.swiglu:
                return self.c_proj(self.silu_mul(self.c_gate(x), self.c_fc(x)))
            return self.c_proj(F.gelu(self.c_fc(x)))


class Block(nn.Module):
    def __init__(self, cfg: ModelConfig, i: int):
        super().__init__()
        d = cfg.n_embd
        self.name, self.h = f"block{i}", cfg.rev_h
        self.ln1 = _layer_norm(cfg)
        self.attn = GQAttention(cfg, f"{self.name}.attn")
        self.ln2 = _layer_norm(cfg)
        if cfg.ffn == "moe":
            from models.moe import SparseMoE
            hidden = cfg.moe.get("ffn_hidden")
            if hidden is None:
                hidden = cfg.mlp_ratio * d
            # ffn_hidden becomes expert_hidden above; the other cfg.moe keys are SparseMoE arguments as they are
            moe_kwargs = {
                key: value for key, value in cfg.moe.items()
                if key != "ffn_hidden"
            }
            self.ffn = SparseMoE(
                d, expert_hidden=hidden, name=f"{self.name}.moe",
                proj_std=_residual_std(cfg), activation=cfg.activation, swiglu_impl=cfg.swiglu_impl,
                **moe_kwargs
            )
        else:
            self.ffn = MLP(cfg, f"{self.name}.mlp")

    def _ln(self, ln, x, tag, residual=None):
        """ln(x + residual). RMSNorm takes the residual itself (the Triton one adds in its kernel); for LayerNorm
        the add stays outside the region, as before."""
        if residual is not None and not getattr(ln, "fuses_add", False):
            x, residual = x + residual, None
        with region(f"{self.name}.{tag}", 3):
            return ln(x) if residual is None else ln(x, residual)

    def f(self, p):
        """Residual function: both stacks add (a multiple of) it to the stream."""
        a = self.attn(self._ln(self.ln1, p, "ln1"))
        return a + self.ffn(self._ln(self.ln2, p, "ln2", a))

    def update(self, prev, curr):
        return prev + 2 * self.h * self.f(curr)

    def invert(self, prev_out, curr_out):
        return curr_out - 2 * self.h * self.f(prev_out)

    def forward(self, x):
        """Plain residual block: x + f(x)."""
        return x + self.f(x)


class GPT(nn.Module):
    def __init__(self, cfg: ModelConfig, token_bytes=None, head_bytes=None):
        """token_bytes: (bytes [V, P] uint8, lens [V]) from models.ke1, only when cfg.embedding == 'ke1'.
        head_bytes: (rows [V, <=32] uint8, lengths [V]) for head_mode='kas_v2'; default is G4's frozen p1536 table."""
        super().__init__()
        self.cfg = cfg
        d = cfg.n_embd
        if cfg.embedding == "ke1":
            if token_bytes is None:
                raise ValueError("embedding=ke1 needs the tokenizer's byte table (token_bytes)")
            if token_bytes[0].size(0) != cfg.vocab_size or token_bytes[1].size(0) != cfg.vocab_size:
                raise ValueError("KE byte table must match model.vocab_size")
            from models.ke1 import KroneckerEmbedding
            self.tok = KroneckerEmbedding(token_bytes, d, cfg.ke_max_pos, cfg.ke_mode)
        elif cfg.embedding == "ke2":
            from models.ke2 import KE2Embedding
            self.tok = KE2Embedding(cfg.vocab_size, d, cfg.ke_max_pos, token_bytes)   # G4's raw table by default
        else:
            self.tok = nn.Embedding(cfg.padded_vocab_size, d)   # padded rows are never indexed; tied head shares them
            nn.init.normal_(self.tok.weight, mean=0.0, std=0.02)
        self.pos = None
        if cfg.position == "learned":
            self.pos = nn.Embedding(cfg.block_size, d)
            nn.init.normal_(self.pos.weight, mean=0.0, std=0.02)
        self.blocks = nn.ModuleList(Block(cfg, i) for i in range(cfg.n_layer))
        self.ln_f = _layer_norm(cfg)
        self.prior_identity = None
        if cfg.head_mode == "kas_v2":
            from models.kas_v2 import KASCodec, KASHead, initialize_prior, load_kas_table
            rows, lengths = head_bytes if head_bytes is not None else load_kas_table(cfg.vocab_size)
            if len(rows) != cfg.vocab_size:
                raise ValueError(f"KAS byte table has {len(rows)} rows, model.vocab_size is {cfg.vocab_size}")
            self.kas_codec = KASCodec()      # a submodule here, so .to() moves its float64 G / Phi with the model
            self.head = KASHead(rows, lengths, d, self.kas_codec)
            if cfg.kas_prior:
                self.prior_identity = initialize_prior(self.head, {})
        else:
            self.head = nn.Linear(d, cfg.padded_vocab_size, bias=False)
            # Tie when embedding=table and tie_embeddings is not False (None keeps the legacy table-tied default).
            if cfg.embedding == "table" and cfg.tie_embeddings is not False:
                self.head.weight = self.tok.weight
            else:
                nn.init.normal_(self.head.weight, mean=0.0, std=0.02)
        if cfg.mtp:
            # kas_fold: MTP reuses the same KAS fold (Admin 30 Nov); no second dense head.
            if cfg.head_mode == "kas_v2" and cfg.kas_fold:
                self.mtp_head = None
            else:
                self.mtp_head = nn.Linear(d, cfg.padded_vocab_size, bias=False)
                nn.init.normal_(self.mtp_head.weight, mean=0.0, std=0.02)
        if cfg.vocab_pad_mode == "mask" and cfg.padded_vocab_size != cfg.vocab_size:
            pad_bias = torch.zeros(cfg.padded_vocab_size)         # 0 on real ids, -inf on padding: exp(-inf) = 0
            pad_bias[cfg.vocab_size:] = float("-inf")
            self.register_buffer("pad_bias", pad_bias, persistent=False)   # not a parameter, not in the state_dict
        self.loss_parts = None

    def forward(self, idx: torch.Tensor, targets: torch.Tensor | None = None):
        """idx, targets: [B, T] int64. Returns (logits, loss); loss is None without targets."""
        B, T = idx.shape
        if _DOC_IDS is not None and tuple(_DOC_IDS.shape) != (B, T):
            raise ValueError(f"document_mask doc_ids {tuple(_DOC_IDS.shape)} != (B, T) {(B, T)}")
        if _DOC_POS is not None and tuple(_DOC_POS.shape) != (B, T):
            raise ValueError(f"document_mask pos_ids {tuple(_DOC_POS.shape)} != (B, T) {(B, T)}")
        if T > self.cfg.block_size:
            raise ValueError(f"sequence length {T} > block_size {self.cfg.block_size}")
        if self.cfg.mtp and targets is not None and T < 2:
            raise ValueError("mtp needs T >= 2: the t+2 target of the last position does not exist")
        with region("embed", 2):
            x = self.embed(idx)
        x = mark(x, "stack", 1)
        with region("stack", 1):
            if self.cfg.reversible:
                from models.reversible import ReversibleOnePassStack, ReversibleStack
                stack = ReversibleOnePassStack if self.cfg.rev_impl == "one_pass" else ReversibleStack
                x = stack.apply(x, self.blocks)
            else:
                for i, blk in enumerate(self.blocks):
                    x = mark(x, f"block{i}", 2)
                    with region(f"block{i}", 2):
                        x = blk(x)
        x = mark(x, "head+loss", 1)
        with region("head+loss", 2):
            with region("head+loss.ln_f", 3):
                x = self.ln_f(x)
            if targets is not None and self.cfg.head_mode == "kas_v2" and self.cfg.kas_fold:
                return None, self._kas_fold_ntp_mtp(x, targets)
            if targets is not None and self.cfg.ce_impl in MEMORY_BOUNDED_CE_IMPLS:
                loss = self._head_ce(self.head, x.reshape(B * T, -1), targets.reshape(B * T))
                return None, self._add_mtp(loss, x, targets)
            out = self._head_out(self.head, x)
            logits = self._real_columns(out)                      # returned logits: [B, T, vocab_size] always
            loss = None
            if targets is not None:
                loss = F.cross_entropy(self._ce_input(out).reshape(B * T, -1), targets.reshape(B * T),
                                       ignore_index=IGNORE_INDEX)
                loss = self._add_mtp(loss, x, targets)
        return logits, loss

    def _head_out(self, head, x):
        """head(x) at the padded width. vocab_pad_mode='mask': the padded columns get a -inf bias that the matmul adds
        itself (no extra pass over the logits), so they drop out of the softmax and get zero gradient.
        head_mode='kas_v2': the KAS head returns a transposed view; one contiguous [..., V] copy for the loss."""
        if head is self.head and self.cfg.head_mode == "kas_v2":
            return head(x).contiguous()
        if self.cfg.vocab_pad_mode == "mask" and head.weight.shape[0] != self.cfg.vocab_size:
            return F.linear(x, head.weight, self.pad_bias)
        return head(x)

    def _real_columns(self, out):
        """[..., vocab_size]: the padding columns cut off (a view; nothing is copied until it is used)."""
        return out if out.shape[-1] == self.cfg.vocab_size else out[..., :self.cfg.vocab_size]

    def _ce_input(self, out):
        """fp32 logits the loss reads. slice: only the real columns (one strided copy). mask: the padded width, whose
        extra columns are -inf (one contiguous copy, as for an unpadded head)."""
        return (out if self.cfg.vocab_pad_mode == "mask" else self._real_columns(out)).float()

    def _logits(self, head, x):
        """head(x) with the padding columns cut off: [..., vocab_size], so no padded id is ever returned."""
        return self._real_columns(self._head_out(head, x))

    def embed(self, idx: torch.Tensor) -> torch.Tensor:
        """Stack input: token embedding, plus the position table when cfg.position == 'learned'."""
        x = self.tok(idx)
        if self.pos is not None:
            if _DOC_IDS is not None:                       # packed rows: positions restart at each document
                pos = _DOC_POS if _DOC_POS is not None else document_positions(_DOC_IDS)
                x = x + self.pos(pos.to(device=idx.device, dtype=torch.long))
            else:
                x = x + self.pos(torch.arange(idx.shape[1], device=idx.device))
        return x

    def _kas_fold_ntp_mtp(self, x, targets):
        """Fold KAS once; NTP (+ MTP if on) share the same W_fold. Related: #1069 / #1070."""
        from models.kas_fold_opts import fold_once, linear_ce_from_fold, ce_chunk_v
        B, T, _ = x.shape
        y_ntp = targets.reshape(B * T)
        h_ntp = x.reshape(B * T, -1)
        keep = None
        if self.cfg.kas_fold_chunk_v > 0:
            ntp = ce_chunk_v(
                self.head, h_ntp, y_ntp, keep,
                v_chunk=self.cfg.kas_fold_chunk_v, ignore_index=IGNORE_INDEX,
                dtype=self.cfg.kas_fold_dtype,
            )
            W, b = None, None
            mtp_reuse = "Y"
        else:
            W, b = fold_once(self.head, keep, dtype=self.cfg.kas_fold_dtype)
            ntp = linear_ce_from_fold(
                h_ntp, W, b, y_ntp, ignore_index=IGNORE_INDEX, chunks=self.cfg.ce_chunks,
            )
            mtp_reuse = "Y"
        if not self.cfg.mtp:
            self.loss_parts = {"ntp": ntp.detach(), "mtp_reuse": mtp_reuse}
            return ntp
        with region("head+loss.mtp", 3):
            ym = targets[:, 1:]
            if _DOC_IDS is not None:
                d = _DOC_IDS.to(ym.device)
                ym = ym.masked_fill(d[:, 1:] != d[:, :-1], IGNORE_INDEX)
            xm, ym = x[:, :-1].reshape(-1, x.shape[-1]), ym.reshape(-1)
            if W is None:
                mtp = ce_chunk_v(
                    self.head, xm, ym, keep,
                    v_chunk=self.cfg.kas_fold_chunk_v, ignore_index=IGNORE_INDEX,
                    dtype=self.cfg.kas_fold_dtype,
                )
            else:
                mtp = linear_ce_from_fold(
                    xm, W, b, ym, ignore_index=IGNORE_INDEX, chunks=self.cfg.ce_chunks,
                )
        self.loss_parts = {"ntp": ntp.detach(), "mtp": mtp.detach(), "mtp_reuse": mtp_reuse}
        return ntp + mtp

    def _add_mtp(self, ntp, x, targets):
        """ntp + the t+2 loss of mtp_head (cfg.mtp); ntp unchanged otherwise. x: ln_f output [B, T, d]."""
        if not self.cfg.mtp:
            return ntp
        with region("head+loss.mtp", 3):
            # targets[t] is token t+1, so token t+2 is targets[t+1]: drop the last position, shift the targets
            ym = targets[:, 1:]
            if _DOC_IDS is not None:                     # packed rows: no t+2 target from the next document (#890)
                d = _DOC_IDS.to(ym.device)
                ym = ym.masked_fill(d[:, 1:] != d[:, :-1], IGNORE_INDEX)
            xm, ym = x[:, :-1].reshape(-1, x.shape[-1]), ym.reshape(-1)
            if self.cfg.ce_impl in MEMORY_BOUNDED_CE_IMPLS:
                mtp = self._head_ce(self.mtp_head, xm, ym)
            else:
                mtp = F.cross_entropy(self._ce_input(self._head_out(self.mtp_head, xm)), ym, ignore_index=IGNORE_INDEX)
        self.loss_parts = {"ntp": ntp.detach(), "mtp": mtp.detach(), "mtp_reuse": "N"}
        return ntp + mtp

    def _chunked_ce(self, head, x, y):
        """Mean CE of head(x) in checkpointed position chunks, to bound the saved logits.
        Same value as the plain path (mean over non-ignored targets), except an all-ignored batch gives 0, not NaN."""
        def piece(xc, yc):
            return F.cross_entropy(self._ce_input(self._head_out(head, xc)), yc, reduction="sum",
                                   ignore_index=IGNORE_INDEX)
        total = sum(torch.utils.checkpoint.checkpoint(piece, xc, yc, use_reentrant=False)
                    for xc, yc in zip(x.chunk(self.cfg.ce_chunks), y.chunk(self.cfg.ce_chunks)))
        return total / (y != IGNORE_INDEX).sum().clamp_min(1)

    def _head_ce(self, head, x, y):
        """Mean CE of head(x) by the memory-bounded cfg.ce_impl; chunked when it is none of the fused ones.
        The fused kernels take the first vocab_size rows of the weight, so padding rows stay out of the softmax."""
        if head is self.head and self.cfg.head_mode == "kas_v2" and not self.cfg.kas_fold:
            return self._chunked_ce(head, x, y)
        if head is self.head and self.cfg.head_mode == "kas_v2" and self.cfg.kas_fold:
            from models.kas_fold_opts import fold_once, linear_ce_from_fold
            W, b = fold_once(self.head, dtype=self.cfg.kas_fold_dtype)
            return linear_ce_from_fold(x, W, b, y, ignore_index=IGNORE_INDEX, chunks=self.cfg.ce_chunks)
        V = self.cfg.vocab_size
        weight = head.weight if head.weight.shape[0] == V else head.weight[:V]
        bias = head.bias if head.bias is None or head.bias.shape[0] == V else head.bias[:V]   # heads are bias=False today
        if self.cfg.ce_impl == "fused_triton":           # ce_impl=fused without CUDA or Triton
            return linear_cross_entropy_cublas(x, weight, y, bias=bias, chunks=self.cfg.ce_chunks,
                                               ignore_index=IGNORE_INDEX)
        if self.cfg.ce_impl == "fused":
            return linear_cross_entropy_fused(
                x, weight, y, bias=bias,
                chunks=self.cfg.ce_chunks, ignore_index=IGNORE_INDEX,
            )
        if self.cfg.ce_impl == "triton_liger":
            return linear_cross_entropy_liger(
                x, weight, y, bias=bias,
                ignore_index=IGNORE_INDEX,
            )
        if self.cfg.ce_impl == "triton_cce":
            return linear_cross_entropy_cce(
                x, weight, y, bias=bias,
                ignore_index=IGNORE_INDEX,
            )
        return self._chunked_ce(head, x, y)

    def param_counts(self):
        """(total, active). active = the matmul weights one token multiplies with (attention, router, top_k + shared
        experts, KE projection, heads); not biases, norms or lookup tables. Counted by module, so a tied head counts."""
        total = sum(p.numel() for p in self.parameters())
        # head rows counted at vocab_size: padding (vocab_pad_multiple) is not model work, so active params and
        # model FLOPs are the same padded or not. total (parameters()) is the real storage, padded rows included.
        active = self.cfg.vocab_size * self.cfg.n_embd * (2 if self.cfg.mtp else 1)
        if self.cfg.head_mode == "kas_v2":   # KAS: W_out [d, 2048], tok_c [64, d], tok_u [V, 64] instead of V x d
            h = self.head
            active += h.W_out.numel() + h.tok_c.numel() + h.tok_u.numel() - self.cfg.vocab_size * self.cfg.n_embd
        if self.cfg.embedding in ("ke1", "ke2"):
            active += self.tok.proj.weight.numel()
        for blk in self.blocks:
            active += blk.attn.c_attn.weight.numel() + blk.attn.c_proj.weight.numel()
            ffn = blk.ffn
            if isinstance(ffn, MLP):
                active += _matmul_weights(ffn)
            else:
                per_expert = _matmul_weights(ffn.experts[0])
                active += ffn.router.weight.numel() + per_expert * (ffn.top_k + len(ffn.shared))
        return total, active

    def moe_layers(self):
        """All SparseMoE modules (the bench calls update_bias() on each after every step)."""
        if self.cfg.ffn != "moe":
            return []
        return [blk.ffn for blk in self.blocks]
