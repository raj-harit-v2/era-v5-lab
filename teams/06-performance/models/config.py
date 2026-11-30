"""Model config and YAML loading.  Contract: bench, report and tests read these field names.

    cfg = load_config("configs/base.yaml", ["model.n_layer=4", "run.batch_size=8"])
    mcfg = model_config(cfg)          # ModelConfig

No model number is hard-coded anywhere else. The YAML is the only source of values: a key written twice, an
override of a key the config lacks, or a model field missing from the YAML is an error. New fields get a default,
so old configs still load; the dataclass defaults only serve tests that build one part directly.
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import yaml

MOE_KEYS = {"num_experts", "top_k", "num_shared", "bias_gamma", "dispatch", "ffn_hidden", "router_impl"}   # SparseMoE keyword arguments
HEAD_MODES = ("dense", "kas_v2")
KAS_CE_IMPLS = ("torch", "chunked", "fused", "triton_liger", "triton_cce", "fused_triton")
KAS_FOLD_DTYPES = ("fp32", "bf16")
CE_IMPLS = ("torch", "chunked", "fused", "triton_liger", "triton_cce", "fused_triton")
ATTN_IMPLS = ("sdpa", "eager", "triton")
ACTIVATIONS = ("gelu", "swiglu")
REV_IMPLS = ("two_pass", "one_pass")
POSITIONS = ("learned", "rope")
LN_IMPLS = ("torch_ln", "triton_ln")
VOCAB_PAD_MODES = ("slice", "mask")
NORMS = ("layernorm", "rmsnorm")
KERNEL_IMPLS = ("torch", "triton")        # swiglu_impl, rope_impl, moe.router_impl


@dataclass
class ModelConfig:
    vocab_size: int = 131072         # exact BrahmicTokenizer-131K vocabulary, no padding
    vocab_pad_multiple: int = 1      # ROUND-UP GRANULARITY, not an amount to add: head rows = vocab_size rounded up to
                                     # the next multiple of this. 1 = no padding; 128: 50257 -> 50304, 131072 stays
                                     # 131072 (already a multiple). Padded columns are sliced off the logits, so the
                                     # loss and outputs do not change. Applies to the head and a tied table only
    vocab_pad_mode: str = "mask"     # how the padded columns leave the loss (only when padding is on): mask (default) = a
                                     # -inf bias on those columns, added by the head matmul, loss runs at the padded width;
                                     # slice = cut them off the logits (one strided copy, ~8% slower step). Same loss and grads
    block_size: int = 512            # sequence length T
    n_layer: int = 9
    n_head: int = 8                  # query heads
    n_kv_head: int | None = None     # GQA: key/value heads, divides n_head; None = n_head (plain multi-head)
    n_embd: int = 256                # d_model
    norm: str = "layernorm"          # layernorm (with bias) | rmsnorm (G5 form, models/norm.py): every block norm and ln_f
    norm_eps: float = 1e-5           # eps of either norm (1e-5 = nn.LayerNorm default)
    ln_impl: str = "torch_ln"        # torch_ln | triton_ln (CUDA/Triton): backend of model.norm
    attn_impl: str = "sdpa"          # sdpa (F.scaled_dot_product_attention) | eager (explicit softmax; G5 config_v0)
                                     # | triton (kernels/attention.py: flash, deterministic backward; else eager)
    position: str = "learned"        # learned (block_size x d table added to the embedding) | rope (rotary q, k)
    rope_theta: float | None = None  # RoPE base: pair i of a head turns by t * rope_theta^(-2i / head_dim);
                                     # required with position=rope (no silent default), unused by learned
    mlp_ratio: int = 4               # MLP / expert hidden = mlp_ratio * n_embd
    swiglu_impl: str = "torch"       # torch | triton (kernels/swiglu.py): SiLU(gate) * up, activation=swiglu only
    rope_impl: str = "torch"         # torch (apply_rope) | triton (kernels/rope.py), position=rope only
    activation: str = "gelu"         # gelu: c_proj(GELU(c_fc x)), with biases | swiglu: c_proj(SiLU(c_gate x) * c_fc x),
                                     # no biases. Dense MLP, routed experts (every dispatch) and shared experts
    embedding: str = "table"         # table (tied head) | ke1 (Kronecker v1, untied head) | ke2 (Kronecker v2, G4 raw table, untied head)
    tie_embeddings: bool | None = None  # None: tie iff embedding==table; True: require table; False: never tie
    ke_max_pos: int = 32             # KE v1 byte positions: codec dim = 256 * ke_max_pos
    ke_mode: str = "dynamic"         # KE v1: dynamic (codec every step) | cached (V x D table)
    ffn: str = "mlp"                 # mlp | moe
    moe: dict = field(default_factory=lambda: dict(num_experts=8, top_k=2, num_shared=0,
                                                   bias_gamma=0.01, dispatch="loop", ffn_hidden=None,
                                                   router_impl="torch"))
    reversible: bool = False         # True: midpoint reversible stack
    rev_h: float = 1.0               # midpoint step size
    rev_impl: str = "two_pass"       # two_pass (invert + recompute) | one_pass (single f in backward)
    ce_impl: str = "torch"           # torch | chunked | fused | triton_liger | triton_cce
                                     # | fused_triton (kernels/linear_ce_cublas.py: cuBLAS matmuls + Triton softmax grad)
    ce_chunks: int = 8                # number of token chunks for chunked / fused / fused_triton
    mtp: bool = False                # True: second untied head predicts token t+2 (G5 config_v0); loss = ntp + mtp
    head_mode: str = "dense"         # dense (nn.Linear head) | kas_v2 (Team 4's KAS V2 head, models/kas_v2.py: untied,
                                     # frozen p1536 byte table, vocab_size rows, ce_impl torch | chunked). kas_v2 data
                                     # uses the frozen p1536 tokenizer (sha e6b93a93, TSAI review of #967). kas_v2 with
                                     # reversible=True is not supported yet (full run tracked in issue #856).
    kas_prior: bool = True           # kas_v2: initialize head.unigram from Team 3's p1536 counts (Team 5's default);
                                     # False leaves it at zero (tests with a small byte table)
    kas_fold: bool = False           # Lab-5 Admin speed path: fold KAS head once per forward (#1069/#1070), enable fused CE
    kas_fold_dtype: str = "fp32"     # fp32 | bf16 — W_fold storage; matmul accumulates in fp32
    kas_fold_chunk_v: int = 0        # 0 = full W_fold; >0 = V-chunked logits path (memory experiment)

    def __post_init__(self):
        assert self.embedding in ("table", "ke1", "ke2"), f"embedding={self.embedding!r}"
        assert self.tie_embeddings in (None, True, False), f"tie_embeddings={self.tie_embeddings!r}"
        if self.tie_embeddings is True:
            assert self.embedding == "table", (
                "tie_embeddings=True requires model.embedding='table' (KE1/KE2 has no [V, d] table)"
            )
        assert self.head_mode in HEAD_MODES, f"head_mode={self.head_mode!r} not in {HEAD_MODES}"
        if self.head_mode == "kas_v2":
            assert self.tie_embeddings is not True, "head_mode=kas_v2 has no [V, d] weight to tie"
            assert self.vocab_pad_multiple == 1, "head_mode=kas_v2 returns exactly vocab_size logits (no padding)"
            if self.kas_fold:
                assert self.kas_fold_dtype in KAS_FOLD_DTYPES, (
                    f"kas_fold_dtype={self.kas_fold_dtype!r} not in {KAS_FOLD_DTYPES}")
                assert type(self.kas_fold_chunk_v) is int and self.kas_fold_chunk_v >= 0, (
                    f"kas_fold_chunk_v={self.kas_fold_chunk_v!r} must be an int >= 0")
                assert self.ce_impl in CE_IMPLS, f"ce_impl={self.ce_impl!r} not in {CE_IMPLS}"
            else:
                assert self.ce_impl in ("torch", "chunked"), (
                    f"head_mode=kas_v2 without kas_fold needs ce_impl torch|chunked (got {self.ce_impl!r}); "
                    "set model.kas_fold=true for fused/liger on a folded W")
            assert not self.reversible, (
                "head_mode=kas_v2 with reversible=True is not supported yet (issue #856 is open for a full run)")
        assert self.ffn in ("mlp", "moe"), f"ffn={self.ffn!r}"
        assert self.vocab_pad_mode in VOCAB_PAD_MODES, f"vocab_pad_mode={self.vocab_pad_mode!r} not in {VOCAB_PAD_MODES}"
        assert type(self.vocab_pad_multiple) is int and self.vocab_pad_multiple >= 1, \
            f"vocab_pad_multiple={self.vocab_pad_multiple!r} must be a positive integer"
        assert self.n_embd % self.n_head == 0, "n_embd must be divisible by n_head"
        assert self.attn_impl in ATTN_IMPLS, f"attn_impl={self.attn_impl!r} not in {ATTN_IMPLS}"
        assert self.activation in ACTIVATIONS, f"activation={self.activation!r} not in {ACTIVATIONS}"
        assert self.ln_impl in LN_IMPLS, f"ln_impl={self.ln_impl!r} not in {LN_IMPLS}"
        assert self.norm in NORMS, f"norm={self.norm!r} not in {NORMS}"
        assert isinstance(self.norm_eps, (int, float)) and 0 < self.norm_eps < 1, "norm_eps must be in (0, 1)"
        assert self.swiglu_impl in KERNEL_IMPLS, f"swiglu_impl={self.swiglu_impl!r} not in {KERNEL_IMPLS}"
        assert self.rope_impl in KERNEL_IMPLS, f"rope_impl={self.rope_impl!r} not in {KERNEL_IMPLS}"
        assert self.moe.get("router_impl", "torch") in KERNEL_IMPLS, (
            f"moe.router_impl={self.moe.get('router_impl')!r} not in {KERNEL_IMPLS}")
        assert self.rev_impl in REV_IMPLS, f"rev_impl={self.rev_impl!r} not in {REV_IMPLS}"
        assert self.position in POSITIONS, f"position={self.position!r} not in {POSITIONS}"
        if self.position == "rope":
            assert (self.n_embd // self.n_head) % 2 == 0, "position=rope needs an even head dim"
            assert self.rope_theta is not None, (
                "position=rope needs model.rope_theta (e.g. model.rope_theta=10000); null is for learned only")
            assert self.rope_theta > 0, "rope_theta must be > 0"
        assert self.ce_impl in CE_IMPLS, f"ce_impl={self.ce_impl!r} not in {CE_IMPLS}"
        assert self.ce_chunks > 0, "cross-entropy chunk size must be positive"
        unknown = sorted(set(self.moe) - MOE_KEYS)
        assert not unknown, f"unknown moe keys {unknown}; known: {sorted(MOE_KEYS)}"
        hidden = self.moe.get("ffn_hidden")
        assert hidden is None or (type(hidden) is int and hidden > 0), (
            "model.moe.ffn_hidden must be a positive integer or null"
        )
        if self.ffn == "moe" and hidden is None:
            assert type(self.mlp_ratio) is int and self.mlp_ratio > 0, (
                "MoE requires ffn_hidden or positive mlp_ratio"
            )
        if self.n_kv_head is None:
            self.n_kv_head = self.n_head
        assert self.n_kv_head > 0 and self.n_head % self.n_kv_head == 0, "n_kv_head must be > 0 and divide n_head"

    @property
    def padded_vocab_size(self) -> int:
        """Rows of the output head: vocab_size rounded up to a multiple of vocab_pad_multiple (== vocab_size at 1)."""
        m = self.vocab_pad_multiple
        return -(-self.vocab_size // m) * m

    def to_dict(self):
        return asdict(self)


def _merge(base, over):
    """base with over's values on top; nested dicts merge key by key (inherit: child over parent)."""
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a key written twice in one mapping (plain YAML keeps the last one silently)."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise ValueError(f"duplicate key {key!r} at line {key_node.start_mark.line + 1}: "
                                 f"{key_node.start_mark.name}")
            seen.add(key)
        return super().construct_mapping(node, deep)


