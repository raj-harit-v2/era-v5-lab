"""Optimizer parameter assignment, numerical updates, state restore, and scaler checks."""
import copy
import os
from unittest.mock import patch

import numpy as np
import pytest
import torch
from torch import nn

from correctness.framework import PAIRS, Case, check, pair, pairs_in
from dataio.loader import Loader
from dataio.tokenizer import BrahmicTokenizer
from models.config import ModelConfig
from models.gpt import GPT
from models.ke1 import KroneckerEmbedding
from models.optim import (Muon, MuonAdamW, Optimizers, build_optimizer,
                          zeropower_via_newtonschulz5, zeropower_via_newtonschulz5_batched)



@pair("optim.muon_ns.batched", tol=5e-3, grad_tol=5e-3)
def _batched_muon_ns_case(device):
    """Compare the same Newton-Schulz transform and input gradients, loop vs batched."""
    if device.type == "cuda":
        torch.cuda.init()
    generator = torch.Generator(device=device).manual_seed(73)
    wide = torch.randn(5, 4, 3, generator=generator, device=device).requires_grad_()
    tall = torch.randn(5, 3, 4, generator=generator, device=device).requires_grad_()

    def loop(wide_grad, tall_grad):
        return (torch.stack([zeropower_via_newtonschulz5(g) for g in wide_grad]),
                torch.stack([zeropower_via_newtonschulz5(g) for g in tall_grad]))

    def batched(wide_grad, tall_grad):
        return (zeropower_via_newtonschulz5_batched(wide_grad),
                zeropower_via_newtonschulz5_batched(tall_grad))

    return Case(ref=loop, fast=batched, inputs=[wide, tall])


def _optimizer_updates_case(device, kind):
    """Same initial parameters and gradient sequence, replayed through loop and optimized updates."""
    generator = torch.Generator(device=device).manual_seed(101)
    initial = torch.randn(4, 4, 4, generator=generator, device=device)
    gradients = torch.randn(4, 4, 4, 4, generator=generator, device=device)

    def run(initial_params, grad_steps, impl):
        params = [torch.nn.Parameter(p.clone()) for p in initial_params]
        if kind == "muon":
            optimizer = Muon(params, lr=0.012, momentum=0.8, ns_steps=5,
                             weight_decay=0.03, impl=impl)
        else:
            optimizer = MuonAdamW([{
                "params": params, "kind": "adamw", "lr": 0.012,
                "betas": (0.9, 0.95), "eps": 1e-8, "weight_decay": 0.03,
                "impl": impl,
            }])
        for step_grads in grad_steps:
            for param, grad in zip(params, step_grads):
                param.grad = grad.clone()
            optimizer.step()
        return torch.stack([p.detach() for p in params])

    return Case(
        ref=lambda p, gs: run(p, gs, "loop"),
        fast=lambda p, gs: run(p, gs, "batched" if kind == "muon" else "foreach"),
        inputs=[initial, gradients], grads=False,
    )


@pair("opt.muon.batched", tol=5e-3, grad_tol=5e-3)
def _muon_batched_case(device):
    return _optimizer_updates_case(device, "muon")


@pair("opt.adamw.foreach", tol=5e-4, grad_tol=5e-4)
def _adamw_foreach_case(device):
    return _optimizer_updates_case(device, "adamw")


def _synthetic_loader(device, prefetch):
    """A real Loader with a tiny stand-in tokenizer; synthetic batches need no tokenizer operations."""
    class StubTokenizer:
        def __init__(self, _path=None):
            self.vocab_size = 131072

    with patch("dataio.loader.BrahmicTokenizer", StubTokenizer):
        return Loader(source="synthetic", batch_size=3, block_size=7, device=device,
                      vocab_size=131072, seed=223, prefetch=prefetch)


@pair("data.prefetch", tol=1e-7, grad_tol=1e-7)
def _data_prefetch_case(device):
    def batches(prefetch):
        loader = _synthetic_loader(device, prefetch)
        result = []
        for _ in range(4):
            result.extend(loader.next_batch())
            if prefetch:
                loader.prefetch()
        return tuple(result)

    return Case(ref=lambda: batches(False), fast=lambda: batches(True), inputs=[], grads=False)


@pytest.mark.parametrize("embedding", ["table", "ke1"])
@pytest.mark.parametrize("muon_impl", ["loop", "batched"])
def test_optimizer_ownership_and_norm_gains(embedding, muon_impl):
    # Small vocabulary here is a unit fixture, never a performance configuration.
    cfg = ModelConfig(vocab_size=16, block_size=4, n_layer=1, n_head=2, n_embd=8,
                      embedding=embedding, ffn="moe",
                      moe=dict(num_experts=2, top_k=1, num_shared=1))
    from models.ke1 import token_bytes_random
    model = GPT(cfg, token_bytes_random(16) if embedding == "ke1" else None)
    opt = build_optimizer(model, dict(name="muon", muon_impl=muon_impl,
                                      lr=0.001, muon_lr=0.02, weight_decay=0.01))
    optimizers = dict(opt.named)
    assert isinstance(optimizers["opt.muon"], Muon)
    assert optimizers["opt.muon"].param_groups[0]["impl"] == muon_impl
    assert isinstance(optimizers["opt.adamw"], torch.optim.AdamW)
    assert optimizers["opt.adamw"].defaults["betas"] == (0.9, 0.95)
    assert optimizers["opt.adamw"].defaults["fused"] == next(model.parameters()).is_cuda
    groups = {name: {id(p) for g in o.param_groups for p in g["params"]} for name, o in opt.named}
    muon, adamw = groups["opt.muon"], groups["opt.adamw"]
    assert not muon & adamw
    assert muon | adamw == {id(p) for p in model.parameters() if p.requires_grad}
    for name, p in model.named_parameters():
        expected = muon if p.ndim == 2 else adamw
        assert id(p) in expected, name
    assert id(model.head.weight) in muon
    norms = [m for m in model.modules() if isinstance(m, torch.nn.LayerNorm)]
    assert norms and all(m.weight.requires_grad and id(m.weight) in adamw for m in norms)
    adamw_optimizer = optimizers["opt.adamw"]
    assert all(group["weight_decay"] == 0.01 for group in adamw_optimizer.param_groups)
    model(torch.tensor([[1, 2, 3, 4]]), torch.tensor([[2, 3, 4, 5]]))[1].backward()
    assert all(m.weight.grad is not None for m in norms)
    opt.step()
    assert all(torch.isfinite(p).all() for p in model.parameters())


def test_pure_adamw_owns_every_parameter_and_uses_expected_settings():
    cfg = ModelConfig(vocab_size=16, block_size=4, n_layer=1, n_head=2, n_embd=8)
    model = GPT(cfg)
    opt = build_optimizer(model, dict(name="adamw", lr=0.001, weight_decay=0.1))
    assert len(opt.named) == 1
    name, adamw = opt.named[0]
    assert name == "opt.adamw"
    assert isinstance(adamw, torch.optim.AdamW)
    assert adamw.defaults["betas"] == (0.9, 0.95)
    assert adamw.defaults["fused"] == next(model.parameters()).is_cuda
    assigned = {id(p) for group in adamw.param_groups for p in group["params"]}
    assert assigned == {id(p) for p in model.parameters() if p.requires_grad}
    for group in adamw.param_groups:
        has_bias_or_gain = any(p.ndim < 2 for p in group["params"])
        assert group["weight_decay"] == (0.0 if has_bias_or_gain else 0.1)


