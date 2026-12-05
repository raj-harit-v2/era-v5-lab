"""Mixture loader (dataio/mixture/loader.py, dataio/shards.py) on synthetic shard-v1 data. CPU only, no download.

Every non-EOS token id in the fixture is unique, and the fixture keeps each pack's docs, so every piece is checked
against the #890 format rules from the stored document alone.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import socket
import warnings
from pathlib import Path

import numpy as np
import pytest
import torch
import yaml

from dataio.mixture import config as mixture_config, loader as ml
from dataio.prepare_fineweb import write_shard
from dataio.mixture.shards import manifest_sha256, read_shard, read_shards

REPO = Path(__file__).resolve().parents[3]
CONTRACT = REPO / "teams" / "07-infrastructure" / "ckpt" / "loader_contract.py"

# pack: (lane, language, docs per shard)
PACKS = {
    "code-go": ("code", "go", [40, 30]),
    "code-py": ("code", "python", [60]),
    "cadj-commits": ("code-adjacent", "code", [50]),
    "en-web": ("english", "en", [40, 40]),
    "math-web": ("math", "en", [60]),
    "sci-pdf": ("science", "en", [50]),
    "ind-hi-fw2": ("indic", "hi", [40]),
    "ind-hi-hplt": ("indic", "hi", [30]),
    "ind-ta-sangraha-v": ("indic", "ta", [30]),
    "ind-hi-sangraha-s": ("indic", "hi", [20]),          # translated; inside the 8% (TSAI), so in the split
}
P1536_SHA256 = "e6b93a93a60520d7b1af2e9242485f443b5596a1e116b8f8798d83bbad25a64b"   # the fixture's tokenizer
EOS_ID = 130822
PACKING = {"pool": 16, "always_on": {"min_windows": 64, "max_windows": 256, "span_batches": [2, 8],
                                    "max_wait_batches": 2}}
RUNTIME = {"snapshot_every": 64, "max_open_shards": 256, "resume_check_batches": 2, "index_cache_dir": None}
SPECIALS = {"tokenizer_sha256": P1536_SHA256, "eos_id": EOS_ID, "bos_id": EOS_ID, "pad_id": 130726}
LANES = {"code": 0.4, "code-adjacent": 0.1, "english": 0.3, "math": 0.1, "science": 0.1}
SPLIT = [("hi", "ind-hi-fw2 ind-hi-hplt ind-hi-sangraha-s", 5.0), ("ta", "ind-ta-sangraha-v", 3.0),
         ("ml", "no shard", 0.0)]


def byte_lengths(ids):
    """The fixture's bytes per token id (EOS has 13 in the table, as in Team 4's; the loader must give 0)."""
    ids = np.asarray(ids)
    return np.where(ids == EOS_ID, 13, ids % 5 + 1)


class Fixed:
    """integers(lo, hi) from a fixed list of doc lengths (cycled), for exact window edges."""

    def __init__(self, values):
        self.values, self.i = list(values), 0

    def integers(self, lo, hi):
        v = self.values[self.i % len(self.values)]
        self.i += 1
        return v


class Corpus:
    """Synthetic shard-v1 files in a directory, plus the ground truth: each pack's docs in DocTable order."""

    def __init__(self, root: Path, packs=PACKS, seed=0, max_len=60, split_rows=SPLIT, extra_split=None, rng=None,
                 sources=None):
        """rng: any object with integers(lo, hi); default numpy default_rng(seed).
        sources: pack -> manifest source_id."""
        self.root, self.docs, self.sources = root, {}, sources or {}
        root.mkdir(parents=True, exist_ok=True)
        rng, nxt = rng or np.random.default_rng(seed), 1
        self.lut = np.full((EOS_ID, 3), -1, dtype=np.int64)          # id -> (pack index, doc, offset)
        self.names = sorted(packs)
        for pi, pack in enumerate(self.names):
            lane, lang, per_shard = packs[pack]
            self.docs[pack] = []
            for si, n_docs in enumerate(per_shard):
                toks, starts = [], [0]
                for _ in range(n_docs):
                    n = int(rng.integers(1, max_len))
                    ids = np.arange(nxt, nxt + n, dtype=np.int64)
                    nxt += n
                    assert nxt < EOS_ID
                    d = len(self.docs[pack])
                    self.lut[ids] = np.stack([np.full(n, pi), np.full(n, d), np.arange(n)], 1)
                    doc = np.concatenate([ids, [EOS_ID]])
                    self.docs[pack].append(doc)
                    toks.append(doc)
                    starts.append(starts[-1] + len(doc))
                self._write(pack, lane, lang, si, np.concatenate(toks), np.array(starts, dtype=np.int64), "train")
            if extra_split == pack:
                self._write(pack, lane, lang, 0, np.array([5, EOS_ID]), np.array([0, 2], dtype=np.int64),
                            "validation")
        self.byte_table = root / "bytes.npz"            # Team 4's table format: lengths per id, tokenizer sha
        np.savez(self.byte_table, lengths=byte_lengths(np.arange(131072)).astype(np.int16),
                 tokenizer_sha256=np.array(P1536_SHA256))
        self.csv = root / "indic_share.csv"
        lines = ["lang,packs,native_tokens,share_of_native_tokens,share_of_batch_pct"]
        lines += [f"{lang},{p},0,0%,{pct}" for lang, p, pct in split_rows]
        self.csv.write_text("\n".join(lines) + "\n")

    def _write(self, pack, lane, lang, num, tokens, idx, split):
        sid = f"{pack}-{split}-{num:06d}"
        write_shard(self.root / f"{sid}.bin", tokens)
        np.save(self.root / f"{sid}.idx.npy", idx)
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        m = {"schema_version": "shard-v1", "dataset_version": "test", "shard_id": sid,
             "format": "brahmic_u32_v2+doc_index", "token_dtype": "uint32", "payload_uri": f"{sid}.bin",
             "payload_sha256": sha(self.root / f"{sid}.bin"), "payload_bytes": 1024 + 4 * len(tokens),
             "index_uri": f"{sid}.idx.npy", "index_sha256": sha(self.root / f"{sid}.idx.npy"),
             "doc_count": len(idx) - 1, "token_count": len(tokens), "eos_token_id": EOS_ID,
             "tokenizer_sha256": P1536_SHA256, "pack_id": pack, "language": lang, "script": "Latn",
             "domain": lane, "capability_lane": lane, "split": split}
        if pack in self.sources:
            m["source_id"] = self.sources[pack]
        (self.root / f"{sid}.json").write_text(json.dumps(m, indent=1))

    def always_on(self, share=0.08):
        return [{"name": "indic", "select": {"lane": "indic"}, "share": share, "split_csv": str(self.csv)}]

    def config(self, rows=8, seq_len=64, stages=None, caps=None, lanes=LANES, missing="error", total=None, seed=7,
               always_on=None):
        return {"seed": seed, "byte_table": str(self.byte_table), "packing": json.loads(json.dumps(PACKING)),
                "runtime": dict(RUNTIME), "shards": {"roots": [str(self.root)], "split": "train", "verify": "size",
                                                     "missing": missing, **SPECIALS},
                "stages": stages or [{"from_batch": 0, "seq_len": seq_len, "rows": rows}],
                "total_batches": total,
                "weights": {"lanes": dict(lanes), "always_on": self.always_on() if always_on is None else always_on},
                "caps": caps if caps is not None else {}}


@pytest.fixture
def corpus(tmp_path):
    return Corpus(tmp_path)


def check_pieces(c: Corpus, batch, loader, n):
    """Every piece of every row follows the #890 rules, checked against the stored doc: targets are the doc's
    tokens (EOS last), inputs are BOS or the previous token then targets[:-1], bytes from the table with EOS 0,
    doc_ids 1, 2, ... per row, pos_ids from 0; windows start at multiples of seq_len; the rest of a row is padding.
    Returns tokens per pack."""
    layout = loader.layout(n)
    seq_len = layout.stage.seq_len
    assert batch.shape == (layout.stage.rows, 5, seq_len) and batch.dtype == torch.int64
    per_pack, filled = {}, np.zeros(batch.shape[0], dtype=np.int64)
    k = {}
    for j in range(len(layout.length)):
        pack = loader.packs[int(layout.pack[j])]
        d, off, m, r, col = (int(v[j]) for v in (layout.doc, layout.off, layout.length, layout.row, layout.col))
        doc = c.docs[pack][d]
        k[r] = k.get(r, 0) + 1
        assert 1 <= m <= seq_len and col == filled[r] and off % seq_len == 0 and m == min(seq_len, len(doc) - off)
        tg = doc[off:off + m]
        x = batch[r]
        assert (x[1, col:col + m].numpy() == tg).all()
        assert x[0, col].item() == (loader.bos if off == 0 else doc[off - 1])
        assert (x[0, col + 1:col + m].numpy() == tg[:-1]).all()
        assert (x[2, col:col + m].numpy() == np.where(tg == EOS_ID, 0, byte_lengths(tg))).all()
        assert (x[3, col:col + m] == k[r]).all() and (x[4, col:col + m].numpy() == np.arange(m)).all()
        filled[r] += m
        per_pack[pack] = per_pack.get(pack, 0) + m
    for r in range(batch.shape[0]):
        pad = batch[r, :, int(filled[r]):]
        assert (pad[0] == loader.pad).all() and (pad[1] == ml.IGNORE).all() and (pad[2:] == 0).all()
    return per_pack