def load_config(path, overrides=()):
    """YAML with `inherit: <parent>.yaml`, then `a.b.c=value` overrides (values parsed as YAML).
    An override must name a key the config already has."""
    path = Path(path)
    with open(path) as f:
        cfg = yaml.load(f, Loader=_UniqueKeyLoader) or {}
    parent = cfg.pop("inherit", None)
    if parent:
        cfg = _merge(load_config(path.parent / parent), cfg)
    for o in overrides:
        key, sep, val = o.partition("=")
        if not sep:
            raise ValueError(f"override {o!r} must look like key=value")
        node = cfg
        *head, last = key.split(".")
        for h in head:
            if not isinstance(node.get(h), dict):
                raise KeyError(f"override {o!r}: the config has no section {h!r} (see configs/base.yaml)")
            node = node[h]
        if last not in node:
            raise KeyError(f"override {o!r}: the config has no key {key!r} (see configs/base.yaml)")
        node[last] = yaml.safe_load(val)
    return cfg


def model_config(cfg: dict) -> ModelConfig:
    """ModelConfig from a whole config (its model section) or a model dict; every field must be set."""
    m = dict(cfg.get("model", cfg))
    known = {f.name for f in fields(ModelConfig)}
    unknown = sorted(set(m) - known)
    if unknown:
        raise KeyError(f"unknown model keys {unknown}: add them to ModelConfig (with a default) first")
    missing = sorted(known - set(m))
    if missing:
        raise KeyError(f"model keys {missing} are not in the config: set them in configs/base.yaml")
    return ModelConfig(**m)