def test_muon_update_and_missing_gradient_skip():
    p = torch.nn.Parameter(torch.tensor([[2.0]]))
    opt = Muon([p], lr=0.1, momentum=0.9, ns_steps=0, weight_decay=0.1)
    p.grad = torch.tensor([[3.0]])
    opt.step()
    # NS with zero iterations returns the normalized positive scalar update (+1).
    assert torch.allclose(p, torch.tensor([[1.88]]), atol=1e-6)
    old_param = p.detach().clone()
    old_momentum = opt.state[p]["buf"].clone()
    p.grad = None
    opt.step()
    assert torch.equal(p, old_param)
    assert torch.equal(opt.state[p]["buf"], old_momentum)

    adamw_p = torch.nn.Parameter(torch.tensor([[2.0]]))
    adamw = torch.optim.AdamW([adamw_p], lr=0.1, weight_decay=0.1)
    adamw_p.grad = torch.ones_like(adamw_p)
    adamw.step()
    after_used_step = adamw_p.detach().clone()
    adamw_p.grad = None
    adamw.step()
    assert torch.equal(adamw_p, after_used_step)


def _reference_muon_step(param, grad, momentum_buffer, lr, momentum, weight_decay, ns_steps=5):
    """Independent small-tensor Muon calculation, including the production bf16 NS path on CPU."""
    if momentum_buffer is None:
        momentum_buffer = torch.zeros_like(grad)
    momentum_buffer = momentum_buffer.clone().lerp(grad, 1 - momentum)
    nesterov_grad = grad.lerp(momentum_buffer, momentum)

    # Match only the documented compute precision; implement the NS iteration here rather than
    # calling zeropower_via_newtonschulz5 so this can detect mistakes in that implementation.
    x = nesterov_grad.to(torch.bfloat16)
    transposed = x.shape[0] > x.shape[1]
    if transposed:
        x = x.T
    x = x / (x.norm() + 1e-7)
    a, b, c = 3.4445, -4.7750, 2.0315
    for _ in range(ns_steps):
        gram = x @ x.T
        x = a * x + (b * gram + c * (gram @ gram)) @ x
    if transposed:
        x = x.T

    scale = max(1.0, param.shape[0] / param.shape[1]) ** 0.5
    expected = param * (1 - lr * weight_decay)
    expected = expected - x.to(param.dtype) * (lr * scale)
    return expected, momentum_buffer


@pytest.mark.parametrize("shape", [(2, 3), (3, 2)])
def test_muon_five_step_update_matches_independent_reference(shape):
    lr, momentum, weight_decay = 0.03, 0.8, 0.04
    initial = torch.arange(1, shape[0] * shape[1] + 1, dtype=torch.float32).reshape(shape) / 3
    param = torch.nn.Parameter(initial.clone())
    opt = Muon([param], lr=lr, momentum=momentum, ns_steps=5, weight_decay=weight_decay)
    expected = initial.clone()
    ref_buffer = None

    for step in range(3):
        grad = torch.arange(1, param.numel() + 1, dtype=param.dtype).reshape(shape)
        grad = grad * (0.07 * (step + 1)) - 0.2
        expected, ref_buffer = _reference_muon_step(
            expected, grad, ref_buffer, lr, momentum, weight_decay, ns_steps=5)
        param.grad = grad.clone()
        opt.step()
        torch.testing.assert_close(param, expected, rtol=0, atol=1e-6)
        torch.testing.assert_close(opt.state[param]["buf"], ref_buffer, rtol=0, atol=1e-7)


@pytest.mark.parametrize("shape", [(4, 3), (3, 4), (3, 3)])
def test_batched_newton_schulz_matches_per_matrix_reference(shape):
    batch = torch.linspace(-0.8, 1.1, 5 * shape[0] * shape[1]).reshape(5, *shape)
    expected = torch.stack([zeropower_via_newtonschulz5(g, steps=5) for g in batch])
    actual = zeropower_via_newtonschulz5_batched(batch, steps=5)
    assert actual.shape == batch.shape
    torch.testing.assert_close(actual, expected, rtol=2e-3, atol=2e-3)


def test_optimizer_flops_counts_newton_schulz_for_muon_matrices_only():
    wide = torch.nn.Parameter(torch.zeros(2, 3))
    tall = torch.nn.Parameter(torch.zeros(3, 2))
    adamw_param = torch.nn.Parameter(torch.zeros(5, 5))
    combined_adamw_param = torch.nn.Parameter(torch.zeros(7, 7))
    optimizers = Optimizers([
        ("opt.muon", Muon([wide, tall], ns_steps=3)),
        ("opt.adamw", torch.optim.AdamW([adamw_param])),
        ("opt.polar_muon_adamw", MuonAdamW([
            {"params": [combined_adamw_param], "kind": "adamw", "lr": 0.001},
            {"params": [torch.nn.Parameter(torch.zeros(2, 3))], "kind": "muon", "lr": 0.001,
             "ns_steps": 2},
        ])),
    ])
    # Each 2x3 / 3x2 NS step is 4*m^2*n + 2*m^3 = 64 FLOPs.
    assert optimizers.flops() == 3 * 64 * 2 + 2 * 64


@pytest.mark.parametrize("shape", [(4, 3), (3, 4)])
def test_batched_muon_matches_loop_with_momentum_decay_and_missing_grad(shape):
    torch.manual_seed(41)
    initial = [torch.randn(shape), torch.randn(shape), torch.randn(shape)]
    loop_params = [torch.nn.Parameter(p.clone()) for p in initial]
    batch_params = [torch.nn.Parameter(p.clone()) for p in initial]
    kwargs = dict(lr=0.025, momentum=0.8, ns_steps=5, weight_decay=0.03)
    loop = Muon(loop_params, impl="loop", **kwargs)
    batched = Muon(batch_params, impl="batched", **kwargs)

    for step in range(3):
        for i, (lp, bp) in enumerate(zip(loop_params, batch_params)):
            if step == 1 and i == 1:
                lp.grad = bp.grad = None
                continue
            grad = torch.linspace(-0.3, 0.4, lp.numel()).reshape_as(lp) * (step + i + 1)
            lp.grad, bp.grad = grad.clone(), grad.clone()
        loop.step()
        batched.step()
        for lp, bp in zip(loop_params, batch_params):
            torch.testing.assert_close(bp, lp, rtol=2e-3, atol=2e-3)
            if "buf" in loop.state.get(lp, {}):
                torch.testing.assert_close(batched.state[bp]["buf"], loop.state[lp]["buf"], rtol=0, atol=0)


