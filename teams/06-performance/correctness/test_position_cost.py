"""Half the positions per sequence: attention costs 1/4, linear costs 1/2, counted by the repo's own FLOP formula."""
from fractions import Fraction

import pytest

from models.config import ModelConfig
from models.gpt import GPT
from perfkit.metrics import flops_per_token
from perfkit.position_cost import half_positions_ratio, position_cost, proxy_model

POSITIONS = 4096


def _tiny(n_layer, n_embd):
    return GPT(ModelConfig(vocab_size=32, block_size=8, n_layer=n_layer, n_head=2, n_embd=n_embd))


@pytest.mark.parametrize("n_layer,n_embd", [(2, 8), (4, 16)])
def test_half_positions_costs_a_quarter_attention_and_half_linear(n_layer, n_embd):
    ratio = half_positions_ratio(_tiny(n_layer, n_embd), POSITIONS)
    assert ratio["attention"] == Fraction(1, 4)
    assert ratio["linear"] == Fraction(1, 2)


@pytest.mark.parametrize("n_layer,n_embd", [(2, 8), (4, 16)])
def test_total_ratio_lies_between_and_follows_the_split(n_layer, n_embd):
    model = _tiny(n_layer, n_embd)
    full, ratio = position_cost(model, POSITIONS), half_positions_ratio(model, POSITIONS)
    expected = (Fraction(full["attention"], 4) + Fraction(full["linear"], 2)) / full["total"]
    assert Fraction(1, 4) < ratio["total"] < Fraction(1, 2)
    assert ratio["total"] == expected


def test_parts_add_up_and_follow_the_repo_flop_count():
    model = _tiny(2, 8)
    for positions in (POSITIONS, POSITIONS // 2):
        cost = position_cost(model, positions)
        per_token = flops_per_token(model, positions, method="g6-v1")["model_flops_per_token"]
        assert cost["attention"] + cost["linear"] == cost["total"] == per_token * positions
        assert cost["attention"] == 12 * 2 * 8 * positions * positions       # 12 * layers * d * T per token, times T
        assert cost["linear"] == 6 * model.param_counts()[1] * positions


def test_ratios_for_the_dryrun2_proxy_shape():
    """8 layers, d 512, 16 + 1 experts, top 2, vocab 131072 (the dryrun2 T2 proxy), counted on the meta device."""
    model = proxy_model(layers=8, d=512, vocab=131072, experts=16, top_k=2, shared=1)
    full, half = position_cost(model, POSITIONS), position_cost(model, POSITIONS // 2)
    ratio = half_positions_ratio(model, POSITIONS)
    assert full["attention"] == 12 * 8 * 512 * POSITIONS ** 2
    assert half["attention"] * 4 == full["attention"] and half["linear"] * 2 == full["linear"]
    assert Fraction(1, 4) < ratio["total"] < Fraction(1, 2)


@pytest.mark.parametrize("bad", [0, -1, True, 4096.0, "4096"])
def test_positions_must_be_a_positive_int(bad):
    with pytest.raises(ValueError, match="positive int"):
        position_cost(_tiny(2, 8), bad)


def test_halving_needs_an_even_count():
    with pytest.raises(ValueError, match="even"):
        half_positions_ratio(_tiny(2, 8), 4097)
