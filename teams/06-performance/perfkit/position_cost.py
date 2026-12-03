"""Per-sequence model FLOPs split into attention and linear parts, for the "half the positions" cost claim.

Per token, perfkit.metrics.flops_per_token (method g6-v1) counts 6 * active + 12 * n_layer * n_embd * T:
the first term (weights every token multiplies with) does not depend on T, the second (attention scores) grows with T.
Per sequence, multiply by T: the linear part grows with T and the attention part with T squared. So a sequence with half
the positions costs 1/2 of the linear part and 1/4 of the attention part.

This module takes the model as input and reuses the repo's own count, so the result moves with it. It pins g6-v1.
CPU only, no hardware involved. Command line:

    python -m perfkit.position_cost --layers 8 --d 512 --vocab 131072 --experts 16 --top-k 2 --shared 1 --positions 4096
"""
import argparse
from fractions import Fraction

import torch

from models.config import ModelConfig
from models.gpt import GPT
from perfkit.metrics import flops_per_token

METHOD = "g6-v1"


def _check_positions(positions, even=False):
    if not isinstance(positions, int) or isinstance(positions, bool) or positions <= 0:
        raise ValueError(f"positions must be a positive int, got {positions!r}")
    if even and positions % 2:
        raise ValueError(f"positions must be even to halve them, got {positions}")


def position_cost(model, positions: int) -> dict:
    """Model FLOPs per sequence at `positions`: {"positions", "linear", "attention", "total"} (integers)."""
    _check_positions(positions)
    active = model.param_counts()[1]
    per_token = flops_per_token(model, positions, method=METHOD)["model_flops_per_token"]
    linear = 6 * active * positions
    total = per_token * positions
    return {"positions": positions, "linear": linear, "attention": total - linear, "total": total}


def half_positions_ratio(model, positions: int) -> dict:
    """Cost at `positions // 2` divided by cost at `positions`, per part, as exact Fractions."""
    _check_positions(positions, even=True)
    full, half = position_cost(model, positions), position_cost(model, positions // 2)
    return {part: Fraction(half[part], full[part]) for part in ("attention", "linear", "total")}


def proxy_model(layers: int, d: int, vocab: int, experts: int, top_k: int, shared: int, heads: int = 8):
    """A model with no real weights (meta device): enough to count parameters and FLOPs."""
    cfg = ModelConfig(vocab_size=vocab, block_size=4096, n_layer=layers, n_head=heads, n_embd=d, ffn="moe",
                      moe=dict(num_experts=experts, top_k=top_k, num_shared=shared))
    with torch.device("meta"):
        return GPT(cfg)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--layers", type=int, required=True)
    ap.add_argument("--d", type=int, required=True)
    ap.add_argument("--vocab", type=int, required=True)
    ap.add_argument("--experts", type=int, required=True)
    ap.add_argument("--top-k", type=int, required=True)
    ap.add_argument("--shared", type=int, required=True)
    ap.add_argument("--positions", type=int, default=4096)
    args = ap.parse_args(argv)
    model = proxy_model(args.layers, args.d, args.vocab, args.experts, args.top_k, args.shared)
    full, half = position_cost(model, args.positions), position_cost(model, args.positions // 2)
    ratio = half_positions_ratio(model, args.positions)
    print(f"method {METHOD}, model FLOPs per sequence, active params {model.param_counts()[1]:,}")
    print(f"{'part':<10}{'positions ' + str(full['positions']):>26}{'positions ' + str(half['positions']):>26}  ratio")
    for part in ("attention", "linear", "total"):
        print(f"{part:<10}{full[part]:>26,}{half[part]:>26,}  {float(ratio[part]):.4f} ({ratio[part]})")


if __name__ == "__main__":
    main()
