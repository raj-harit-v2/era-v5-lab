"""Stage entries in the loader config: sequence length and rows change between stages without new shards.

Complements test_stages_change_shape_and_resume (test_mixture_loader.py), which checks that batches before a stage change are
unchanged and that a resume past a changed stage is refused. These tests check that the shard set does not change, that
every stage serves its own shape and size, and that a later stage changes batches only from its own start.
"""
import torch

from correctness.test_mixture_loader import corpus  # noqa: F401  (pytest fixture)
from dataio.mixture import loader as ml

ONE = [{"from_batch": 0, "seq_len": 64, "rows": 8}]
TWO = ONE + [{"from_batch": 5, "seq_len": 128, "rows": 2}]
THREE = TWO + [{"from_batch": 9, "seq_len": 64, "rows": 4}]


def test_stages_use_the_same_shards(corpus):
    one = ml.MixtureLoader(corpus.config(stages=ONE))
    three = ml.MixtureLoader(corpus.config(stages=THREE))
    assert one.manifest == three.manifest
    assert one.state_dict()["manifest"] == three.state_dict()["manifest"] == one.manifest
    assert one.config_sha256 == three.config_sha256          # stages are checked by position, not in the hash


def test_each_stage_serves_its_own_shape_and_size(corpus):
    loader = ml.MixtureLoader(corpus.config(stages=THREE))
    assert [s.tokens for s in loader.stages] == [64 * 8, 128 * 2, 64 * 4]
    for stage in loader.stages:
        for n in (stage.from_batch, stage.from_batch + 2):
            batch = loader.global_batch(n)
            assert batch.shape == (stage.rows, 5, stage.seq_len), (n, tuple(batch.shape))
            assert (loader.layout(n).length <= stage.seq_len).all()


def test_a_later_stage_changes_batches_only_from_its_start(corpus):
    two = ml.MixtureLoader(corpus.config(stages=TWO))
    three = ml.MixtureLoader(corpus.config(stages=THREE))
    for n in range(9):                                       # same stage in force up to batch 8
        assert torch.equal(two.global_batch(n), three.global_batch(n)), n
    assert three.global_batch(9).shape == (4, 5, 64)
    assert two.global_batch(9).shape == (2, 5, 128)
