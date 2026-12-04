"""The mixture loader command line: data and weights resolve into one config; show, summary and same run."""
from __future__ import annotations

import json

import pytest
import yaml

from dataio.mixture import __main__ as cli
from test_mixture_loader import LANES, PACKING, RUNTIME, SPECIALS, Corpus


def _weights(c, tmp_path):
    path = tmp_path / "w.yaml"
    path.write_text(yaml.safe_dump({"lanes": LANES, "always_on": c.always_on()}))
    return path


def _base(tmp_path):
    path = tmp_path / "base.yaml"
    path.write_text(yaml.safe_dump({"seed": 7, "stages": [{"from_batch": 0, "seq_len": 64, "rows": 8}],
                                    "byte_table": str(tmp_path / "c" / "bytes.npz"), "packing": PACKING,
                                    "runtime": RUNTIME,
                                    "shards": {"split": "train", "verify": "size", "missing": "error", **SPECIALS},
                                    "caps": {"max_source_passes": 3}}))
    return path


def test_actions_run_on_a_shard_folder(tmp_path, capsys):
    """show, summary and same on a shard folder, with one manifest's lane fixed from its domain (--fix-lanes)."""
    c = Corpus(tmp_path / "c")
    m = next(p for p in sorted(c.root.glob("*.json")) if "en-web" in p.name)
    m.write_text(json.dumps(json.loads(m.read_text()) | {"capability_lane": "general_language"}))
    args = ["--data", str(c.root), "--weights", str(_weights(c, tmp_path)), "--config", str(_base(tmp_path)),
            "--fix-lanes", "general_language", "--batches", "6", "--work", str(tmp_path / "work")]
    assert cli.main(["show"] + args) == 0
    out = capsys.readouterr().out
    assert "fix-lanes: 1 manifests" in out and "batch 0: 8 rows x 64 tokens" in out and "always on indic" in out
    fixed = tmp_path / "work" / "fixed_lanes"
    assert json.loads((fixed / m.name).read_text())["capability_lane"] == "english"
    assert (fixed / m.name.replace(".json", ".bin")).is_symlink()
    kept = m.read_text()
    m.write_text(json.dumps({k: v for k, v in json.loads(kept).items() if k != "domain"}))
    with pytest.raises(SystemExit, match="no domain to take"):
        cli.fix_lanes(c.root, tmp_path / "nodomain", "general_language")
    m.write_text(kept)
    cfg = yaml.safe_load((tmp_path / "work" / "config.yaml").read_text())
    assert cfg["shards"]["roots"] == [str(fixed)] and cfg["shards"]["missing"] == "error"   # no --allow-missing
    assert cfg["runtime"]["index_cache_dir"] == str(tmp_path / "work" / "index-cache")
    assert cli.main(["summary"] + args) == 0
    assert '"manifest"' in capsys.readouterr().out
    assert cli.main(["same"] + args) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") >= 4 and "FAIL" not in out
    assert cli.main(["caps", "--total-batches", "5"] + args) == 0
    assert "PASS 5 batches" in capsys.readouterr().out
    assert cli.main(["caps", "--total-batches", "10000000"] + args) == 1          # max_source_passes 3 stops it
    out = capsys.readouterr().out
    assert "FAIL 10000000 batches: a cap stops the run at batch" in out and "at 3 passes" in out
    assert cli.main(["caps"] + args) == 2                                      # no --total-batches, none in config
    assert "caps needs a batch count" in capsys.readouterr().err


def test_shape_override_drops_bounds(tmp_path, capsys):
    """Bounds are measured at the config's batch shape: --seq-len / --rows drop them, with a note."""
    c = Corpus(tmp_path / "c")
    base = _base(tmp_path)
    base.write_text(yaml.safe_dump(yaml.safe_load(base.read_text())
                                   | {"bounds": {"on_violation": "error", "lanes": {}, "always_on": {}}}))
    args = ["--data", str(c.root), "--weights", str(_weights(c, tmp_path)), "--config", str(base),
            "--work", str(tmp_path / "work")]
    assert cli.main(["show", "--seq-len", "32"] + args) == 0
    assert "note: bounds dropped" in capsys.readouterr().out
    assert "bounds" not in yaml.safe_load((tmp_path / "work" / "config.yaml").read_text())


def format_pieces(doc, seq_len, lengths, bos=130822, eos=130822):
    """#890's piece rule for one stored doc (tokens end with EOS), written from Team 5's note (section 2)."""
    doc = [int(t) for t in doc]
    return [{"input_ids": [bos if s == 0 else doc[s - 1]] + doc[s:s + seq_len][:-1],
             "targets": doc[s:s + seq_len],
             "byte_lengths": [0 if t == eos else int(lengths[t]) for t in doc[s:s + seq_len]],
             "pos_ids": list(range(len(doc[s:s + seq_len])))} for s in range(0, len(doc), seq_len)]


@pytest.mark.parametrize("sid, pack, first", [("en-web-train-000001", "en-web", 40),       # 2nd shard: numbers restart
                                              ("ind-ta-sangraha-v-train-000000", "ind-ta-sangraha-v", 0)])  # small pack
def test_pieces_dump_matches_the_890_rule(tmp_path, sid, pack, first):
    import numpy as np
    from test_mixture_loader import byte_lengths
    c = Corpus(tmp_path / "c")
    args = ["--data", str(c.root), "--weights", str(_weights(c, tmp_path)), "--config", str(_base(tmp_path)),
            "--seq-len", "16", "--rows", "8", "--batches", "40", "--shard", sid, "--work", str(tmp_path / "work")]
    assert cli.main(["pieces"] + args) == 0
    got = json.loads((tmp_path / "work" / "pieces.json").read_text())
    docs = c.docs[pack][first:]
    lengths = byte_lengths(np.arange(131072))
    seen = sorted({p["doc"] for p in got})
    assert len(seen) >= 2
    for d in seen:
        mine = sorted((p for p in got if p["doc"] == d), key=lambda p: p["piece"])
        want = format_pieces(docs[d], 16, lengths)
        assert [{k: p[k] for k in want[0]} for p in mine] == want, d
