"""The Muon momentum buffer state[p]["buf"] survives a save / load round trip.

Extends test_hybrid_optimizer_state_dict_resumes_identically and test_polar_checkpoint_restores_buffers_and_exact_
continuation (test_optimizer.py), which resume through build_optimizer and MuonAdamW. These tests use the Muon class
directly, check the buf key itself, go through torch.save / torch.load, and add a control that fails when the buffer is not
restored.
"""
import pytest
import torch

from models.optim import Muon

KWARGS = dict(lr=0.02, momentum=0.9, ns_steps=5, weight_decay=0.01)
IMPLS = ("loop", "batched")
SAVE_STEPS, MORE_STEPS = 3, 2


def _params(count=3, shape=(4, 3), seed=11):
    generator = torch.Generator().manual_seed(seed)
    return [torch.nn.Parameter(torch.randn(shape, generator=generator)) for _ in range(count)]


def _set_grads(params, step, no_grad=()):
    for i, p in enumerate(params):
        p.grad = None if i in no_grad else torch.linspace(-0.3, 0.4, p.numel()).reshape_as(p) * (step + i + 1)


def _train(opt, params, first, count, no_grad=()):
    for step in range(first, first + count):
        _set_grads(params, step, no_grad)
        opt.step()


def _save_and_load(opt, params, path):
    torch.save({"optimizer": opt.state_dict(), "params": [p.detach().clone() for p in params]}, path)
    return torch.load(path, map_location="cpu", weights_only=True)


def _live_and_checkpoint(impl, tmp_path, count=3, no_grad=()):
    params = _params(count)
    opt = Muon(params, impl=impl, **KWARGS)
    _train(opt, params, 0, SAVE_STEPS, no_grad)
    return params, opt, _save_and_load(opt, params, tmp_path / "muon.pt")


def _resume(checkpoint, impl):
    params = [torch.nn.Parameter(p.clone()) for p in checkpoint["params"]]
    opt = Muon(params, impl=impl, **KWARGS)
    opt.load_state_dict(checkpoint["optimizer"])
    return params, opt


@pytest.mark.parametrize("impl", IMPLS)
def test_buffers_after_load_equal_the_saved_ones_and_are_independent(impl, tmp_path):
    params, opt, checkpoint = _live_and_checkpoint(impl, tmp_path)
    saved = [opt.state[p]["buf"].clone() for p in params]
    resumed_params, resumed = _resume(checkpoint, impl)
    for live, restored, want in zip(params, resumed_params, saved):
        got = resumed.state[restored]["buf"]
        assert torch.count_nonzero(want) > 0
        assert torch.equal(got, want)
        assert got.data_ptr() != opt.state[live]["buf"].data_ptr()


@pytest.mark.parametrize("impl", IMPLS)
def test_continuation_after_load_is_exact(impl, tmp_path):
    params, opt, checkpoint = _live_and_checkpoint(impl, tmp_path)
    resumed_params, resumed = _resume(checkpoint, impl)
    _train(opt, params, SAVE_STEPS, MORE_STEPS)
    _train(resumed, resumed_params, SAVE_STEPS, MORE_STEPS)
    for live, restored in zip(params, resumed_params):
        assert torch.equal(restored, live)
        assert torch.equal(resumed.state[restored]["buf"], opt.state[live]["buf"])


@pytest.mark.parametrize("impl", IMPLS)
def test_control_without_the_buffer_the_continuation_differs(impl, tmp_path):
    """Same parameters, fresh optimizer, no load_state_dict: this is what a lost buffer looks like."""
    params, opt, checkpoint = _live_and_checkpoint(impl, tmp_path)
    fresh_params = [torch.nn.Parameter(p.clone()) for p in checkpoint["params"]]
    fresh = Muon(fresh_params, impl=impl, **KWARGS)
    _train(opt, params, SAVE_STEPS, MORE_STEPS)
    _train(fresh, fresh_params, SAVE_STEPS, MORE_STEPS)
    assert any(not torch.equal(f, p) for f, p in zip(fresh_params, params))
    assert any(not torch.equal(fresh.state[f]["buf"], opt.state[p]["buf"]) for f, p in zip(fresh_params, params))


@pytest.mark.parametrize("impl", IMPLS)
def test_a_parameter_without_a_buffer_round_trips(impl, tmp_path):
    """Parameter 2 has no gradient before the save, so it has no buffer; its first step after the load matches live."""
    params, opt, checkpoint = _live_and_checkpoint(impl, tmp_path, no_grad=(2,))
    assert "buf" not in opt.state.get(params[2], {})
    resumed_params, resumed = _resume(checkpoint, impl)
    assert "buf" not in resumed.state.get(resumed_params[2], {})
    _train(opt, params, SAVE_STEPS, MORE_STEPS)
    _train(resumed, resumed_params, SAVE_STEPS, MORE_STEPS)
    for live, restored in zip(params, resumed_params):
        assert torch.equal(restored, live)
        assert torch.equal(resumed.state[restored]["buf"], opt.state[live]["buf"])


@pytest.mark.parametrize("saved_impl,resume_impl", [("loop", "batched"), ("batched", "loop")])
def test_resume_in_the_other_implementation(saved_impl, resume_impl, tmp_path):
    """load_state_dict brings the saved impl back with the group settings; set the other one explicitly after it.
    Tolerances and the exact buffer match are the ones test_batched_muon_matches_loop_* uses."""
    params, opt, checkpoint = _live_and_checkpoint(saved_impl, tmp_path)
    resumed_params, resumed = _resume(checkpoint, saved_impl)
    for group in resumed.param_groups:
        group["impl"] = resume_impl
    _train(opt, params, SAVE_STEPS, MORE_STEPS)
    _train(resumed, resumed_params, SAVE_STEPS, MORE_STEPS)
    for live, restored in zip(params, resumed_params):
        torch.testing.assert_close(restored, live, rtol=2e-3, atol=2e-3)
        torch.testing.assert_close(resumed.state[restored]["buf"], opt.state[live]["buf"], rtol=0, atol=0)