def with_packing(cfg, **kw):
    """cfg with packing values replaced (pool at the top, the rest under always_on)."""
    for k, v in kw.items():
        (cfg["packing"] if k == "pool" else cfg["packing"]["always_on"])[k] = v
    return cfg


def nonzero(d):
    return {k: v for k, v in d.items() if v}


def ranks_to_global(loaders, n):
    """Global batch n rebuilt from ranks: global row k is rank k % world, local row k // world."""
    world = len(loaders)
    parts = [x.batch(n) for x in loaders]
    rows = [parts[k % world][k // world] for k in range(sum(len(p) for p in parts))]
    return torch.stack(rows)


# ---- pieces and shares ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("seq_len", [16, 61, 100])
def test_pieces_follow_the_890_format(tmp_path, seq_len):
    """Every piece checked against its stored doc, with docs of L - 1, L and L + 1 tokens plus EOS (L = seq_len): a
    doc of L + 1 tokens ends in a one-token EOS piece."""
    c = Corpus(tmp_path / "c", rng=Fixed([seq_len - 1, seq_len, seq_len + 1, 7, 30]))
    loader = ml.MixtureLoader(c.config(rows=4, seq_len=seq_len))
    seen = set()
    for n in range(8):
        check_pieces(c, loader.global_batch(n), loader, n)
        layout = loader.layout(n)
        seen |= {(int(m), int(o)) for m, o in zip(layout.length, layout.off)}
    assert (1, seq_len) in seen
    f = ml.fields(loader.global_batch(0))
    assert list(f) == list(ml.FIELDS) and f["doc_ids"].dtype == f["pos_ids"].dtype == torch.int32
    assert ((f["targets"] == ml.IGNORE) == (f["doc_ids"] == 0)).all()
    assert (f["byte_lengths"][f["targets"] == EOS_ID] == 0).all()


def batch_share(loader, comp, name):
    e = next(x for x in loader.always_on if x["name"] == name)
    return sum(comp["by_pack"][pk] for pk in e["packs"])


@pytest.mark.parametrize("share", [0.05, 0.20])
def test_always_on_share_holds_in_every_batch(corpus, share):
    """Within 1.5% of each batch's real tokens on this tiny corpus (docs up to 61 tokens in 2,048-token batches bound
    it; on the sample at 32 x 4096 it is within 0.05 points); exact over the run."""
    loader = ml.MixtureLoader(corpus.config(rows=8, seq_len=256, always_on=corpus.always_on(share)))
    assert "ind-hi-sangraha-s" in loader.weights
    total = got_all = 0
    for n in range(60):
        comp = loader.composition(n)
        got = batch_share(loader, comp, "indic")
        assert abs(got - share * comp["tokens"]) <= 0.015 * comp["tokens"], (n, got)
        assert comp["always_on"]["indic"]["share"] == pytest.approx(got / comp["tokens"], abs=1e-6)
        total, got_all = total + comp["tokens"], got_all + got
    assert abs(got_all / total - share) < 0.002
    check_pieces(corpus, loader.global_batch(59), loader, 59)


def test_always_on_selections(corpus):
    """A language across lanes and a pack list together; a whole lane; no entry at all."""
    entries = [{"name": "english", "select": {"language": "en"}, "share": 0.11},
               {"name": "go", "select": {"packs": ["code-go"]}, "share": 0.05}]
    cfg = corpus.config(rows=8, seq_len=256, always_on=entries, lanes={"code": 1, "code-adjacent": 1})
    loader = ml.MixtureLoader(cfg)
    assert {e["name"]: sorted(e["packs"]) for e in loader.always_on} == {"english": ["en-web", "math-web", "sci-pdf"],
                                                                    "go": ["code-go"]}
    for n in range(40):
        comp = loader.composition(n)
        assert abs(batch_share(loader, comp, "english") - 0.11 * comp["tokens"]) <= 0.01 * comp["tokens"]
        assert abs(batch_share(loader, comp, "go") - 0.05 * comp["tokens"]) <= 0.01 * comp["tokens"]
    maths = ml.MixtureLoader(corpus.config(always_on=[{"name": "maths", "select": {"lane": "math"}, "share": 0.11}]))
    assert maths.always_on[0]["packs"] == ["math-web"]
    assert any("lane math: all its packs are always on" in x for x in maths.notes)
    plain = ml.MixtureLoader(corpus.config(always_on=[], lanes=dict(LANES, indic=0.1)))
    assert plain.always_on == [] and plain.composition(3)["always_on"] == {}


def _with_bounds(cfg, loader, lanes, always_on, on="warn"):
    """cfg plus bounds: lanes and always_on are {name: points} or one number for every name."""
    pick = lambda v, names: dict(v) if isinstance(v, dict) else {k: v for k in names}
    return dict(cfg, bounds={"on_violation": on, "lanes": pick(lanes, loader.bound_lanes),
                             "always_on": pick(always_on, [e["name"] for e in loader.always_on])})


def test_per_batch_bounds_warn_or_stop_at_the_batch(corpus):
    """TSAI review of #991, item 2: every lane and always-on entry has a per-batch bound, checked in next();
    warn goes on (rank 0 warns), error stops at that batch with the position unchanged; batches never change."""
    cfg = corpus.config(rows=8, seq_len=256)
    plain = ml.MixtureLoader(cfg)
    ref = [plain.next() for _ in range(30)]
    probe = ml.MixtureLoader(_with_bounds(cfg, plain, 1e-9, 1e-9))     # every share counts as outside: measure
    worst = {}
    for n in range(30):
        for x in probe.share_check(n):
            worst[x["name"]] = max(worst.get(x["name"], 0), x["off_pts"])
    assert set(worst) == set(plain.bound_lanes) | {"indic"} and worst["indic"] < 1.5 and max(worst.values()) > 1

    loose = ml.MixtureLoader(_with_bounds(cfg, plain, {k: v + 0.01 for k, v in worst.items() if k in plain.bound_lanes},
                                          worst["indic"] + 0.01, on="error"))
    assert loose.config_sha256 == plain.config_sha256                  # bounds are not part of the batches
    assert all(torch.equal(loose.next(), ref[n]) for n in range(30))

    lane = max(plain.bound_lanes, key=worst.get)
    tight = {k: (worst[lane] / 2 if k == lane else 100) for k in plain.bound_lanes}
    first = next(n for n in range(30) if any(x["name"] == lane and x["off_pts"] > worst[lane] / 2
                                              for x in probe.share_check(n)))
    warn = ml.MixtureLoader(_with_bounds(cfg, plain, tight, 100))
    with pytest.warns(UserWarning, match=f"batch {first} share outside bounds: {lane} "):
        got = [warn.next() for _ in range(30)]
    assert all(torch.equal(a, b) for a, b in zip(got, ref))
    quiet = ml.MixtureLoader(_with_bounds(cfg, plain, tight, 100), dp_rank=1, dp_world=2)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        [quiet.next() for _ in range(30)]                              # only rank 0 warns

    for rank, world in ((0, 1), (1, 2)):
        stop = ml.MixtureLoader(_with_bounds(cfg, plain, tight, 100, on="error"), dp_rank=rank, dp_world=world)
        for n in range(first):
            assert torch.equal(stop.next(), ref[n][rank::world])
        with pytest.raises(ml.ShareOutOfBounds, match=f"batch {first}: {lane} .*points off, bound"):
            stop.next()
        assert stop.position == first and stop.state_dict()["position"] == first


def test_bounds_config_errors(corpus):
    cfg = corpus.config()
    loader = ml.MixtureLoader(cfg)
    ok = _with_bounds(cfg, loader, 5, 0.25)
    ml.MixtureLoader(ok)
    lanes = dict(ok["bounds"]["lanes"])
    cases = [({"on_violation": "stop"}, "on_violation: 'stop'"),
             ({"lanes": {k: v for k, v in lanes.items() if k != "math"}}, r"bounds.lanes: missing \['math'\]"),
             ({"lanes": dict(lanes, maths=5)}, r"unknown \['maths'\]"),
             ({"always_on": {}}, r"bounds.always_on: missing \['indic'\]"),
             ({"lanes": dict(lanes, math=0)}, "numbers > 0"),
             ({"lanes": dict(lanes, math=True)}, "numbers > 0"),
             ({"extra": 1}, "unknown")]
    for change, msg in cases:
        with pytest.raises(ValueError, match=msg):
            ml.MixtureLoader(dict(ok, bounds=dict(ok["bounds"], **change)))
    gone = corpus.config(lanes=dict(LANES, physics=1), missing="renormalise")   # a weights lane not read: allowed
    ml.MixtureLoader(dict(gone, bounds=dict(ok["bounds"], lanes=dict(lanes, physics=5))))


def test_bounds_check_a_lane_that_is_an_always_on_entry_once(corpus):
    """The indic lane holds exactly the always-on entry's packs: it is checked once, by bounds.always_on, and a
    bounds.lanes value for it is refused (one number, one message)."""
    cfg = corpus.config()
    loader = ml.MixtureLoader(cfg)
    assert loader._lane_is_always == {"indic": "indic"} and "indic" not in loader.bound_lanes
    ok = _with_bounds(cfg, loader, 100, 1e-9)                          # only the always-on entry is outside
    bad = ml.MixtureLoader(ok).share_check(0)
    assert [(x["kind"], x["name"]) for x in bad] == [("always_on", "indic")]
    with pytest.raises(ValueError, match=r"bounds.lanes: \['indic'\]: these lanes are exactly the always-on"):
        ml.MixtureLoader(dict(ok, bounds=dict(ok["bounds"], lanes=dict(ok["bounds"]["lanes"], indic=1))))


WEIGHT_SETS = {
    "equal": {"code": 1, "code-adjacent": 1, "english": 1, "math": 1, "science": 1},
    "skewed": {"code": 0.60, "code-adjacent": 0.05, "english": 0.20, "math": 0.10, "science": 0.05},
}


def _weights_file(c, tmp_path, name, fmt):
    path = tmp_path / "w" / f"{name}.{fmt}"
    path.parent.mkdir(exist_ok=True)
    data = {"lanes": WEIGHT_SETS[name], "always_on": [{"name": "indic", "select": {"lane": "indic"}, "share": 0.08,
                                                        "split_csv": f"../c/{c.csv.name}"}]}
    path.write_text(json.dumps(data) if fmt == "json" else yaml.safe_dump(data))
    cfg = c.config()
    cfg["weights"] = {"file": str(path)}
    return cfg, path


@pytest.mark.parametrize("name", sorted(WEIGHT_SETS))
def test_lane_shares_over_the_run(tmp_path, name):
    """Stated tolerance: over the run each lane within 1% of its share of the tokens read; each pack within its
    pool span ((pool + max_windows + 1) x seq_len tokens) at every batch."""
    c = Corpus(tmp_path / "c")
    cfg, path = _weights_file(c, tmp_path, name, "yaml")
    loader = ml.MixtureLoader(cfg)
    w = WEIGHT_SETS[name]
    target = {lane: 0.92 * v / sum(w.values()) for lane, v in w.items()} | {"indic": 0.08}
    tol = (loader.pool_size + loader.always_max + 1) * 64
    total, lanes, packs = 0, dict.fromkeys(target, 0), {}
    for n in range(40):
        by_pack = check_pieces(c, loader.global_batch(n), loader, n)
        comp = loader.composition(n)
        assert by_pack == nonzero(comp["by_pack"])
        total += comp["tokens"]
        for p, v in by_pack.items():
            lanes[loader.tables[p].lane] += v
            packs[p] = packs.get(p, 0) + v
        for p, share in loader.weights.items():
            assert abs(packs.get(p, 0) - share * total) <= tol, (n, p)
    for lane, share in target.items():
        assert abs(lanes[lane] / total - share) < 0.01, lane
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert loader.header()["weights_file"] == {"name": path.name, "sha256": sha}
    from_json = ml.MixtureLoader(_weights_file(c, tmp_path, name, "json")[0]).config_sha256
    inline = ml.MixtureLoader(c.config(lanes=w)).config_sha256
    assert loader.config_sha256 == from_json == inline              # same weights, same fingerprint, any source


# ---- epochs and caps -----------------------------------------------------------------------------------------------

def test_epochs_read_every_doc_once(tmp_path):
    """Each epoch places every doc once in a new order; a tiny pack never pools a doc from two epochs; adding a
    pack leaves the other packs' order unchanged."""
    c = Corpus(tmp_path / "c")
    loader = ml.MixtureLoader(c.config())
    cover = {p: {d: np.zeros(int(loader.tables[p].length[d]), dtype=np.int64) for d in range(loader.tables[p].docs)}
             for p in ("code-go", "math-web")}
    for n in range(120):                                          # several epochs of both packs
        layout = loader.layout(n)
        for j in range(len(layout.length)):
            p = loader.packs[int(layout.pack[j])]
            if p in cover:
                d, off, m = int(layout.doc[j]), int(layout.off[j]), int(layout.length[j])
                cover[p][d][off:off + m] += 1
    for p, docs in cover.items():                                 # every token of every doc read c or c + 1 times
        reads = [int(v.min()) for v in docs.values()]
        assert all(v.max() - v.min() <= 1 for v in docs.values()) and max(reads) - min(reads) <= 1, p
        assert min(reads) >= 2, p
        e0, e1 = loader._epoch(p, 0)[0], loader._epoch(p, 1)[0]
        assert sorted(e0) == sorted(e1) == list(range(loader.tables[p].docs)) and (e0 != e1).any()
    tiny = Corpus(tmp_path / "t", packs=dict(PACKS, **{"math-web": ("math", "en", [3])}), max_len=5)
    tiny_loader = ml.MixtureLoader(tiny.config())
    i, read = tiny_loader.pack_ix["math-web"], 0
    for n in range(40):
        layout = tiny_loader.layout(n)
        read += int(layout.length[layout.pack == i].sum())
        seen = {}
        for p, x, _, d, _, _ in tiny_loader._plan_at(n + 1).pool:
            seen.setdefault((p, d), set()).add(x // tiny_loader._supply_of[p])
        assert all(len(e) == 1 for e in seen.values())
    assert read / tiny_loader.supply["math-web"] > 3
    more = Corpus(tmp_path / "m", packs=dict(PACKS, **{"code-rs": ("code", "rust", [30])}))
    assert (loader._epoch("en-web", 3)[0] == ml.MixtureLoader(more.config())._epoch("en-web", 3)[0]).all()


def run_to_cap(loader, why=None):
    """The first batch the caps refuse; why (a list) gets the CapReached message."""
    n = 0
    while True:
        try:
            loader.layout(n)
        except ml.CapReached as e:
            if why is not None:
                why.append(str(e))
            return n
        n += 1


def _state_at(cfg, n):
    loader = ml.MixtureLoader(cfg)
    for _ in range(n):
        loader.next()
    return loader.state_dict()


@pytest.mark.parametrize("caps, limit", [({"max_source_passes": 2, "max_dataset_epochs": 4}, 2),
                                         ({"max_dataset_epochs": 4, "prior_epochs": {"math-web": 3.5}}, None)])
def test_caps_stop_before_any_pack_passes_its_cap(corpus, caps, limit):
    loader = ml.MixtureLoader(corpus.config(caps=caps))
    why = []
    stop = run_to_cap(loader, why)
    passes = loader.passes(stop)
    if limit:
        assert max(passes.values()) <= limit
    else:                                                          # 3.5 epochs before this run, 4 in all
        assert "3.5 before" in why[0] and 3.5 + passes["math-web"] <= 4
        assert loader.composition(stop - 1)["source_epochs"]["math-web"] <= 4
    a = ml.MixtureLoader(corpus.config(caps=caps))
    a.load_state_dict(_state_at(corpus.config(caps=caps), stop))
    with pytest.raises(ml.CapReached):
        a.next()
    exact = ml.MixtureLoader(corpus.config(caps=caps, total=stop))
    assert exact.cap_check() == {"total_batches": stop, "ok": True, "stop": None, "cap": "",
                                 "passes": exact.cap_check(stop)["passes"]}
    over = exact.cap_check(stop + 1)                                   # exact: the batch next() refuses, and why
    assert over["ok"] is False and over["stop"] == stop and over["cap"] == why[0]
    assert over["passes"] == {s: round(max(passes[p] for p in ps), 6) for s, ps in exact.source_packs.items()}
    est, name = exact.cap_estimate()                                   # early, never late
    assert est is not None and est <= stop and "source" in name
    with pytest.warns(UserWarning, match="may pass a cap"):
        ml.MixtureLoader(corpus.config(caps=caps, total=stop + 1))


def test_start_up_does_not_replay_to_total_batches(corpus, monkeypatch):
    """TSAI review of #991, item 1: start-up is O(packs) whatever total_batches is (no plan step at start)."""
    steps = []
    step = ml.MixtureLoader._step
    monkeypatch.setattr(ml.MixtureLoader, "_step", lambda self, *a, **k: (steps.append(1), step(self, *a, **k))[1])
    for total in (1, 10**4, 10**9):
        ml.MixtureLoader(corpus.config(total=total, caps={"max_source_passes": 3}))
    assert steps == []


@pytest.mark.parametrize("weights", sorted(WEIGHT_SETS))
@pytest.mark.parametrize("stages", [[{"from_batch": 0, "seq_len": 64, "rows": 8}],
                                    [{"from_batch": 0, "seq_len": 64, "rows": 8},
                                     {"from_batch": 3, "seq_len": 128, "rows": 4}]], ids=["one-stage", "two-stages"])
@pytest.mark.parametrize("caps", [{"max_source_passes": 2},
                                  {"max_dataset_epochs": 4, "prior_epochs": {"math-web": 3.5}}],
                         ids=["passes", "epochs"])
def test_cap_estimate_is_never_later_than_the_exact_stop(corpus, weights, stages, caps):
    """The start-up estimate warns early, never late: its batch is at or before the first batch the exact check
    (cap_check, a full replay) refuses, for both weight sets, one or two stages and both cap kinds."""
    loader = ml.MixtureLoader(corpus.config(lanes=WEIGHT_SETS[weights], stages=stages, caps=caps))
    exact = loader.cap_check(5000)
    assert exact["stop"] is not None                                   # the caps bind on this small corpus
    est, name = loader.cap_estimate()
    assert est is not None and est <= exact["stop"] and "source" in name


@pytest.mark.parametrize("tokens", [1, 511, 512, 513, 2048, 2049, 10**6])
def test_cap_estimate_batch_across_stages(corpus, tokens):
    """_batch_reaching: the first batch whose positions so far reach the tokens, stage by stage."""
    stages = [{"from_batch": 0, "seq_len": 64, "rows": 8}, {"from_batch": 3, "seq_len": 128, "rows": 8}]
    loader = ml.MixtureLoader(corpus.config(stages=stages))
    n = loader._batch_reaching(tokens)
    assert loader._positions_before(n + 1) >= tokens > loader._positions_before(n)


CAPS = {"max_source_passes": 3, "max_dataset_epochs": 4, "prior_epochs": {"math-web": 0.5}}


@pytest.mark.parametrize("change, named", [({"max_source_passes": 4}, "caps.max_source_passes: 3.0 -> 4.0"),
                                           ({"max_dataset_epochs": 3}, "caps.max_dataset_epochs: 4.0 -> 3.0"),
                                           ({"prior_epochs": {"math-web": 1.5}},
                                            "caps.prior_epochs.math-web: 0.5 -> 1.5")])
def test_state_carries_the_caps_and_a_resume_refuses_a_change(corpus, change, named):
    """Team 1 on #991: caps are not in config_sha256 (they never change the batches, only where the run stops), so
    the state carries them and a resume with other caps is refused, naming the change; with
    caps.allow_change_on_resume: true it goes on (warning, the same batches)."""
    st = _state_at(corpus.config(caps=CAPS), 3)
    assert st["caps"] == {"max_source_passes": 3.0, "max_dataset_epochs": 4.0,
                          "prior_epochs": {s: (0.5 if s == "math-web" else 0.0) for s in st["caps"]["prior_epochs"]}}
    other = dict(CAPS, **change)
    with pytest.raises(ValueError, match=f"caps differ from this loader's: {named}.*allow_change_on_resume"):
        ml.MixtureLoader(corpus.config(caps=other)).load_state_dict(st)
    ok = ml.MixtureLoader(corpus.config(caps=dict(other, allow_change_on_resume=True)))
    assert ok.config_sha256 == ml.MixtureLoader(corpus.config(caps=CAPS)).config_sha256
    with pytest.warns(UserWarning, match=f"resuming with changed caps: {named}"):
        ok.load_state_dict(st)
    ref = ml.MixtureLoader(corpus.config(caps=CAPS))
    assert torch.equal(ok.next(), ref.global_batch(3))
    assert ok.state_dict()["caps"]["max_source_passes"] == other.get("max_source_passes", 3)   # the new caps from here


def test_caps_on_resume_same_caps_old_state_and_bad_flag(corpus):
    st = _state_at(corpus.config(caps=CAPS), 3)
    same = ml.MixtureLoader(corpus.config(caps=dict(CAPS)))
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        same.load_state_dict(st)                                       # the same caps: no warning
    old = {k: v for k, v in st.items() if k != "caps"}                 # a state from before caps were saved
    ml.MixtureLoader(corpus.config(caps=CAPS)).load_state_dict(old)
    for bad in ("yes", 1, None):
        with pytest.raises(ValueError, match="caps.allow_change_on_resume"):
            ml.MixtureLoader(corpus.config(caps=dict(CAPS, allow_change_on_resume=bad)))


def test_source_cap_binds_on_its_most_read_pack(tmp_path):
    """Two packs of one source at different rates: the cap holds on each pack, not only on the source mean."""
    c = Corpus(tmp_path / "c", sources={"en-web": "hub/web", "math-web": "hub/web"})
    loader = ml.MixtureLoader(c.config(caps={"max_source_passes": 1}))
    n = run_to_cap(loader)
    per = loader.passes(n)
    assert max(per.values()) <= 1
    line = loader.composition(n - 1)
    assert line["source_passes"]["hub/web"] == pytest.approx(max(line["passes"]["en-web"], line["passes"]["math-web"]))
    assert line["source_passes_mean"]["hub/web"] < line["source_passes"]["hub/web"]          # rates differ
    assert any("source id = pack id" in x and "code-go" in x for x in loader.notes)   # the assumption is noted


# ---- state, resume, stages, ranks, contract ------------------------------------------------------------------------

def test_state_random_access_peek_skip_and_refusals(corpus):
    run = ml.MixtureLoader(corpus.config())
    ref = [run.next() for _ in range(70)]                          # past a plan snapshot (every 64 batches)
    jump = ml.MixtureLoader(corpus.config())
    for n in (69, 14, 66, 0, 64):
        assert torch.equal(jump.batch(n), ref[n]), n
    loader = ml.MixtureLoader(corpus.config())
    for _ in range(3):
        loader.next()
    peek = loader.next_batch_id()
    assert loader.next_batch_id() == peek and peek["position"] == 3 and peek["sha256"] == ml.batch_sha256(ref[3])
    st = json.loads(json.dumps(loader.state_dict()))
    assert set(st) == ml.STATE_KEYS == {"position", "skip", "manifest", "config_sha256", "config", "stages", "plan",
                                        "next_layouts", "caps"}
    assert [x["n"] for x in st["next_layouts"]] == [3, 4]
    assert st["plan"]["n"] == 3
    loader.add_skip(2)
    assert loader.next_batch_id()["position"] == 5 and torch.equal(loader.next(), ref[5])
    L2 = ml.MixtureLoader(corpus.config())
    L2.load_state_dict(json.loads(json.dumps(loader.state_dict())))
    assert torch.equal(L2.next(), ref[6])
    calls = []
    real = L2._step
    L2.next_batch_id()
    L2._step = lambda plan, **kw: (kw.get("snapshot", True) and calls.append(plan.n)) or real(plan, **kw)
    assert L2.state_dict()["plan"]["n"] == 7 and calls == []         # no replay after a peek (look-ahead only)
    for bad in (dict(st, manifest="0" * 64), dict(st, config_sha256="0" * 64), dict(st, schema="old"),
                {k: v for k, v in st.items() if k != "next_layouts"}, dict(st, next_layouts=[]),
                dict(st, position=4)):
        with pytest.raises(ValueError):
            ml.MixtureLoader(corpus.config()).load_state_dict(bad)
    for plan in ({k: v for k, v in st["plan"].items() if k != "rows"}, dict(st["plan"], pool=[[0, 1]])):
        with pytest.raises(ValueError, match="malformed"):
            ml.MixtureLoader(corpus.config()).load_state_dict(dict(st, plan=plan))
    with pytest.raises(ValueError, match=r"config differs from this loader's: seed: 7 -> 8$"):
        ml.MixtureLoader(corpus.config(seed=8)).load_state_dict(st)
    with pytest.raises(ValueError, match=r"packing.pool: 16 -> 8"):
        ml.MixtureLoader(with_packing(corpus.config(), pool=8)).load_state_dict(st)
    with pytest.raises(ValueError, match=r"per-pack shares .* changed"):
        ml.MixtureLoader(corpus.config(lanes=dict(LANES, code=0.5))).load_state_dict(st)


@pytest.mark.parametrize("bad_skip", [
    [-1],                     # negative batch ID
    [0],                      # consumed batch (saved position is 3)
    [3, 3],                   # duplicate future skip
    [4, 3],                   # unsorted future skips
    ["3"],                    # string silently coerced to int before this fix
    [True],                   # bool is an int subclass; must not be accepted
    [3.0],                    # float silently coerced to int before this fix
    None,                     # malformed skip state
])
def test_resume_rejects_corrupt_skip_ledger(corpus, bad_skip):
    """Do not normalize a corrupt checkpoint ledger into a different data stream."""
    cfg = corpus.config()
    st = _state_at(cfg, 3)
    st["skip"] = bad_skip
    with pytest.raises(ValueError, match="state skip"):
        ml.MixtureLoader(cfg).load_state_dict(st)


def test_resume_preserves_valid_future_skip_ledger(corpus):
    """A well-formed future skip survives a checkpoint round trip."""
    cfg = corpus.config()
    st = _state_at(cfg, 3)
    st["skip"] = [3, 4]
    resumed = ml.MixtureLoader(cfg)
    resumed.load_state_dict(st)
    assert resumed.skip == [3, 4]
    assert resumed.next_batch_id()["position"] == 5


def test_resume_accepts_legacy_state_without_skip(corpus):
    """Historical checkpoint states without skip resume with no skipped batches."""
    cfg = corpus.config()
    st = _state_at(cfg, 3)
    st.pop("skip")

    resumed = ml.MixtureLoader(cfg)
    resumed.load_state_dict(st)

    assert resumed.position == 3
    assert resumed.skip == []
    assert resumed.next_batch_id()["position"] == 3


@pytest.mark.parametrize("bad_position", ["3", True, 3.7, -1, None])
def test_resume_rejects_invalid_position(corpus, bad_position):
    """Saved global position must be an actual nonnegative integer."""
    st = _state_at(corpus.config(), 3)
    st["position"] = bad_position
    with pytest.raises(ValueError, match="state position"):
        ml.MixtureLoader(corpus.config()).load_state_dict(st)


@pytest.mark.parametrize("field,bad", [
    ("n", "3"), ("n", True), ("n", 3.7), ("n", -1),
    ("rows", "10"), ("rows", True), ("rows", 3.7), ("rows", -1),
    ("pulled_tokens", "3"), ("pulled_tokens", True),
    ("pulled_tokens", 3.7), ("pulled_tokens", -1),
    ("placed_tokens", "3"), ("placed_tokens", True),
    ("placed_tokens", 3.7), ("placed_tokens", -1),
])
def test_resume_rejects_invalid_plan_integer(corpus, field, bad):
    """Do not coerce saved plan counters, booleans, floats, or negative values."""
    st = _state_at(corpus.config(), 3)
    if field in ("pulled_tokens", "placed_tokens"):
        st["plan"][field][0] = bad
    else:
        st["plan"][field] = bad
    with pytest.raises(ValueError, match="state plan"):
        ml.MixtureLoader(corpus.config()).load_state_dict(st)


@pytest.mark.parametrize("bad", ["3", True, 3.7, -1])
@pytest.mark.parametrize("index", range(4))
def test_resume_rejects_invalid_plan_pool_integer(corpus, bad, index):
    """A forged pool record must not be silently converted."""
    st = _state_at(corpus.config(), 3)
    # Valid snapshots may have an empty pool. Insert a malformed record to
    # exercise validation before _locate() is allowed to read any shard.
    if not st["plan"]["pool"]:
        st["plan"]["pool"] = [[0, 0, 1, 0]]
    st["plan"]["pool"][0][index] = bad
    with pytest.raises(ValueError, match="state plan"):
        ml.MixtureLoader(corpus.config()).load_state_dict(st)


def test_stages_change_shape_and_resume(corpus):
    one = ml.MixtureLoader(corpus.config())
    stages = [{"from_batch": 0, "seq_len": 64, "rows": 8}, {"from_batch": 5, "seq_len": 128, "rows": 2}]
    two = ml.MixtureLoader(corpus.config(stages=stages))
    for n in range(5):
        assert torch.equal(one.batch(n), two.batch(n))
    assert two.global_batch(5).shape == (2, 5, 128) and (two.layout(5).length <= 128).all()
    assert one.config_sha256 == two.config_sha256                         # stages are checked by position instead
    for pos in (0, 3, 5):                                           # nothing before the new stage differs
        two.load_state_dict(_state_at(corpus.config(), pos))
        assert two.next_batch_id()["position"] == pos
    for pos in (6, 9):                                              # batch 5 was already read with the old shape
        with pytest.raises(ValueError, match="stages before position"):
            two.load_state_dict(_state_at(corpus.config(), pos))
    short = ml.MixtureLoader(corpus.config(stages=[{"from_batch": 0, "seq_len": 64, "rows": 8},
                                               {"from_batch": 3, "seq_len": 16, "rows": 8}]))
    for n in range(3, 8):                                           # pooled 64-token windows split to fit 16
        assert (short.layout(n).length <= 16).all()
        assert len(short._plan_at(n + 1).pool) <= short.pool_size + short.always_max


def _contract():
    spec = importlib.util.spec_from_file_location("loader_contract", CONTRACT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("world", [1, 2, 4])
def test_team7_contract_and_world_sizes(corpus, tmp_path, monkeypatch, world):
    cfg = corpus.config()
    assert _contract().check(lambda r, w: ml.MixtureLoader(cfg, dp_rank=r, dp_world=w), world=world) == []
    one = ml.MixtureLoader(cfg)
    ranks = [ml.MixtureLoader(cfg, dp_rank=r, dp_world=world) for r in range(world)]
    for n in (0, 5, 17):
        assert torch.equal(ranks_to_global(ranks, n), one.global_batch(n))
    for r in ranks:                                                       # move every rank to batch 3
        for _ in range(3):
            r.next()
    ids = [r.next_batch_id() for r in ranks]                              # the Checkpointer compares these across
    assert ids == [{"position": 3, "sha256": ml.batch_sha256(one.global_batch(3))}] * world   # ranks at restore
    path = tmp_path / "mixture.yaml"
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setenv("G6_MIXTURE_CONFIG", str(path))
    assert ml.make_loader is ml.contract_factory
    x = ml.contract_factory(0, world)
    x.next()
    assert torch.equal(x.next_batch_full(), one.global_batch(1)) and x.next_batch_id()["position"] == 1
    with pytest.raises(AssertionError):
        ml.MixtureLoader(corpus.config(rows=6), dp_rank=0, dp_world=4)


def test_resume_refuses_a_loader_that_lays_out_differently(corpus):
    """The state carries the next batches' layouts: a loader that would lay them out differently from the saved run
    (here the same config with another packing rule, as after a code change) is refused; the same loader resumes."""
    cfg = corpus.config()
    st = _state_at(cfg, 5)
    changed = ml.MixtureLoader(cfg)
    changed._rest_wait_rows = 1                                     # same config, other behaviour
    with pytest.raises(ValueError, match="lays out batch 5 differently"):
        changed.load_state_dict(st)
    same = ml.MixtureLoader(cfg)
    same.load_state_dict(st)
    assert torch.equal(same.next(), ml.MixtureLoader(cfg).batch(5))
    forged = json.loads(json.dumps(st))
    forged["next_layouts"][1]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="lays out batch 6 differently"):
        ml.MixtureLoader(cfg).load_state_dict(forged)


# ---- config: everything from the config, refused when wrong --------------------------------------------------------

def test_config_values_and_errors(corpus, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("cfg")
    def cfg_with(fn):
        c = corpus.config()
        fn(c)
        return c

    bad_table = tmp_path / "other.npz"
    np.savez(bad_table, lengths=np.ones(131072, dtype=np.int16), tokenizer_sha256=np.array("0" * 64))
    small = tmp_path / "small.npz"
    np.savez(small, lengths=np.ones(100, dtype=np.int16), tokenizer_sha256=np.array(P1536_SHA256))
    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text("lanes: {code: 1}\nseed: 3\n")
    ao = lambda entries: (lambda c: c["weights"].update(always_on=entries))
    cases = [
        (lambda c: c.update(pool=16), r"config: missing \[\], unknown \['pool'\]"),
        (lambda c: c.update(sources={}), r"unknown \['sources'\]"),
        (lambda c: c.pop("seed"), r"config: missing \['seed'\]"),
        (lambda c: c.pop("packing"), r"config: missing \['packing'\]"),
        (lambda c: c.pop("runtime"), r"config: missing \['runtime'\]"),
        (lambda c: c["packing"]["always_on"].pop("max_wait_batches"), "missing"),
        (lambda c: c["packing"].update(pool=0), "need pool >= 1"),
        (lambda c: c["shards"].pop("bos_id"), r"shards: missing \['bos_id'\]"),
        (lambda c: c["shards"].pop("tokenizer_sha256"), r"shards: missing \['tokenizer_sha256'\]"),
        (lambda c: c["shards"].update(missin="x"), r"shards: missing \[\], unknown \['missin'\]"),
        (lambda c: c["shards"].update(roots=["$G6_NOT_SET_ANYWHERE/shards"]), "environment variable that is not set"),
        (lambda c: c["shards"].update(roots=["relative/shards"]), "relative path .* in a config given as a dict"),
        (lambda c: c.update(stages=[{"seq_len": 64, "rows": 8}]), "each stage is"),
        (lambda c: c.update(byte_table=str(bad_table)), "byte table is for tokenizer"),
        (lambda c: c.pop("byte_table"), "byte_table"),
        (lambda c: c.update(byte_table=str(small)), "outside the byte table"),
        (lambda c: c["weights"].update(lanes="supply"), "a dict of lane weights"),
        (lambda c: c["weights"].update(indic={"share": 0.08}), "weights: unknown keys"),
        (lambda c: c.update(weights={"file": "x.yaml", "lanes": {}}), "not both"),
        (lambda c: c.update(weights={"file": str(bad_file)}), "a weights file holds"),
        (lambda c: c["weights"]["lanes"].update(poetry=0.1), "lane poetry"),
        (lambda c: c.update(caps={"datasets": {}}), "caps: unknown keys"),
        (lambda c: c.update(caps={"max_dataset_epochs": 4, "prior_epochs": {"typo": 1}}), "not a source"),
        (ao([{"name": "a", "select": {"lane": "indic"}, "share": 0.08},
             {"name": "b", "select": {"language": "hi"}, "share": 0.02}]), "also selected by always_on a"),
        (ao([{"name": "a", "select": {"lane": "math"}, "share": 0.6},
             {"name": "b", "select": {"lane": "science"}, "share": 0.5}]), "add up to"),
        (ao([{"name": "a", "select": {"lane": "poetry"}, "share": 0.1}]), "selects no pack"),
        (ao([{"name": "a", "select": {"script": "Latn"}, "share": 0.1}]), "select is one of"),
        (ao([{"name": "a", "select": {"lane": "math"}, "share": 0}]), "need 0 < share < 1"),
        (ao([{"name": "a", "select": {"lane": "math"}}]), "needs name, select, share"),
        (ao([{"name": "a", "select": {"lane": "math"}, "share": 0.1},
             {"name": "a", "select": {"lane": "science"}, "share": 0.1}]), "name used twice"),
        (ao([{"name": "a", "select": {"language": "en"}, "share": 0.1, "split_csv": str(corpus.csv)}]),
         "does not match"),
    ]
    for fn, msg in cases:
        with pytest.raises(ValueError, match=msg):
            ml.MixtureLoader(cfg_with(fn)).global_batch(0)
    gap = Corpus(tmp_path_factory.mktemp("bn"), split_rows=SPLIT + [("bn", "ind-bn-fw2", 1.0)])
    with pytest.raises(ValueError, match="ind-bn-fw2"):
        ml.MixtureLoader(gap.config())
    assert any("ind-bn-fw2" in n for n in ml.MixtureLoader(gap.config(missing="renormalise")).notes)
    wrong_lang = Corpus(tmp_path_factory.mktemp("lang"),                 # a Tamil pack filed under hi
                        split_rows=[("hi", "ind-hi-fw2 ind-hi-hplt ind-hi-sangraha-s ind-ta-sangraha-v", 5.0)])
    with pytest.raises(ValueError, match="lists pack ind-ta-sangraha-v under hi, but its manifests say language ta"):
        ml.MixtureLoader(wrong_lang.config())
    unlisted = Corpus(tmp_path_factory.mktemp("unlisted"),                # a matching pack left out of the split
                      split_rows=[("hi", "ind-hi-fw2 ind-hi-hplt", 5.0)] + SPLIT[1:])
    with pytest.raises(ValueError, match=r"packs \['ind-hi-sangraha-s'\] match select .* not in indic_share.csv"):
        ml.MixtureLoader(unlisted.config())
    assert any("ind-hi-sangraha-s" in n and "not in the split" in n
               for n in ml.MixtureLoader(unlisted.config(missing="renormalise")).notes)

    base = ml.MixtureLoader(corpus.config())                 # packing and specials change the config fingerprint ...
    for kw in ({"pool": 8}, {"min_windows": 16}, {"span_batches": [1, 4]}, {"max_wait_batches": 4}):
        assert ml.MixtureLoader(with_packing(corpus.config(), **kw)).config_sha256 != base.config_sha256, kw
    specials = ml.MixtureLoader(cfg_with(lambda c: c["shards"].update(bos_id=7, pad_id=9)))
    assert specials.config_sha256 != base.config_sha256
    fast = ml.MixtureLoader(cfg_with(lambda c: c["runtime"].update(snapshot_every=1, max_open_shards=2)))
    assert fast.config_sha256 == base.config_sha256                                      # ... runtime values do not
    for n in (0, 7, 3, 12):
        assert torch.equal(fast.global_batch(n), base.global_batch(n)) and len(fast._mmaps) <= 2
    special = ml.MixtureLoader(cfg_with(lambda c: c["shards"].update(bos_id=7, pad_id=9)))
    b, layout = special.global_batch(0), special.layout(0)
    j = int(np.nonzero(layout.off == 0)[0][0])
    assert b[int(layout.row[j]), 0, int(layout.col[j])] == 7 and (b[:, 0][b[:, 3] == 0] == 9).all()


# ---- sources, shards, log, repo files ------------------------------------------------------------------------------

def _sources_file(tmp_path, rows):
    path = tmp_path / "approved_inputs.json"
    path.write_text(json.dumps({"name": "test", "packs": rows}))
    return path


def test_sources_from_the_manifest_and_the_sources_file(tmp_path):
    c = Corpus(tmp_path / "c", sources={"math-web": "hub/math"})
    rows = [{"pack_id": "ind-hi-fw2", "source": "HuggingFaceFW/fineweb-2"},
            {"pack_id": "ind-ta-sangraha-v", "source": "HuggingFaceFW/fineweb-2"},
            {"pack_id": "math-web", "source": "hub/math"},
            {"pack_id": "not-in-this-shard-set", "source": "x"}]
    path = _sources_file(tmp_path, rows)
    loader = ml.MixtureLoader(dict(c.config(), sources_file=str(path)))
    assert loader.sources["ind-hi-fw2"] == loader.sources["ind-ta-sangraha-v"] == "HuggingFaceFW/fineweb-2"
    assert loader.sources["math-web"] == "hub/math" and loader.sources["en-web"] == "en-web"
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    assert loader.header()["sources_file"] == {"name": path.name, "sha256": sha}
    clash = _sources_file(tmp_path, rows[:2] + [{"pack_id": "math-web", "source": "hub/other"}])
    with pytest.raises(ValueError, match="in its manifest"):
        ml.MixtureLoader(dict(c.config(), sources_file=str(clash)))
    twice = _sources_file(tmp_path, rows + [{"pack_id": "ind-hi-fw2", "source": "y"}])
    with pytest.raises(ValueError, match="two sources"):
        ml.MixtureLoader(dict(c.config(), sources_file=str(twice)))
    second = c.root / "en-web-train-000001.json"                 # one shard of a pack names another source
    second.write_text(json.dumps(json.loads(second.read_text()) | {"source_id": "hub/elsewhere"}))
    with pytest.raises(ValueError, match="disagree on source_id"):
        ml.MixtureLoader(c.config())


def test_shard_checks(tmp_path):
    Corpus(tmp_path, extra_split="en-web")
    shards = read_shards(tmp_path, P1536_SHA256, EOS_ID)
    assert all(s.split == "train" for s in shards)
    sha = manifest_sha256(shards)
    path = tmp_path / "en-web-train-000000.json"
    m = json.loads(path.read_text())
    path.write_text(json.dumps(dict(m, payload_bytes=m["payload_bytes"] + 4)))
    with pytest.raises(ValueError, match="payload_bytes"):
        read_shard(path, P1536_SHA256, EOS_ID)
    path.write_text(json.dumps(dict(m, tokenizer_sha256="0" * 64)))
    with pytest.raises(ValueError, match="tokenizer"):
        read_shard(path, P1536_SHA256, EOS_ID)
    path.write_text(json.dumps(dict(m, payload_sha256="f" * 64)))
    assert manifest_sha256(read_shards(tmp_path, P1536_SHA256, EOS_ID)) != sha
    with pytest.raises(ValueError, match="payload_sha256"):
        read_shard(path, P1536_SHA256, EOS_ID, verify="full")
    path.write_text(json.dumps(dict(m, payload_uri="renamed.bin")))           # a wrong local name: no fallback
    with pytest.raises(ValueError, match="is not next to the manifest"):
        read_shard(path, P1536_SHA256, EOS_ID)
    path.write_text(json.dumps(dict(m, payload_uri="s3://bucket/en-web-train-000000.bin")))   # remote: local copy
    assert read_shard(path, P1536_SHA256, EOS_ID).bin_path.name == "en-web-train-000000.bin"
    path.write_text(json.dumps(m))
    bad = np.load(tmp_path / "en-web-train-000000.idx.npy")
    bad[1] -= 1                                                     # a doc boundary off by one: no EOS there
    np.save(tmp_path / "en-web-train-000000.idx.npy", bad)
    path.write_text(json.dumps(dict(m, index_sha256=hashlib.sha256(
        (tmp_path / "en-web-train-000000.idx.npy").read_bytes()).hexdigest())))
    with pytest.raises(ValueError, match="EOS"):
        read_shard(path, P1536_SHA256, EOS_ID)


def test_composition_log(corpus, tmp_path):
    log = tmp_path / "comp.jsonl"
    loader = ml.MixtureLoader(corpus.config(), log_path=log)
    batches = [loader.next() for _ in range(4)]
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert "batch" not in lines[0] and lines[0]["manifest"] == loader.manifest
    assert all("batch" in x for x in lines[1:])
    assert lines[0]["packing"] == PACKING and lines[0]["byte_table"]["name"] == "bytes.npz"
    assert [x["batch"] for x in lines[1:]] == [0, 1, 2, 3]
    assert [x["batch_sha256"] for x in lines[1:]] == [ml.batch_sha256(b) for b in batches]
    assert set(lines[1]["by_pack"]) == set(lines[1]["by_pack_bytes"]) == set(loader.packs)   # every pack, zeros too
    assert sum(lines[1]["by_pack"].values()) + lines[1]["padding"] == 8 * 64
    for line, b in zip(lines[1:], batches):                          # bytes per pack: the batch's byte_lengths
        layout = loader.layout(line["batch"])
        want = dict.fromkeys(loader.packs, 0)
        for j in range(len(layout.length)):
            r, c, m = int(layout.row[j]), int(layout.col[j]), int(layout.length[j])
            want[loader.packs[int(layout.pack[j])]] += int(b[r, 2, c:c + m].sum())
        assert line["by_pack_bytes"] == want and line["bytes"] == int(b[:, 2].sum())
        assert line["doc_starts"] <= line["docs"] <= line["pieces"]
    loader._log.close()                                               # the first writer is done
    with pytest.raises(ValueError, match="another manifest or config"):
        ml.MixtureLoader(corpus.config(seed=99), log_path=log)


def test_repo_config_files_parse():
    configs = Path(ml.__file__).resolve().parents[2] / "configs" / "mixture"
    for name in ("weights_equal.yaml", "weights_skewed.yaml"):
        data = yaml.safe_load((configs / name).read_text())
        assert set(data["lanes"]) == {"code", "code-adjacent", "english", "math", "science"}
        (entry,) = data["always_on"]
        assert entry["select"] == {"lane": "indic"} and entry["share"] == 0.08
        assert (configs / entry["split_csv"]).is_file()
    cfg = yaml.safe_load((configs / "stage1_placeholder.yaml").read_text())
    assert set(cfg) <= mixture_config.CONFIG_KEYS and set(cfg["shards"]) == mixture_config.SHARD_KEYS
    m, info = mixture_config.read_sources_file(cfg["sources_file"], configs)
    assert len(m) == 38 and len(set(m.values())) == 14 and info["name"] == "approved_inputs.json"
    assert (configs / cfg["byte_table"]).is_file()


def test_production_start_token_is_eos():
    """TSAI, 3 Dec rule: every document starts with one EOS (130822); its final EOS is a scored target. The key
    stays `bos_id` (it names the first input of a doc), its production value is the EOS id."""
    configs = Path(ml.__file__).resolve().parents[2] / "configs" / "mixture"
    cfg = yaml.safe_load((configs / "stage1_placeholder.yaml").read_text())
    assert cfg["shards"]["bos_id"] == cfg["shards"]["eos_id"] == EOS_ID


def test_every_doc_starts_with_eos_and_its_final_eos_is_scored(tmp_path):
    """With bos_id = EOS: the first input of each doc is EOS, its last target is EOS, and EOS counts 0 bytes.

    Admin (5 Dec): one 130822 per document, no more. The first document of a batch begins with exactly
    one 130822, and a document is never preceded by two (no second start token on top of the shard)."""
    c = Corpus(tmp_path / "c", rng=Fixed([5, 16, 17, 30]))
    cfg = c.config(rows=4, seq_len=16)
    assert cfg["shards"]["bos_id"] == cfg["shards"]["eos_id"] == EOS_ID
    loader = ml.MixtureLoader(cfg)
    assert loader.bos == loader.eos == EOS_ID
    starts = ends = 0
    first_batch_start = None
    for n in range(6):
        batch = loader.global_batch(n)
        check_pieces(c, batch, loader, n)
        layout = loader.layout(n)
        for j in range(len(layout.length)):
            doc = c.docs[loader.packs[int(layout.pack[j])]][int(layout.doc[j])]
            r, col, off, m = (int(v[j]) for v in (layout.row, layout.col, layout.off, layout.length))
            if off == 0:
                starts += 1
                assert batch[r, 0, col].item() == EOS_ID                      # first input of the doc
                # Exactly one start token for this document: the next input in the piece is not a second 130822.
                if m >= 2:
                    assert batch[r, 0, col + 1].item() != EOS_ID, (
                        "document begins with two 130822 start tokens")
                # A document is never preceded by two 130822 inputs on the same row.
                if col >= 2:
                    assert not (batch[r, 0, col - 2].item() == EOS_ID
                                and batch[r, 0, col - 1].item() == EOS_ID), (
                        "document is preceded by two 130822")
                if first_batch_start is None and n == 0:
                    first_batch_start = (r, col, m)
            if off + m == len(doc):
                ends += 1
                assert batch[r, 1, col + m - 1].item() == EOS_ID              # final EOS is a target
                assert batch[r, 2, col + m - 1].item() == 0                   # and counts 0 bytes
    assert starts and ends
    assert first_batch_start is not None
    r0, col0, m0 = first_batch_start
    batch0 = loader.global_batch(0)
    assert batch0[r0, 0, col0].item() == EOS_ID
    if m0 >= 2:
        assert batch0[r0, 0, col0 + 1].item() != EOS_ID                      # first doc of batch: exactly one


def test_a_resume_from_the_old_start_token_is_refused(corpus):
    """A state saved with the old bos_id (130725) is refused by a loader with bos_id = EOS: bos_id is in
    config_sha256, so the change is caught, not accepted silently."""
    old = corpus.config()
    old["shards"]["bos_id"] = 130725
    new = corpus.config()
    assert new["shards"]["bos_id"] == EOS_ID
    st = _state_at(old, 3)
    with pytest.raises(ValueError, match=r"config differs from this loader's.*bos_id"):
        ml.MixtureLoader(new).load_state_dict(st)
    ml.MixtureLoader(new).load_state_dict(_state_at(new, 3))                 # the same config resumes


def test_index_cache_gives_the_same_batches_and_rechecks_changed_shards(corpus, tmp_path_factory):
    """runtime.index_cache_dir: shard checks, doc tables and epoch orders built once, then memory-mapped; batches
    are the same as without it; a shard file changed after caching is checked again."""
    cache = tmp_path_factory.mktemp("cache")
    plain = ml.MixtureLoader(corpus.config())
    cfg = corpus.config()
    cfg["runtime"]["index_cache_dir"] = str(cache)
    first, second = ml.MixtureLoader(cfg), ml.MixtureLoader(cfg)
    for n in (0, 7, 30):
        assert torch.equal(first.global_batch(n), plain.global_batch(n))
        assert torch.equal(second.global_batch(n), plain.global_batch(n))
    assert first.config_sha256 == plain.config_sha256                     # the cache is not part of the config
    assert len(list((cache / "verified").iterdir())) == len(list(corpus.root.glob("*-train-*.json")))
    assert isinstance(second.tables["en-web"].length, np.memmap)
    assert any((cache / "epochs").iterdir())
    if os.name != "posix":                    # Windows cannot rewrite a file the loaders above still map
        return
    path = corpus.root / "en-web-train-000000.bin"                        # break a doc end after caching
    data = bytearray(path.read_bytes())
    data[-4:] = (5).to_bytes(4, "little")
    path.write_bytes(bytes(data))
    with pytest.raises(ValueError, match="does not end with EOS"):
        ml.MixtureLoader(cfg)


def test_composition_log_one_writer_no_duplicates_after_resume_and_crash(corpus, tmp_path):
    log = tmp_path / "comp.jsonl"
    a = ml.MixtureLoader(corpus.config(), log_path=log)
    for _ in range(4):
        a.next()
    with pytest.raises(ValueError, match="another process .* writes this log"):
        ml.MixtureLoader(corpus.config(), log_path=log)               # a second live writer (here: same pid)
    st = a.state_dict()
    a._log.close()
    with log.open("a") as f:                                          # a crash in the middle of a line
        f.write('{"batch": 4, "tok')
    b = ml.MixtureLoader(corpus.config(), log_path=log)              # resume one batch earlier than the log
    b.load_state_dict(dict(_state_at(corpus.config(), 3)))
    for _ in range(3):
        b.next()
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert [x.get("batch") for x in lines] == [None, 0, 1, 2, 3, 4, 5]   # no partial line, batch 3 not twice
    assert st["position"] == 4


def _break_table(cache):
    f = next((cache / "tables").glob("*.length.npy"))
    f.write_bytes(f.read_bytes()[:-16])                                   # truncated


def _garble_table(cache):
    next((cache / "tables").glob("*.start.npy")).write_bytes(b"not a npy")


def _short_epoch(cache):
    np.save(next((cache / "epochs").glob("*.cum.npy")), np.arange(5, dtype=np.int64))   # once hung the loader


def _read_only(cache):
    import shutil
    shutil.rmtree(cache)
    cache.mkdir()
    cache.chmod(0o555)


@pytest.mark.parametrize("damage", [_break_table, _garble_table, _short_epoch, _read_only])
def test_stale_or_broken_index_cache_is_rebuilt_not_used(corpus, tmp_path, damage):
    """A cache file that is truncated, not a .npy, of the wrong shape, or a cache folder that cannot be written:
    the loader warns, rebuilds (or runs without the cache) and gives the batches of an uncached loader."""
    if damage is _read_only and (os.name != "posix" or os.geteuid() == 0):
        pytest.skip("root (or Windows) can write a read-only folder")
    want = [ml.batch_sha256(ml.MixtureLoader(corpus.config()).global_batch(n)) for n in range(12)]
    cfg = corpus.config()
    cfg["runtime"]["index_cache_dir"] = str(tmp_path / "cache")
    ml.MixtureLoader(cfg).global_batch(11)
    damage(tmp_path / "cache")
    with pytest.warns(UserWarning, match="index cache"):
        got = [ml.batch_sha256(ml.MixtureLoader(cfg).global_batch(n)) for n in range(12)]
    assert got == want
    (tmp_path / "cache").chmod(0o755)


def test_index_cache_written_by_other_code_is_not_read(corpus, tmp_path, monkeypatch):
    """A loader whose code orders documents differently must not read the old order from the cache: then a rank
    with the cache and a rank without it would get different data."""
    cfg = corpus.config()
    cfg["runtime"]["index_cache_dir"] = str(tmp_path / "cache")
    ml.MixtureLoader(cfg).global_batch(11)                                # the cache, by the code as it is
    from dataio.mixture import shards as sh
    monkeypatch.setattr(sh, "CODE_SHA", "other code")                     # what a code change does to the keys
    monkeypatch.setattr(ml, "permutation", lambda n, key: np.argsort(np.random.Philox(key=key).random_raw(n))[::-1])
    cached = [ml.batch_sha256(ml.MixtureLoader(cfg).global_batch(n)) for n in range(12)]
    plain = [ml.batch_sha256(ml.MixtureLoader(corpus.config()).global_batch(n)) for n in range(12)]
    assert cached == plain


@pytest.mark.parametrize("trust_markers", [True, False])
def test_index_cache_rechecks_a_shard_rewritten_with_its_mtime_put_back(corpus, tmp_path, monkeypatch,
                                                                         trust_markers):
    """POSIX: the marker key changes (ctime, inode). Without trusted markers (as on Windows) the shard is checked
    at every start anyway."""
    if os.name != "posix":
        pytest.skip("needs POSIX file times; on Windows markers are not trusted (TRUST_MARKERS False)")
    from dataio.mixture import shards as sh
    monkeypatch.setattr(sh, "TRUST_MARKERS", trust_markers)
    cfg = corpus.config()
    cfg["runtime"]["index_cache_dir"] = str(tmp_path / "cache")
    ml.MixtureLoader(cfg)
    path = corpus.root / "en-web-train-000000.bin"
    st = path.stat()
    data = bytearray(path.read_bytes())
    data[-4:] = (5).to_bytes(4, "little")
    path.write_bytes(bytes(data))
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    with pytest.raises(ValueError, match="does not end with EOS"):
        ml.MixtureLoader(cfg)


def test_log_lock_without_a_process_check_refuses_instead_of_probing(corpus, tmp_path, monkeypatch):
    """Where a process cannot be tested safely (Windows: os.kill(pid, 0) terminates it), a left-over lock is
    refused with the remove-it message, and os.kill is never called."""
    log = tmp_path / "comp.jsonl"
    log.with_name(log.name + ".lock").write_text(f"999999@{socket.gethostname()}")   # a pid that does not exist
    monkeypatch.setattr(ml, "CAN_PROBE_PIDS", False)                         # as on Windows
    monkeypatch.setattr(ml.os, "kill", lambda *a: pytest.fail("os.kill called"))
    with pytest.raises(ValueError, match="remove comp.jsonl.lock if that run is gone"):   # the log itself (the
        ml.CompositionLog(log, {"manifest": "m", "config_sha256": "c"})       # loader refuses even earlier there)
    monkeypatch.undo()
    ml.MixtureLoader(corpus.config(), log_path=log)._log.close()        # POSIX: the stale lock is cleared


def test_windows_refuses_the_cache_and_the_log_at_start(corpus, tmp_path, monkeypatch):
    """As on Windows (no safe pid probe): index_cache_dir or log_path stop the loader before either is touched; a
    plain loader still runs."""
    monkeypatch.setattr(ml, "CAN_PROBE_PIDS", False)
    cfg = corpus.config()
    cfg["runtime"]["index_cache_dir"] = str(tmp_path / "cache")
    with pytest.raises(ValueError, match="not supported on Windows"):
        ml.MixtureLoader(cfg)
    assert not (tmp_path / "cache").exists()
    with pytest.raises(ValueError, match="not supported on Windows"):
        ml.MixtureLoader(corpus.config(), log_path=tmp_path / "comp.jsonl")
    assert not list(tmp_path.glob("comp.jsonl*"))
    assert ml.MixtureLoader(corpus.config()).global_batch(0).shape[1] == 5
