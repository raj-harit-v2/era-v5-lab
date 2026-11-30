"""jobs/bench_kas_head.py MTP arms (K3, mtp_table_share), on CPU: the shared fold is built once per forward and the
per-head arm four times; both give the same loss as four single fold_cached heads and match the fp32 gather reference
over the same four (h, y) pairs; the MTP inputs are freed by _zero and rebuilt identically from the seed; the table
puts the MTP arms against dense_mtp3. The script itself needs CUDA; these functions do not."""
import importlib.util
import types
from pathlib import Path

import pytest
import torch

PERF = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def B():
    spec = importlib.util.spec_from_file_location("bench_kas_head", PERF / "jobs" / "bench_kas_head.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def table(B):
    return B.load_kas_table(131072)


ARGS = types.SimpleNamespace(ce_chunks=4, softcap=None)


def _ctx(B, table):
    rows, lengths = table
    return B.Ctx(rows, lengths, d=16, n=48, seed=0, device="cpu")


def _loss_and_exactness(B, ctx, name, ref):
    fn, params, autocast = B.ARMS[name](ctx, ARGS)
    loss = float(B.fwd_bwd(ctx, fn, params, autocast)[0])
    ex = B.exactness(ctx, name, fn, params, autocast, ref)
    builds = B.fold_builds(ctx, fn, params, autocast) if name in B.MTP_SHARE else None
    return loss, ex, builds


def test_shared_fold_is_built_once_and_matches(B, table):
    ctx = _ctx(B, table)
    ref = B.reference_mtp(ctx, ARGS, None)
    got = {n: _loss_and_exactness(B, ctx, n, ref) for n in ("fold_mtp3_shared", "fold_mtp3_perhead", "dense_mtp3")}
    assert got["fold_mtp3_shared"][2] == 1 and got["fold_mtp3_perhead"][2] == 1 + B.MTP_DEPTHS
    fn1 = B.ARMS["fold_cached"](ctx, ARGS)[0]
    single = sum(float(fn1(h, y)) for h, y in [(ctx.h, ctx.y)] + ctx.mtp(B.MTP_DEPTHS))
    for name, (loss, ex, _) in got.items():
        assert loss == pytest.approx(single, rel=1e-6), name
        assert ex["ce_diff"] <= 1e-4 and ex["dh_rel"] <= 3e-2 and ex["det"], name
        if name in B.KAS_ARMS:
            assert ex["grad_rel"] <= 3e-2, name


def test_mtp_inputs_are_freed_and_rebuilt_from_the_seed(B, table):
    ctx = _ctx(B, table)
    fn, params, autocast = B.ARMS["fold_mtp3_shared"](ctx, ARGS)
    B.fwd_bwd(ctx, fn, params, autocast)
    first = [(h.detach().clone(), y.clone()) for h, y in ctx.mtp(B.MTP_DEPTHS)]
    assert all(h.grad is not None for h, _ in ctx.mtp(B.MTP_DEPTHS))
    B._zero(ctx, params)
    assert all(h.grad is None for h, _ in ctx.mtp(B.MTP_DEPTHS))
    assert not torch.equal(first[0][0], ctx.h.detach())          # each depth has its own hidden states
    ctx._mtp = None
    again = ctx.mtp(B.MTP_DEPTHS)
    assert all(torch.equal(a[0], b[0].detach()) and torch.equal(a[1], b[1]) for a, b in zip(first, again))


def test_mtp_arms_are_opt_in_and_use_their_own_floor(B):
    assert not (B.MTP_ARMS & {a for a in B.ARMS if a not in B.MTP_ARMS})
    rows = [dict(arm=a, d=768, run=1, softcap=None, fwd_ms=1, bwd_ms=1, ms=ms, peak_GiB=1, extra_GiB=1, ce_diff=0,
                 dh_rel=0, det=True, **x)
            for a, ms, x in [("dense_cached", 10, {}), ("fold_cached", 20, {}), ("dense_mtp3", 40, {}),
                             ("fold_mtp3_shared", 50, {"fold_builds": 1}), ("fold_mtp3_perhead", 80, {"fold_builds": 4})]]
    env = {"gpu": "cpu", "torch": "t", "triton": None, "cuda": None, "git_sha": "0" * 8, "git_dirty": False}
    md = B.markdown(rows, env, types.SimpleNamespace(tokens=8192, iters=20, runs=1))
    line = {ln.split("|")[1].strip(): ln for ln in md.splitlines() if ln.startswith("| ") and "impl" not in ln}
    assert "| 2.000 |" in line["fold_cached"]                    # against dense_cached
    shared = line["fold_mtp3_shared"]                            # against dense_mtp3
    assert "| 1.250 |" in shared and "| Y | 1 |" in shared
    assert "| 2.000 |" in line["fold_mtp3_perhead"] and "| N | 4 |" in line["fold_mtp3_perhead"]