@pytest.mark.skipif(
    not torch.cuda.is_available() or not torch.cuda.is_bf16_supported(),
    reason="CUDA bf16 comparison is intended for the GPU correctness job",
)
@pytest.mark.parametrize("shape", [(4, 3), (3, 4), (4, 4)])
def test_batched_muon_matches_loop_on_cuda_bf16(shape):
    # Batched GEMMs change bf16 accumulation order. Keep this device-specific tolerance
    # explicit and report measured errors if the GPU correctness job exceeds it.
    torch.manual_seed(41)
    loop_p = torch.nn.Parameter(torch.randn(shape, device="cuda", dtype=torch.bfloat16))
    batch_p = torch.nn.Parameter(loop_p.detach().clone())
    kwargs = dict(lr=0.01, momentum=0.8, ns_steps=5, weight_decay=0.01)
    loop = Muon([loop_p], impl="loop", **kwargs)
    batched = Muon([batch_p], impl="batched", **kwargs)
    for step in range(2):
        grad = torch.randn(shape, device="cuda", dtype=torch.bfloat16) * (step + 1)
        loop_p.grad = grad.clone()
        batch_p.grad = grad.clone()
        loop.step()
        batched.step()
    max_abs_error = (batch_p.float() - loop_p.float()).abs().max().item()
    torch.testing.assert_close(
        batch_p, loop_p, rtol=0.04, atol=0.02,
        msg=f"CUDA bf16 Muon loop/batched exceeded tolerance; max_abs_error={max_abs_error:.6g}",
    )


def test_build_optimizer_selects_batched_muon_from_config():
    cfg = ModelConfig(vocab_size=16, block_size=4, n_layer=1, n_head=2, n_embd=8)
    model = GPT(cfg)
    opt = build_optimizer(model, dict(name="muon", muon_impl="batched", lr=0.001,
                                      muon_lr=0.02, weight_decay=0.0))
    assert dict(opt.named)["opt.muon"].param_groups[0]["impl"] == "batched"


def test_pure_adamw_two_steps_match_independent_reference():
    class TinyParams(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.matrix = torch.nn.Parameter(torch.tensor([[1.5, -0.75], [0.25, 2.0]]))
            self.bias = torch.nn.Parameter(torch.tensor([0.5, -1.0]))

    model = TinyParams()
    opt = build_optimizer(model, dict(name="adamw", lr=0.02, weight_decay=0.1))
    adamw = dict(opt.named)["opt.adamw"]
    params = {"matrix": model.matrix, "bias": model.bias}
    expected = {name: p.detach().clone() for name, p in params.items()}
    moments = {name: (torch.zeros_like(p), torch.zeros_like(p)) for name, p in params.items()}
    decay = {"matrix": 0.1, "bias": 0.0}
    beta1, beta2, eps, lr = 0.9, 0.95, adamw.defaults["eps"], 0.02

    for step in range(1, 3):
        grads = {
            "matrix": torch.tensor([[0.2, -0.1], [0.3, 0.4]]) * step,
            "bias": torch.tensor([-0.25, 0.15]) * step,
        }
        for name, param in params.items():
            param.grad = grads[name].clone()
            m, v = moments[name]
            m.mul_(beta1).add_(grads[name], alpha=1 - beta1)
            v.mul_(beta2).addcmul_(grads[name], grads[name], value=1 - beta2)
            m_hat = m / (1 - beta1 ** step)
            v_hat = v / (1 - beta2 ** step)
            expected[name].mul_(1 - lr * decay[name])
            expected[name].addcdiv_(m_hat, v_hat.sqrt().add(eps), value=-lr)
        opt.step()
        for name, param in params.items():
            torch.testing.assert_close(param, expected[name], rtol=1e-6, atol=1e-7)


def _reference_polar_muon_step(param, grad, momentum_buffer, second_buffer, lr, weight_decay):
    """Small CPU reference for Polar Express Muon; does not call production helpers."""
    momentum = 0.95
    if momentum_buffer is None:
        momentum_buffer = torch.zeros_like(grad)
        rows, cols = param.shape
        second_buffer = torch.zeros((rows, 1) if rows >= cols else (1, cols))
    momentum_buffer = momentum_buffer.clone().lerp(grad, 1 - momentum)
    x = grad.lerp(momentum_buffer, momentum).float()
    rows, cols = x.shape
    target = x.norm() / rows ** 0.5
    x = x * (target / x.norm(dim=-1, keepdim=True).clamp_min(1e-6))
    x = x / (x.norm() * 1.01 + 1e-6)
    coeffs = (
        (8.156554524902461, -22.48329292557795, 15.878769915207462),
        (4.042929935166739, -2.808917465908714, 0.5000178451051316),
        (3.8916678022926607, -2.772484153217685, 0.5060648178503393),
        (3.285753657755655, -2.3681294933425376, 0.46449024233003106),
        (2.3465413258596377, -1.7097828382687081, 0.42323551169305323),
    )
    if rows > cols:
        for a, b, c in coeffs:
            gram = x.T @ x
            x = a * x + x @ (b * gram + c * (gram @ gram))
    else:
        for a, b, c in coeffs:
            gram = x @ x.T
            x = a * x + (b * gram + c * (gram @ gram)) @ x
    x = x * (min(rows, cols) ** 0.5 / x.norm().clamp_min(1e-6))
    red_dim = -1 if rows >= cols else -2
    variance = x.square().mean(dim=red_dim, keepdim=True)
    second_buffer = second_buffer.clone().lerp(variance, 1 - 0.95)
    step_size = second_buffer.clamp_min(1e-10).rsqrt()
    reduction_size = x.size(red_dim)
    norm_before = (variance.sum() * reduction_size).sqrt()
    norm_after = ((variance * reduction_size) * step_size.square()).sum().sqrt()
    x = x * step_size * (norm_before / norm_after.clamp_min(1e-10))
    lr *= max(1.0, rows / cols) ** 0.5
    expected = param - lr * x - lr * weight_decay * param * (x * param >= 0)
    return expected, momentum_buffer, second_buffer


def test_polar_muon_adamw_is_one_optimizer_and_matches_reference():
    class TinyBlock(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.linear = torch.nn.Linear(3, 2)

    class TinyModel(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.embedding = torch.nn.Embedding(4, 3)
            self.blocks = torch.nn.ModuleList([TinyBlock()])
            self.norm = torch.nn.LayerNorm(2)
            self.head = torch.nn.Linear(2, 4, bias=False)

    model = TinyModel()
    lr, muon_lr, weight_decay = 0.01, 0.02, 0.03
    opt = build_optimizer(model, dict(name="polar_muon_adamw", lr=lr, muon_lr=muon_lr,
                                      weight_decay=weight_decay))
    assert len(opt.named) == 1
    name, combined = opt.named[0]
    assert name == "opt.polar_muon_adamw"
    assert isinstance(combined, MuonAdamW)
    muon_group = next(group for group in combined.param_groups if group["kind"] == "muon")
    muon_ids = {id(p) for p in muon_group["params"]}
    expected_muon = {id(p) for p in model.parameters() if p.ndim == 2}
    assert muon_ids == expected_muon
    assert id(model.embedding.weight) in muon_ids
    assert id(model.head.weight) in muon_ids
    assert muon_group["weight_decay"] == 0.0
    assert id(model.norm.weight) not in muon_ids

    torch.manual_seed(31)
    refs = {}
    for i, param in enumerate(model.parameters()):
        grad = torch.linspace(-0.2, 0.3, param.numel()).reshape_as(param) + i * 0.01
        param.grad = grad.clone()
        if id(param) in muon_ids:
            refs[id(param)], ref_momentum, ref_second = _reference_polar_muon_step(
                param.detach().clone(), grad, None, None,
                muon_lr, 0.0)
        else:
            decay = weight_decay  # G5 #913: configured wd for all AdamW params (0D/1D)
            ref_param = torch.nn.Parameter(param.detach().clone())
            ref_opt = torch.optim.AdamW([ref_param], lr=lr, betas=(0.9, 0.95),
                                        weight_decay=decay, foreach=False, fused=False)
            ref_param.grad = grad.clone()
            ref_opt.step()
            refs[id(param)] = ref_param.detach().clone()

    opt.step()
    for param in model.parameters():
        torch.testing.assert_close(param, refs[id(param)], rtol=2e-5, atol=2e-6)


@pytest.mark.parametrize("shape", [(2, 3), (3, 2)])
def test_polar_muon_rectangular_scaling_matches_reference(shape):
    p = torch.nn.Parameter(torch.arange(1, shape[0] * shape[1] + 1, dtype=torch.float32).reshape(shape) / 5)
    grad = torch.linspace(-0.3, 0.4, p.numel()).reshape(shape)
    lr, weight_decay = 0.015, 0.02
    expected, _, _ = _reference_polar_muon_step(
        p.detach().clone(), grad, None, None, lr, weight_decay)
    opt = MuonAdamW([{
        "params": [p], "kind": "muon", "lr": lr, "momentum": 0.95,
        "beta2": 0.95, "ns_steps": 5, "weight_decay": weight_decay,
    }])
    p.grad = grad.clone()
    opt.step()
    torch.testing.assert_close(p, expected, rtol=2e-5, atol=2e-6)


def _polar_muon_loop_and_batched(initial, weight_decay, device="cpu"):
    """Two MuonAdamW optimizers on copies of the same parameters: muon impl loop and batched."""
    out = []
    for impl in ("loop", "batched"):
        params = [torch.nn.Parameter(p.clone().to(device)) for p in initial]
        opt = MuonAdamW([{
            "params": params, "kind": "muon", "lr": 0.02, "momentum": 0.95, "beta2": 0.95,
            "ns_steps": 5, "weight_decay": weight_decay, "impl": impl,
        }])
        out.append((params, opt))
    return out


@pytest.mark.parametrize("weight_decay", [0.0, 0.03])
@pytest.mark.parametrize("shape", [(6, 4), (4, 6), (5, 5)])
def test_batched_polar_muon_matches_loop_with_missing_grad(shape, weight_decay):
    # The batched step fuses each Polar Express iteration into baddbmm and skips zero weight decay:
    # parameters and both state buffers must still follow the per-matrix loop, a skipped grad included.
    torch.manual_seed(43)
    initial = [torch.randn(shape) for _ in range(3)]
    (loop_params, loop), (batch_params, batched) = _polar_muon_loop_and_batched(initial, weight_decay)
    for step in range(3):
        for i, (lp, bp) in enumerate(zip(loop_params, batch_params)):
            if step == 1 and i == 1:
                lp.grad = bp.grad = None
                continue
            grad = torch.randn(shape) * (step + i + 1)
            lp.grad, bp.grad = grad.clone(), grad.clone()
        loop.step()
        batched.step()
        for lp, bp in zip(loop_params, batch_params):
            torch.testing.assert_close(bp, lp, rtol=1e-5, atol=1e-6)
            for key in ("momentum_buffer", "second_momentum_buffer"):
                torch.testing.assert_close(batched.state[bp][key], loop.state[lp][key], rtol=1e-5, atol=1e-6)


@pytest.mark.skipif(
    not torch.cuda.is_available() or not torch.cuda.is_bf16_supported(),
    reason="CUDA bf16 comparison is intended for the GPU correctness job",
)
@pytest.mark.parametrize("shape", [(64, 32), (32, 64), (48, 48)])
def test_batched_polar_muon_matches_loop_on_cuda_bf16(shape):
    # The Polar Express iterations run in bf16 on CUDA, so neither impl matches exact math: the loop is
    # 3-5% off an fp32 run and baddbmm (one rounding instead of one per op) about 1-2%. Comparing the two
    # with each other measures the loop's error, so each is compared with the same steps in fp32 on CPU:
    # the batched update must be no further from it than the loop's.
    torch.manual_seed(43)
    initial = [torch.randn(shape) for _ in range(3)]
    grads = [[torch.randn(shape) * (step + 1) for _ in initial] for step in range(2)]
    (loop_params, loop), (batch_params, batched) = _polar_muon_loop_and_batched(initial, 0.0, "cuda")
    ref_params, ref = _polar_muon_loop_and_batched(initial, 0.0, "cpu")[0]
    for step_grads in grads:
        for lp, bp, rp, grad in zip(loop_params, batch_params, ref_params, step_grads):
            lp.grad, bp.grad, rp.grad = grad.cuda(), grad.cuda(), grad.clone()
        loop.step()
        batched.step()
        ref.step()
    for lp, bp, rp, p0 in zip(loop_params, batch_params, ref_params, initial):
        d_ref = rp.detach() - p0
        err_loop = ((lp.detach().cpu() - p0 - d_ref).norm() / d_ref.norm()).item()
        err_batch = ((bp.detach().cpu() - p0 - d_ref).norm() / d_ref.norm()).item()
        assert err_batch <= 1.1 * err_loop + 1e-3, (
            f"CUDA bf16 polar Muon: batched update is {err_batch:.4f} off fp32, loop {err_loop:.4f} (relative norm)")


def test_hybrid_optimizer_state_dict_resumes_identically():
    cfg = ModelConfig(vocab_size=16, block_size=4, n_layer=1, n_head=2, n_embd=8,
                      ffn="moe", moe=dict(num_experts=2, top_k=1, num_shared=1))
    model = GPT(cfg)
    optim = build_optimizer(model, dict(name="muon", lr=0.001, muon_lr=0.02, weight_decay=0.01))

    def set_grads(module, multiplier):
        for i, param in enumerate(module.parameters()):
            param.grad = torch.full_like(param, multiplier * (i + 1) / 100)

    set_grads(model, 1.0)
    optim.step()
    saved_optimizer_state = copy.deepcopy(optim.state_dict())
    resumed_model = GPT(cfg)
    resumed_model.load_state_dict(model.state_dict())
    resumed_optim = build_optimizer(
        resumed_model, dict(name="muon", lr=0.001, muon_lr=0.02, weight_decay=0.01))
    resumed_optim.load_state_dict(saved_optimizer_state)

    set_grads(model, 2.0)
    set_grads(resumed_model, 2.0)
    optim.step()
    resumed_optim.step()
    for live, resumed in zip(model.parameters(), resumed_model.parameters()):
        torch.testing.assert_close(resumed, live, rtol=0, atol=1e-7)


@pytest.mark.skipif(not torch.cuda.is_available(), reason="GradScaler overflow behavior requires CUDA")
def test_grad_scaler_skips_both_hybrid_optimizers_on_overflow():
    muon_param = torch.nn.Parameter(torch.tensor([[1.0, 2.0], [3.0, 4.0]], device="cuda"))
    adamw_param = torch.nn.Parameter(torch.tensor([2.0, -1.0], device="cuda"))
    optim = Optimizers([
        ("opt.muon", Muon([muon_param], lr=0.1, weight_decay=0.1)),
        ("opt.adamw", torch.optim.AdamW([adamw_param], lr=0.1, weight_decay=0.1, fused=True)),
    ])
    scaler = torch.amp.GradScaler("cuda", init_scale=8.0)
    before = (muon_param.detach().clone(), adamw_param.detach().clone())
    scaler.scale(muon_param.sum() + adamw_param.sum()).backward()
    muon_param.grad[0, 0] = torch.inf
    adamw_param.grad[0] = torch.inf

    optim.unscale(scaler)
    optim.step(scaler)
    scaler.update()

    torch.testing.assert_close(muon_param, before[0], rtol=0, atol=0)
    torch.testing.assert_close(adamw_param, before[1], rtol=0, atol=0)
    assert scaler.get_scale() < 8.0


def test_cosine_learning_rate_schedule():
    p = torch.nn.Parameter(torch.ones(()))
    optimizers = Optimizers([("opt", torch.optim.SGD([p], lr=0.2))])
    optimizers.set_lr(0, 5, schedule="cosine", warmup_steps=2, min_lr_ratio=0.1)
    assert optimizers.named[0][1].param_groups[0]["lr"] == pytest.approx(0.1)
    optimizers.set_lr(1, 5, schedule="cosine", warmup_steps=2, min_lr_ratio=0.1)
    assert optimizers.named[0][1].param_groups[0]["lr"] == pytest.approx(0.2)
    optimizers.set_lr(4, 5, schedule="cosine", warmup_steps=2, min_lr_ratio=0.1)
    assert optimizers.named[0][1].param_groups[0]["lr"] == pytest.approx(0.02)


# ---- @pair correctness checks --------------------------------------------------
# Cases the pairs above do not cover, so the names differ (a pair name is registered once).

@pair("opt.muon.batched.missing_grad", tol=2e-3, grad_tol=5e-5)
def _(device):
    # Keep loop as the reference; batched is fast.  Same 3 params, 3 steps, missing grad
    # on step 1 param 1 - matches the existing non-pair test so we can cross-check.
    torch.manual_seed(42)
    shape = (4, 3)
    initial = [torch.randn(shape), torch.randn(shape), torch.randn(shape)]
    step_grads = [
        [torch.linspace(-0.3, 0.4, shape[0] * shape[1]).reshape(shape) * (s + i + 1)
         for i in range(3)]
        for s in range(3)
    ]
    kwargs = dict(lr=0.025, momentum=0.8, ns_steps=5, weight_decay=0.03)

    def _run(impl, *init):
        # CPU-only: NS uses bf16 internally on CUDA (bmm vs mm accumulation differs
        # ~4% on a datacenter GPU), already covered by test_batched_muon_matches_loop_on_cuda_bf16.
        # This pair tests fp32 math correctness of batched vs loop.
        params = [nn.Parameter(p.float().cpu().clone()) for p in init]
        opt = Muon(params, impl=impl, **kwargs)
        for s in range(3):
            for i, p in enumerate(params):
                p.grad = None if (s == 1 and i == 1) else step_grads[s][i].float().to(p.device).clone()
            opt.step()
        return torch.stack([p.detach() for p in params])

    return Case(
        ref=lambda *inputs: _run("loop", *inputs),
        fast=lambda *inputs: _run("batched", *inputs),
        inputs=initial,
        grads=False,
    )


@pair("opt.adamw.foreach.groups", tol=1e-6, grad_tol=5e-5)
def _(device):
    # Two 2D params share one _foreach bucket (same step count); one 1D param runs alone.
    # Loop is the reference; foreach is fast.
    torch.manual_seed(42)
    initial = [torch.randn(3, 4), torch.randn(2, 3), torch.randn(5)]
    adamw_kw = dict(lr=0.001, betas=(0.9, 0.95), eps=1e-8)

    def _grads(step):
        return [
            torch.linspace(-0.1, 0.1, 12).reshape(3, 4) * (step + 1) * 0.1,
            torch.linspace(0.05, 0.15, 6).reshape(2, 3) * (step + 2) * 0.1,
            torch.ones(5) * (step + 3) * 0.01,
        ]

    def _run(impl, *init):
        params = [nn.Parameter(p.float().clone()) for p in init]
        groups = [
            {"params": [params[0], params[1]], "kind": "adamw", "weight_decay": 0.01,
             "impl": impl, **adamw_kw},
            {"params": [params[2]], "kind": "adamw", "weight_decay": 0.0,
             "impl": impl, **adamw_kw},
        ]
        opt = MuonAdamW(groups)
        for step in range(3):
            for p, g in zip(params, _grads(step)):
                p.grad = g.float().to(p.device).clone()
            opt.step()
        return torch.cat([p.detach().flatten() for p in params])

    return Case(
        ref=lambda *inputs: _run("loop", *inputs),
        fast=lambda *inputs: _run("foreach", *inputs),
        inputs=initial,
        grads=False,
    )


@pair("data.prefetch.first", tol=0.0, grad_tol=5e-5)
def _(device):
    # prefetch=True pre-samples the next batch while the GPU is busy; both paths must yield
    # identical token IDs because they advance the RNG in the same order.
    batch_size, block_size, n_steps, seed = 2, 8, 4, 17
    tokenizer_path = os.environ.get("BRAHMIC_TOKENIZER_PATH")

    def _run(prefetch, _dummy):
        loader = Loader("synthetic", batch_size, block_size, "cpu", seed=seed,
                        prefetch=prefetch, tokenizer_path=tokenizer_path)
        chunks = []
        for _ in range(n_steps):
            if prefetch:
                loader.prefetch()
            x, y = loader.next_batch()
            chunks.append(x.float())
            chunks.append(y.float())
        return torch.cat([c.flatten() for c in chunks])

    return Case(
        ref=lambda d: _run(False, d),
        fast=lambda d: _run(True, d),
        inputs=[torch.zeros(1)],
        grads=False,
    )


# After the last @pair: pairs_in() lists the pairs registered so far.
@pytest.mark.parametrize("name", pairs_in(__name__))
def test_pair(name, device):
    errors = check(PAIRS[name], device)
    assert any(key.startswith("out[") for key in errors)
    if name == "optim.muon_ns.batched":
        assert any(key.startswith("grad_in[") for key in errors)


# ---- fixtures and integration tests --------------------------------------------

@pytest.fixture(scope="module")
def tokenizer():
    return BrahmicTokenizer(os.environ.get("BRAHMIC_TOKENIZER_PATH"))


class _TinyKeModel(nn.Module):
    def __init__(self, token_bytes):
        super().__init__()
        self.embedding = KroneckerEmbedding(token_bytes, d_model=8)
        self.blocks = nn.ModuleList([nn.Linear(8, 8, bias=False)])
        self.norm = nn.LayerNorm(8)
        self.head = nn.Linear(8, 1)

    def forward(self, token_ids):
        x = self.embedding(token_ids)
        x = torch.tanh(self.blocks[0](x))
        return self.head(self.norm(x))


def test_real_tokenizer_ke_model_takes_optimizer_step(tokenizer):
    token_ids = tokenizer.encode("\u092d\u093e\u0930\u0924 \u090f\u0915 \u0926\u0947\u0936 \u0939\u0948")
    assert token_ids == [66526, 2420, 13092, 732]
    model = _TinyKeModel(tokenizer.token_bytes())
    opt = build_optimizer(model, {
        "name": "muon", "lr": 0.001, "muon_lr": 0.02, "weight_decay": 0.01,
    })
    optimizers = dict(opt.named)
    assert isinstance(optimizers["opt.muon"], Muon)
    assert isinstance(optimizers["opt.adamw"], torch.optim.AdamW)
    ids = torch.tensor([token_ids], dtype=torch.long)
    before = model.embedding.proj.weight.detach().clone()
    loss = model(ids).square().mean()
    loss.backward()
    opt.step()
    assert torch.isfinite(loss)
    assert model.embedding.proj.weight.grad is not None
    assert not torch.equal(model.embedding.proj.weight, before)
    assert all(torch.isfinite(parameter).all() for parameter in model.parameters())


# ---- default Polar Muon checkpoint contract (CPU, no tokenizer or training run) ----

def _polar_checkpoint_config():
    from pathlib import Path
    from models.config import load_config

    ocfg = copy.deepcopy(load_config(Path(__file__).resolve().parents[1] / "configs/base.yaml")["optim"])
    assert ocfg["name"] == "polar_muon_adamw", "The default must not silently become plain AdamW"
    return ocfg


def _polar_checkpoint_model():
    # Real model parameters include rectangular attention/FFN/router matrices,
    # embedding/head parameters, norm gains and biases. No tokenizer is loaded.
    return GPT(ModelConfig(
        vocab_size=17, block_size=4, n_layer=1, n_head=2, n_embd=8,
        ffn="moe", moe=dict(num_experts=2, top_k=1, num_shared=1),
    )).cpu()


def _polar_checkpoint_grads(model, step):
    # Local generator: construction/reconstruction must not affect continuation.
    generator = torch.Generator(device="cpu").manual_seed(813 + step)
    for index, param in enumerate(model.parameters()):
        if step >= 2 and (index + step) % 5 == 0:
            param.grad = None
        elif step >= 2 and (index + step) % 7 == 0:
            param.grad = torch.zeros_like(param)
        else:
            param.grad = torch.randn(param.shape, generator=generator, dtype=param.dtype) * .03


def _assert_optimizer_checkpoint_equal(actual, expected):
    if isinstance(expected, torch.Tensor):
        assert isinstance(actual, torch.Tensor)
        assert actual.dtype == expected.dtype
        assert actual.device == expected.device
        torch.testing.assert_close(actual, expected, rtol=0, atol=0)
    elif isinstance(expected, dict):
        assert actual.keys() == expected.keys()
        for key in expected:
            _assert_optimizer_checkpoint_equal(actual[key], expected[key])
    elif isinstance(expected, (list, tuple)):
        assert type(actual) is type(expected)
        assert len(actual) == len(expected)
        for got, want in zip(actual, expected):
            _assert_optimizer_checkpoint_equal(got, want)
    else:
        assert actual == expected


def test_polar_default_config_selects_muon_not_plain_adamw():
    ocfg = _polar_checkpoint_config()
    model = _polar_checkpoint_model()
    wrapped = build_optimizer(model, ocfg)
    assert len(wrapped.named) == 1
    region, combined = wrapped.named[0]
    assert region == "opt.polar_muon_adamw"
    assert isinstance(combined, MuonAdamW)
    assert not isinstance(combined, torch.optim.AdamW)
    assert {group["kind"] for group in combined.param_groups} == {"muon", "adamw"}
    assert all(group["impl"] == ocfg["muon_impl"] for group in combined.param_groups
               if group["kind"] == "muon")
    assert all(group["impl"] == ocfg["adamw_impl"] for group in combined.param_groups
               if group["kind"] == "adamw")
    owned = [id(p) for group in combined.param_groups for p in group["params"]]
    assert len(owned) == len(set(owned))
    assert set(owned) == {id(p) for p in model.parameters() if p.requires_grad}


@pytest.mark.parametrize("muon_impl,adamw_impl", [("batched", "foreach"), ("loop", "loop")])
def test_polar_checkpoint_restores_buffers_and_exact_continuation(tmp_path, muon_impl, adamw_impl):
    ocfg = _polar_checkpoint_config()
    ocfg.update(muon_impl=muon_impl, adamw_impl=adamw_impl)
    # Nontrivial schedule state must survive as part of the parameter groups.
    torch.manual_seed(812)
    live_model = _polar_checkpoint_model()
    live = build_optimizer(live_model, ocfg)
    for step in range(3):
        live.zero_grad()
        live.set_lr(step, 8, schedule="cosine", warmup_steps=1, min_lr_ratio=.2)
        _polar_checkpoint_grads(live_model, step)
        live.step()

    name, combined = live.named[0]
    muon_states, adamw_states = [], []
    for group in combined.param_groups:
        for param in group["params"]:
            state = combined.state[param]
            if group["kind"] == "muon":
                assert set(state) == {"momentum_buffer", "second_momentum_buffer"}
                assert state["momentum_buffer"].shape == param.shape
                rows, cols = param.shape
                expected = (rows, 1) if rows >= cols else (1, cols)
                assert state["second_momentum_buffer"].shape == expected
                assert torch.count_nonzero(state["momentum_buffer"]) > 0
                assert torch.count_nonzero(state["second_momentum_buffer"]) > 0
                muon_states.append(state)
            else:
                assert {"step", "exp_avg", "exp_avg_sq"} <= state.keys()
                assert state["step"] > 0
                assert torch.count_nonzero(state["exp_avg"]) > 0
                assert torch.count_nonzero(state["exp_avg_sq"]) > 0
                adamw_states.append(state)
    assert muon_states and adamw_states

    snapshot = copy.deepcopy({"model": live_model.state_dict(), "optimizer": live.state_dict()})
    path = tmp_path / "polar_optimizer.pt"
    torch.save(snapshot, path)
    restored = torch.load(path, map_location="cpu", weights_only=True)

    resumed_model = _polar_checkpoint_model()
    resumed_model.load_state_dict(restored["model"])
    resumed = build_optimizer(resumed_model, ocfg)
    resumed.load_state_dict(copy.deepcopy(restored["optimizer"]))
    assert isinstance(resumed.named[0][1], MuonAdamW)
    assert resumed.named[0][0] == name
    _assert_optimizer_checkpoint_equal(resumed.state_dict(), snapshot["optimizer"])
    _assert_optimizer_checkpoint_equal(resumed_model.state_dict(), snapshot["model"])

    # Loaded buffers must be independent of the uninterrupted optimizer's buffers.
    resumed_combined = resumed.named[0][1]
    for live_group, resumed_group in zip(combined.param_groups, resumed_combined.param_groups):
        for live_param, resumed_param in zip(live_group["params"], resumed_group["params"]):
            for key, value in combined.state[live_param].items():
                if isinstance(value, torch.Tensor):
                    assert value.data_ptr() != resumed_combined.state[resumed_param][key].data_ptr()

    for step in range(3, 7):
        for model, optimizer in ((live_model, live), (resumed_model, resumed)):
            optimizer.zero_grad()
            optimizer.set_lr(step, 8, schedule="cosine", warmup_steps=1, min_lr_ratio=.2)
            _polar_checkpoint_grads(model, step)
            optimizer.step()
        _assert_optimizer_checkpoint_equal(resumed_model.state_dict(), live_model.state_dict())
        _assert_optimizer_checkpoint_equal(resumed.state_dict(), live.state_dict())

    # Continuing live training must not mutate the checkpoint retained in memory.
    _assert_optimizer_checkpoint_equal(restored, snapshot)


def test_polar_checkpoint_rejects_plain_adamw_in_both_directions():
    model = _polar_checkpoint_model()
    ocfg = _polar_checkpoint_config()
    hybrid = build_optimizer(model, ocfg)
    plain = build_optimizer(model, {**ocfg, "name": "adamw"})
    hybrid_before = copy.deepcopy(hybrid.state_dict())
    plain_before = copy.deepcopy(plain.state_dict())
    with pytest.raises(ValueError, match="optimizer state names differ"):
        plain.load_state_dict(hybrid_before)
    with pytest.raises(ValueError, match="optimizer state names differ"):
        hybrid.load_state_dict(plain_before)
    _assert_optimizer_checkpoint_equal(hybrid.state_dict(), hybrid_before)
    _assert_optimizer_checkpoint_equal(plain.state_dict(), plain_before)


@pytest.mark.parametrize("mutation", ["missing", "unexpected", "renamed"])
def test_polar_checkpoint_rejects_wrong_optimizer_names(mutation):
    optimizer = build_optimizer(_polar_checkpoint_model(), _polar_checkpoint_config())
    original = copy.deepcopy(optimizer.state_dict())
    malformed = copy.deepcopy(original)
    if mutation == "missing":
        malformed.clear()
    elif mutation == "unexpected":
        malformed["opt.unexpected"] = copy.deepcopy(malformed["opt.polar_muon_adamw"])
    else:
        malformed["opt.adamw"] = malformed.pop("opt.polar_muon_adamw")
    with pytest.raises(ValueError, match="optimizer state names differ"):
        optimizer.load_state_dict(malformed)
    _assert_optimizer_checkpoint_equal(optimizer.state_dict(), original)


@pytest.mark.parametrize("name", ["muon", "polar_muon_adamw"])
@pytest.mark.parametrize("muon_impl", ["loop", "batched"])
def test_hybrid_shape_ownership_zero_muon_decay_and_frozen_parameters(name, muon_impl):
    class ShapeModel(nn.Module):
        def __init__(self):
            super().__init__()
            # Names intentionally do not follow blocks.*.weight conventions.
            self.projection = nn.Parameter(torch.randn(3, 2))
            self.router = nn.Linear(3, 2)
            self.embedding = nn.Embedding(5, 3)
            self.head = nn.Linear(3, 5, bias=False)
            self.head.weight = self.embedding.weight
            self.norm = nn.LayerNorm(3)
            self.scalar = nn.Parameter(torch.tensor(1.0))
            self.frozen_matrix = nn.Parameter(torch.randn(2, 2), requires_grad=False)
            self.frozen_gain = nn.Parameter(torch.ones(2), requires_grad=False)
            # 1D param: proves configured AdamW wd applies to non-matrix params.
            self.tensor = nn.Parameter(torch.randn(4))

    torch.manual_seed(917)
    model = ShapeModel()
    ocfg = dict(name=name, muon_impl=muon_impl, adamw_impl="foreach",
                lr=.001, muon_lr=.02, weight_decay=.17)
    optimizer = build_optimizer(model, ocfg)
    groups = [(group.get("kind", "muon" if region == "opt.muon" else "adamw"), group)
              for region, inner in optimizer.named for group in inner.param_groups]
    assigned = [id(p) for _, group in groups for p in group["params"]]
    assert len(assigned) == len(set(assigned))
    assert set(assigned) == {id(p) for p in model.parameters() if p.requires_grad}
    for kind, group in groups:
        for p in group["params"]:
            assert kind == ("muon" if p.ndim == 2 else "adamw")
            assert group["weight_decay"] == (0.0 if kind == "muon" else .17)
    assert assigned.count(id(model.embedding.weight)) == 1

    # A nonzero AdamW decay setting must not alter any Muon update or buffer.
    control = copy.deepcopy(model)
    no_decay = build_optimizer(control, {**ocfg, "weight_decay": 0.0})
    frozen_before = {n: p.detach().clone() for n, p in model.named_parameters() if not p.requires_grad}
    for step in range(3):
        for live, reference in zip(model.parameters(), control.parameters()):
            grad = torch.full_like(live, .01 * (step + 1)) if live.requires_grad else None
            live.grad = grad
            reference.grad = None if grad is None else grad.clone()
        optimizer.step()
        no_decay.step()
        for (n, live), reference in zip(model.named_parameters(), control.parameters()):
            if live.ndim == 2 or not live.requires_grad:
                torch.testing.assert_close(live, reference, rtol=0, atol=0)
            if n in frozen_before:
                torch.testing.assert_close(live, frozen_before[n], rtol=0, atol=0)
        for (_, inner), (_, ref_inner) in zip(optimizer.named, no_decay.named):
            for group, ref_group in zip(inner.param_groups, ref_inner.param_groups):
                if group.get("kind", "muon" if isinstance(inner, Muon) else "adamw") == "muon":
                    for p, ref_p in zip(group["params"], ref_group["params"]):
                        _assert_optimizer_checkpoint_equal(inner.state[p], ref_inner.state[ref_p])
    assert not torch.equal(model.tensor, control.tensor)


@pytest.mark.parametrize("muon_impl,adamw_impl", [("batched", "foreach"), ("loop", "loop")])
def test_polar_checkpoint_before_first_step_and_idle_parameters(tmp_path, muon_impl, adamw_impl):
    ocfg = {**_polar_checkpoint_config(), "muon_impl": muon_impl, "adamw_impl": adamw_impl}
    model = _polar_checkpoint_model()
    optimizer = build_optimizer(model, ocfg)
    path = tmp_path / "cold_optimizer.pt"
    torch.save(optimizer.state_dict(), path)
    resumed = build_optimizer(model, ocfg)
    resumed.load_state_dict(torch.load(path, weights_only=True))
    _assert_optimizer_checkpoint_equal(resumed.state_dict(), optimizer.state_dict())
    # None gradients neither create state nor apply an update, including idle experts.
    before = copy.deepcopy(model.state_dict())
    resumed.step()
    assert not resumed.named[0][1].state
    _assert_optimizer_checkpoint_equal(model.state_dict(), before)


class _MuonRestoreModel(nn.Module):
    """Two same-shaped matrices exercise a shared batched update after activation."""

    def __init__(self, shape, device):
        super().__init__()
        count = shape[0] * shape[1]
        self.active = nn.Parameter(torch.linspace(-.2, .3, count, device=device).reshape(shape))
        self.idle = nn.Parameter(torch.linspace(.1, .4, count, device=device).reshape(shape))
        self.gain = nn.Parameter(torch.ones(shape[1], device=device))


def _muon_restore_grads(model, step, activate_idle):
    for index, param in enumerate(model.parameters()):
        param.grad = (None if param is model.idle and not activate_idle
                      else torch.full_like(param, .01 * (step + 1) * (index + 1)))


@pytest.mark.parametrize("muon_impl", ["loop", "batched"])
@pytest.mark.parametrize("shape", [(3, 2), (2, 3)], ids=["tall", "wide"])
@pytest.mark.parametrize("state_kind", ["absent", "metadata_only", "momentum_only", "second_only"])
def test_polar_checkpoint_initializes_missing_muon_buffers_after_restore(
        tmp_path, device, muon_impl, shape, state_kind):
    """Restore keeps present buffers, lazily fills missing ones, and resumes exactly.

    In particular, a nonempty state dictionary must not suppress initialization
    of either missing buffer. The oracle explicitly supplies only absent keys;
    existing nonzero momentum/variance must never be silently reset.
    """
    config = dict(name="polar_muon_adamw", muon_impl=muon_impl, adamw_impl="loop",
                  lr=.001, muon_lr=.02, weight_decay=.1)
    live_model = _MuonRestoreModel(shape, device)
    live = build_optimizer(live_model, config)
    live_inner = live.named[0][1]
    for step in range(3):
        _muon_restore_grads(live_model, step, activate_idle=False)
        live.step()
    assert not live_inner.state.get(live_model.idle)

    second_shape = (shape[0], 1) if shape[0] >= shape[1] else (1, shape[1])
    if state_kind == "metadata_only":
        live_inner.state[live_model.idle] = {"restore_marker": 7}
    elif state_kind == "momentum_only":
        live_inner.state[live_model.idle] = {
            "momentum_buffer": torch.full_like(live_model.idle, .037)}
    elif state_kind == "second_only":
        live_inner.state[live_model.idle] = {
            "second_momentum_buffer": torch.full(
                second_shape, .05, device=device, dtype=live_model.idle.dtype)}

    snapshot = copy.deepcopy({"model": live_model.state_dict(), "optimizer": live.state_dict()})
    saved_active = copy.deepcopy(live_inner.state[live_model.active])
    saved_idle = copy.deepcopy(live_inner.state.get(live_model.idle, {}))
    checkpoint = tmp_path / "muon_partial_buffers.pt"
    torch.save(snapshot, checkpoint)
    loaded = torch.load(checkpoint, map_location=device, weights_only=True)

    resumed_model = _MuonRestoreModel(shape, device)
    resumed_model.load_state_dict(loaded["model"])
    resumed = build_optimizer(resumed_model, config)
    resumed.load_state_dict(copy.deepcopy(loaded["optimizer"]))
    resumed_inner = resumed.named[0][1]
    _assert_optimizer_checkpoint_equal(resumed.state_dict(), snapshot["optimizer"])
    _assert_optimizer_checkpoint_equal(resumed_inner.state[resumed_model.active], saved_active)
    _assert_optimizer_checkpoint_equal(
        resumed_inner.state.get(resumed_model.idle, {}), saved_idle)

    # Restoring must not alias live buffers, including pre-existing partial state.
    for live_param, resumed_param in ((live_model.active, resumed_model.active),
                                      (live_model.idle, resumed_model.idle)):
        for key, value in live_inner.state.get(live_param, {}).items():
            if isinstance(value, torch.Tensor):
                restored_buffer = resumed_inner.state[resumed_param][key]
                assert value.data_ptr() != restored_buffer.data_ptr()

    # Uninterrupted reference with explicit missing-key initialization.
    reference = live_inner.state[live_model.idle]
    reference.setdefault("momentum_buffer", torch.zeros_like(live_model.idle))
    reference.setdefault("second_momentum_buffer", torch.zeros(
        second_shape, device=device, dtype=live_model.idle.dtype))
    idle_before = resumed_model.idle.detach().clone()

    for step, activate in ((3, False), (4, True), (5, True)):
        for model, optimizer in ((live_model, live), (resumed_model, resumed)):
            _muon_restore_grads(model, step, activate_idle=activate)
            optimizer.step()
        _assert_optimizer_checkpoint_equal(resumed_model.state_dict(), live_model.state_dict())
        if not activate:
            _assert_optimizer_checkpoint_equal(resumed_model.idle.detach(), idle_before)
            _assert_optimizer_checkpoint_equal(
                resumed_inner.state.get(resumed_model.idle, {}), saved_idle)
            _assert_optimizer_checkpoint_equal(
                resumed_inner.state[resumed_model.active], live_inner.state[live_model.active])
        else:
            _assert_optimizer_checkpoint_equal(resumed.state_dict(), live.state_dict())
            state = resumed_inner.state[resumed_model.idle]
            assert state["momentum_buffer"].shape == shape
            assert state["second_momentum_buffer"].shape == second_shape
            for key in ("momentum_buffer", "second_momentum_buffer"):
                assert state[key].device == resumed_model.idle.device
                assert state[key].dtype == resumed_model.idle.dtype
    assert not torch.equal(resumed_model.idle.detach(), idle_before)
    # Further updates cannot mutate the checkpoint retained for later retries.
    _assert_optimizer_checkpoint_equal(loaded, snapshot)


@pytest.mark.parametrize("optim_name", ["muon", "polar_muon_adamw"])
def test_dim_gt2_raises_ValueError(optim_name):
    """build_optimizer raises ValueError when any trainable parameter has dim > 2."""
    class ThreeDModel(nn.Module):
        def __init__(self):
            super().__init__()
            self.mat = nn.Parameter(torch.randn(4, 4))       # 2D: fine
            self.cube = nn.Parameter(torch.randn(2, 3, 4))   # 3D: rejected

    ocfg = dict(name=optim_name, lr=0.01, weight_decay=0.01,
                muon_impl="loop", adamw_impl="loop")
    with pytest.raises(ValueError, match="Muon supports only 2D matrices"):
        build_optimizer(ThreeDModel(), ocfg)