# Mixture loader (G6, Lab 5 Task 2)

`dataio/mixture/` reads shard-v1 shards and gives each training step a batch of full rows in Team 5's packed-row
format (#890), with chosen data held at a set share of every batch (8% native Indic in this run; worst batch
0.07 points off on the sample, and every lane checked against a per-batch bound), caps per source, and a state that
resumes the same data at any world size.

Run every command from `teams/06-performance` with `PYTHONPATH=$PWD`.

Platforms: Linux (training) and macOS (development). Windows is not supported: there the loader refuses at start
if `runtime.index_cache_dir` or `log_path` is set (`ValueError`), before the cache or the log lock is touched
(Windows `ctime` does not change on a rewrite, so a cache marker could skip a rewritten shard, and `os.kill(pid, 0)`
terminates a process there). A plain loader without either still runs, for tests.

## 1. Look at the data

```bash
python -m dataio.mixture --data synthetic --weights skewed --allow-missing    # batch 0 of synthetic shards
python -m dataio.mixture --data <shard dir> --weights equal --allow-missing  # batch 0 of real shards
python -m dataio.mixture --data <shard dir> --weights equal --allow-missing summary   # shares, caps, sources
```

- `--weights`: `equal`, `skewed` (both in `configs/mixture/`) or a weights file.
- `--allow-missing`: drop packs or lanes the shards lack, and packs an always-on split CSV does not list (listed in
  the notes); without it both are an error. Synthetic shards follow Team 1's approved inputs, which have 7 Indic
  packs `indic_share_v1.csv` does not list, so synthetic runs need it until Team 2's v2.
- `--fix-lanes general_language`: for the sample-v0 shards, whose manifests say `general_language` for English and
  Indic (the shard spec says `english` / `indic`); the lane is taken from the manifest's `domain`.
- `--seq-len N --rows R`: another batch shape. `--config`: another base config (default `stage1_placeholder.yaml`).
- `--work DIR`: where the resolved config, cache and outputs go (default: one reused folder per set of arguments).

## 2. Check it

```bash
python -m dataio.mixture --data <shards> --weights equal --allow-missing same     # determinism, PASS / FAIL
python -m dataio.mixture --data <shards> --weights equal --allow-missing proofs   # contract, resume, shares
python -m dataio.mixture --data <shards> --weights equal --allow-missing --seq-len 2048 --rows 32 \
    --shard en-fineweb-edu-train-000000 pieces                                     # pieces for Team 5's check
python ../05-architecture/lab5/packed_rows/piece_check.py --shard <shards>/en-fineweb-edu-train-000000.bin \
    --byte-table ../04-ke2/results/tables/p1536-s0/raw_table_P32.npz --seq-len 2048 --check <work>/pieces.json
```

| Command | Checks | Output |
|---|---|---|
| `same` | two processes (other hash seeds) give the same batches; random access = reading in order; 2 and 4 ranks rebuild the same global batch; resume at batch N/2 continues the same | one PASS / FAIL line each |
| `proofs` | Team 7's `loader_contract.py` (its CLI and world 1, 2, 4); resume in new processes at the same world and 4 -> 2, 2 -> 4; every always-on entry within 0.25 points of its share in every batch | `<work>/proofs/proofs.json`, `composition.jsonl` |
| `pieces` + `piece_check.py` | every piece of a shard's docs matches the #890 rule built from the shard alone | `document N: matches` per doc |
| `caps --total-batches N` | exact: every batch up to N can be laid out within the caps (replays the plan, no token reads; seconds per 1,000 batches). Run it once before a long run; without `--total-batches` it uses the config's `total_batches` (neither: exit 2) | PASS, or FAIL with the batch and cap that stop the run; exit 1 |

Team 7's contract on its own: `G6_MIXTURE_CONFIG=<config.yaml> python ../07-infrastructure/ckpt/loader_contract.py
--factory dataio.mixture:make_loader`.

Always-on share per batch, from any composition log:

```python
import json
lines = [json.loads(x) for x in open("<work>/proofs/composition.jsonl")]
for x in lines[1:]:                                           # line 0 is the header
    for name, v in x["always_on"].items():
        print(x["batch"], name, f"{v['share']:.4%} (target {v['target']:.2%})")
```

A row as text (the tokenizer is not needed: Team 4's byte table holds each token's bytes):

```python
import numpy as np
from dataio.mixture import MixtureLoader, fields
loader = MixtureLoader("<work>/config.yaml")
f = fields(loader.global_batch(0))
t = np.load("../04-ke2/results/tables/p1536-s0/raw_table_P32.npz")
text = b"".join(t["bytes"][i, :t["lengths"][i]].tobytes() for i in f["targets"][0].tolist() if i >= 0)
print(text.decode("utf8", "replace")[:500])
```

## 3. Use it in training

```python
from dataio.mixture import MixtureLoader, fields

loader = MixtureLoader(config_path, dp_rank=dp_rank, dp_world=dp_world)   # the data-parallel rank and world
if resuming:
    loader.load_state_dict(checkpoint["loader"])        # refuses a state it cannot continue exactly
for step in range(steps):
    f = fields(loader.next())                          # this rank's rows of the next global batch
    # f["input_ids"], f["targets"], f["byte_lengths"]: int64 [rows, L]; f["doc_ids"], f["pos_ids"]: int32
    mask = causal & (f["doc_ids"][:, :, None] == f["doc_ids"][:, None, :])  # a piece sees only itself
    logits = model(f["input_ids"], pos_ids=f["pos_ids"], mask=mask)        # positions restart per piece
    loss_sum = F.cross_entropy(logits.flatten(0, 1), f["targets"].flatten(), ignore_index=-100, reduction="sum")
    bits_per_byte = loss_sum / (math.log(2) * f["byte_lengths"].sum())   # padding and EOS carry 0 bytes
    ...
    if checkpoint_now:
        save({"model": ..., "optimizer": ..., "loader": loader.state_dict()})   # about 1 KB of JSON
```

- One row is several pieces end to end; a piece is a window of at most L targets of one document. Its first input
  is the start token (`bos_id`; EOS 130822 in production, TSAI's 3 Dec rule) at a document start, else the token
  before the window; EOS is the document's last target
  (byte length 0). The rest of a row is padding: input PAD, target -100, bytes 0, doc_id 0, pos_id 0.
- Pass the data-parallel rank and world, not the global rank: every GPU of one model replica gets the same rows.
  The rows of a batch must divide by the world size.
- `state_dict()` is the same on every rank (one global ledger); a resume at another world size continues the same
  global batch. The trainer must give the Checkpointer the loader (or forward next / add_skip / state_dict /
  load_state_dict / manifest to it).
- Composition log, one process: `MixtureLoader(cfg, log_path=...)`. Several processes: pass `dp_group=` (the
  data-parallel process group) and the same `log_path` on every rank. Each rank hashes only its own rows and sends
  the row hashes and bytes per pack; rank 0 combines them and writes the line: `rows_sha256` (sha256 over the
  rows' sha256 digests in global row order, the same value a single process writes) and no `batch_sha256` (no
  rank holds the whole batch). `log_path` on some ranks only is refused at start. Without `dp_group`, give
  `log_path` to the global rank 0 only; it then builds the whole global batch for the log every step.
  `next_batch_id()` is unchanged: sha256 of the whole global batch, as Team 7's contract needs. Use a CPU group,
  `dist.new_group(backend="gloo")` over the data-parallel ranks: the hashes are Python objects, which an NCCL
  group would copy through the GPU every step (and NCCL needs `torch.cuda.set_device` before the loader is built,
  since the start check is a collective too). The gather is a collective: an error on one rank only (a bad shard
  in its rows) stops that rank before it, and the others wait in it until the launcher (torchrun) stops them or
  the group times out. Errors from the layout (`CapReached`, `ShareOutOfBounds`) happen on every rank alike.
- Prefetch: `runtime.prefetch: 1` builds the next batch in a thread while the step trains. The batches, batch ids
  and state are the same as without it (the state counts the batches `next()` returned, not the one being built).
  An error while building ahead (a bad shard, `CapReached`) is raised by `next()` at that batch, with the position
  unchanged; asking again builds it again. The re-raised error keeps its type and message, with a note
  saying it was raised while building that batch in the prefetch thread. `load_state_dict` and `add_skip` drop the batch built ahead. Call
  `loader.close()` (or use `with MixtureLoader(...) as loader`) to stop the thread.

Before a main run (part of the job request's preflight):

1. Set `total_batches` in the mixture config to the trainer's planned steps. Start-up then warns early if a cap
   may stop the run sooner (an estimate, no replay). With `total_batches: null` there is no check at start.
2. Run the exact check and go only on PASS (exit 0); attach its output to the job request:
   `python -m dataio.mixture --data <shards> --weights <weights> --config <mixture config> caps --total-batches N`.
   FAIL (exit 1) names the batch and the cap that stop the run. Without it, a run that reaches a cap stops there:
   `next()` raises `CapReached` at that batch, and a restart stops at the same batch again.

## 4. Config

`configs/mixture/stage1_placeholder.yaml` is the full example; every key is required (no defaults in code) and an
unknown key is refused.

| Section | Keys | Changes the batches |
|---|---|---|
| `seed` | | yes |
| `shards` | `roots`, `split`, `tokenizer_sha256`, `eos_id`, `bos_id`, `pad_id`, `verify` (`size` / `full`), `missing` (`error` / `renormalise`) | ids yes; the rest select and check |
| `stages` | `[{from_batch, seq_len, rows}]`; a later stage may be added on resume | yes |
| `weights` | `{file: ...}` or inline `{lanes, always_on}` | yes |
| `byte_table` | Team 4's raw byte table (bytes per token id) | yes (byte_lengths) |
| `packing` | `pool`, `always_on: {min_windows, max_windows, span_batches, max_wait_batches}` | yes |
| `runtime` | `snapshot_every`, `max_open_shards`, `resume_check_batches`, `index_cache_dir`; optional `prefetch` (0 or 1, default 0) | no |
| `caps` | `max_source_passes`, `max_dataset_epochs`, `prior_epochs` (optional), `allow_change_on_resume` (optional, default false) | the stop point; saved in the state, and a resume with other caps is refused unless `allow_change_on_resume: true` |
| `sources_file`, `total_batches` | optional | no |
| `bounds` | optional: `on_violation` (`warn` / `error`), `lanes {lane: points}`, `always_on {name: points}`; one bound per lane read (except a lane that is exactly an always-on entry) and per always-on entry | no |
| `drop_list` | optional: `{file, unmatched}` (`error` / `warn`); documents left out (section 10) | yes, when it drops a document |

Weights file:

```yaml
lanes: {code: 1, code-adjacent: 1, english: 1, math: 1, science: 1}   # the rest of each batch, by weight
always_on:                                   # held at this share of EVERY batch's real tokens; 0, 1 or more entries
  - name: indic
    select: {lane: indic}                    # or {language: es} or {packs: [math-finemath, math-megamath]}
    share: 0.08
    split_csv: ../../../02-data-b/mix/indic_share_v1.csv    # optional: split by language inside the entry
```

Per-batch bounds. The always-on share is set per batch (worst 0.07 points on sample-v0 at 32 x 4096). The other
lanes are held over the run, not per batch: a batch is whole windows, so on sample-v0 at 32 x 4096 a lane's batch
share was up to 5.3 points off its target (40 batches, equal and skewed weights; 4.3 on synthetic data), and the
run share within 0.03 points. `bounds` turns this into a check: `next()` computes each lane's and always-on entry's
share of the batch's real tokens from the layout (no token reads, the same on every rank), and outside a bound it
warns (rank 0) or, with `on_violation: error`, raises `ShareOutOfBounds` with the position unchanged. The example
config sets 8 points per lane and 0.25 for always-on entries, measured at 32 x 4096; smaller batches swing more, so
the CLI drops `bounds` (with a note) when `--seq-len` or `--rows` changes the shape. A lane whose packs are exactly
an always-on entry's (the `indic` lane here) is checked once, by its `bounds.always_on` value; a `bounds.lanes`
value for it is refused. Bounds do not change the batches and are not in `config_sha256`.

`on_violation: error` is a hard stop: the batches are deterministic, so a restart (or a supervisor retry) stops at
the same batch again. To go on, resume with `warn` or a looser bound (bounds are not in `config_sha256`, so the
saved state still loads); `add_skip(1)` passes only that one batch.

Packing values and special ids are part of `config_sha256`, so a saved run resumes only with the same values;
`runtime` values can change at any time. `index_cache_dir` (a folder shared by the ranks of a node) makes the
shard checks, document tables and epoch orders a one-time cost: start-up on the 41 sample shards goes from about
6 s to 0.05 s.

## 5. When something is wrong

| Situation | What the loader does |
|---|---|
| Resume with another seed, weights or packing value | `ValueError: the saved run's config differs from this loader's: seed: 1234 -> 99` (names each change) |
| Resume on another shard set | `ValueError: state manifest ... is not this loader's shard list ...` |
| Resume on code, libraries or a config that lay batches out differently | `ValueError: this loader lays out batch N differently from the saved run ...` |
| Resume with a stage changed before the saved batch | `ValueError: stages before position N differ from the saved run's` |
| An old-format or edited state | `ValueError: state: missing [...], unknown [...]` or the layout error |
| `total_batches` that may pass a cap | start-up warns from an estimate (no replay: start-up time does not grow with `total_batches`): `total_batches=... may pass a cap near batch N (source ...)`; the exact check is `caps` (or `MixtureLoader.cap_check()`), run once before a long run |
| A batch outside its share bound | `bounds.on_violation: warn`: a warning naming the batch, lane, share, target and bound; `error`: `ShareOutOfBounds` |
| A run reaches its caps | `next()` raises `CapReached` naming the cap |
| A resume with other caps than the saved run's | `ValueError: the saved run's caps differ from this loader's: caps.max_source_passes: 3.0 -> 4.0 (set caps.allow_change_on_resume: true ...)`; with it, a warning names the change and the run goes on with the new caps (batches are the same; only the stop point moves). States saved before caps were stored load without the check |
| A typo or a missing key in the config | `ValueError: config: missing [...], unknown [...]` |
| An unset environment variable in a path | `ValueError: shards.roots: '$X/...' uses an environment variable that is not set` |
| A pack or lane in the weights but not in the shards | `ValueError: lane ...: no pack in the shard set` (unless `missing: renormalise`) |
| A split CSV that files a pack under another language than its manifests | `ValueError: always_on indic: indic_share_v1.csv lists pack ... under hi, but its manifests say language ta` |
| A pack an always-on entry selects but its split CSV does not list | `ValueError: always_on indic: packs [...] match select ... but are not in indic_share_v1.csv` (unless `missing: renormalise`, which leaves them out with a note) |
| A shard whose doc does not end with EOS, wrong sizes, wrong sha (with `verify: full`) | `ValueError: shard ...: <the check that failed>` |
| A second process writing the same composition log | `ValueError: ... another process (pid@host) writes this log` |
| World size that does not divide the rows | `AssertionError` (Team 7's contract skips such a world size) |

## 6. Files

- Composition log (JSONL): a header line (no `batch` key: manifest, config, weights, caps, sources), then one line
  per batch: tokens and bytes per pack, lane, language, docs, pieces, padding, always-on share vs target, passes
  per pack and source, `rows_sha256` (sha256 over the rows' sha256 digests, in global row order) and, when one
  process holds the whole batch, `batch_sha256` (the whole batch's bytes, as `next_batch_id()`). Reopened on a resume, it skips batches already written and cuts a
  half-written last line.
- Index cache: `verified/` (one marker per checked shard; not used on Windows), `tables/` (with a drop list, also the
  kept-document tables), `epochs/` and `drops/` (the drop list's keep mask per pack) (`.npy`,
  memory-mapped). Every
  key includes the sha256 of the loader's code and the numpy version, so files from other code are never read. A
  marker is tied to the shard file's path, size, mtime, ctime and inode, so any rewrite is checked again. A cached
  file that is unreadable or has the wrong shape or sums is rebuilt, with a warning. A folder that cannot be
  written gives a warning and the run goes on without the cache; the batches are the same either way. Old files
  are not deleted; the folder can be removed at any time.

## 7. Tests

`correctness/test_mixture_loader.py`, `test_mixture_determinism.py`, `test_mixture_cli.py`, `test_mixture_prefetch.py`
(prefetch, worker errors, per-rank log hashes on 2 gloo processes), `test_mixture_droplist.py` (needs pyarrow)
(synthetic shards, CPU, about 20 s). Random access to a batch from a fresh loader replays the plan from batch 0 (about 2 ms per batch);
training resumes from the state and does not replay.

## 8. Token Superposition Training (TST): what it needs from the loader

TSAI's recipe (G5 `harness/week2/tst.py`, "unconfirmed on KE2"): for the first `tst_frac` of the steps (0.3),
position j's input is the mean embedding of tokens [s·j, s·j + s) and it predicts the next bag of s tokens
(s = `tst_bag`, 6). After that, normal training.

- **Sequence length.** Set in config (`stages: seq_len, rows`), in tokens, and not changed by TST: a row of L
  tokens is L / s bags while TST is on and L positions after. The data and its order are the same on both sides
  of the switch, so the switch needs nothing from the loader and a resume across it is exact. G5 needs
  L >= 2s (refused otherwise); every stage here is far above that.
- **Packing.** Today #890 refuses `run.pack` with `run.tst` (not tested together). The reason: `tst.py` cuts bags
  by column, so in a packed row a bag can hold the end of one piece and the start of the next, and its next-bag
  target can come from another document. Packing with TST needs one of:
  1. *Trainer side, no loader change:* a bag counts only if its s inputs and its s targets share one `doc_ids`
     value (others are masked like padding); bag j's position is `pos_ids[s·j] / s`; the bag-level attention
     mask is the same-piece mask taken every s columns. Cost: about one bag lost per piece boundary.
  2. *Loader side:* start every piece at a column that is a multiple of s (padding in between), so no bag ever
     spans two pieces and every `pos_ids[s·j]` is a multiple of s. On the sample, at 32 x 4096 with about 4 pieces
     per row, this costs 0.14% of positions at s = 4, 0.24% at s = 6, 0.34% at s = 8 and 0.72% at s = 16. It
     would be one packing value (`packing.align`, default 1), so it is part of `config_sha256`; to keep the data
     order the same across the switch it should stay on for the whole run rather than turn off at 30%. Not built.
- **Targets and bytes.** EOS stays the last target of each document, so a bag may predict EOS; padding targets
  are -100, which `tst.py` already skips. `byte_lengths` is not used by the TST loss; bits per byte after the
  switch is unchanged.
- **Proposal:** option 1 first (no change to the data, so a run with and without TST reads the same tokens), and
  option 2 only if the lost bags matter. Either way the change is agreed with Team 5, who own the trainer and the
  #890 switch.

## 9. Context in bytes or in positions (design task 2)

When units get longer (a unit list with more bytes per token), a fixed context can be held fixed in positions
(tokens per row) or in bytes (text per row). Team 3's design units (#977, bytes per token over the 12 brief
domains) give the size of the effect at 4096 positions:

| Unit list | Ids | Bytes per token (mean) | Bytes per row at 4096 positions | Positions for p1536's bytes per row |
|---|---:|---:|---:|---:|
| p1536 (frozen) | 131,072 | 5.84 | 23.9 KB | 4096 |
| plain 1GB, 130,816 merges | 131,072 | 6.27 | 25.7 KB | 3815 |
| plain 1GB, 199,749 merges | 200,005 | 6.60 | 27.0 KB | 3624 |
| SuperBPE 1GB t80k, 130,816 merges | 131,003 | 6.75 | 27.6 KB | 3544 |
| SuperBPE 1GB t80k, 199,749 merges | 199,910 | 7.21 | 29.5 KB | 3318 |

**Choice: hold the context fixed in positions; hold the training budget fixed in bytes.**

- Compute, memory and kernel shapes per step depend on positions, not bytes; fixed positions keep step time,
  activation memory and the throughput metrics (`positions_per_s`, `scored_tokens_per_s`) comparable across unit
  lists, and keep one compiled shape per stage.
- Bytes per token differ about 3x across domains (C++ 3.5, Tamil 10.5 for p1536), and a row mixes domains, so
  "fixed bytes per row" cannot be exact for any row; it would only hold on average.
- Longer units then show up as more text per step, which is their point. To compare unit lists on equal data,
  fix the bytes trained on, not the row: set the number of steps (`total_batches`) so that steps x bytes per
  step is the same, and compare bits per byte. The loader logs bytes per batch (`bytes`, `by_pack_bytes` in the
  composition log), so the bytes seen so far are known at every step.
- The always-on share is counted in tokens today; if TSAI or Team 2 move it to bytes (Team 2 said the unit may
  move), the budget per batch needs bytes per pack, which the loader already reads (the byte table); that is the
  only code change the move would bring.

**Loader rows of the stage table.** The stages come from config (`stages: [{from_batch, seq_len, rows}]`, a new
stage may be added on resume); the growth stages themselves are not defined yet (TSAI / G6 lead).

| Per stage | Formula | 32 x 4096 (placeholder stage) |
|---|---|---|
| Positions per global batch | rows x seq_len | 131,072 |
| Bytes per global batch | positions x fill x bytes per token of the mix | about 590 KB on the sample (99.6% fill; this mix averages about 4.5 B/token, below the 12-domain mean of 5.84, as code and English weigh more) |
| Batch tensor per global batch (host) | rows x 5 x seq_len x 8 B (int64) | 5.2 MB; each rank holds its rows (1/world) |
| Loader index memory | 20 B per document (tables) + 16 B per document per cached epoch (2 kept) | 52 B per document; with `index_cache_dir` memory-mapped and shared by the ranks of a node |
| Loader time per global batch | measured | 2-5 ms (layout and rows), CPU |

GPU memory and step time per stage belong to the training arm (G5 / G6 timing), not the loader.

## 10. Per-document drop list (readiness task R1)

The loader can leave out single documents named by Team 1's dedup drop list, without new shards
(`dataio/mixture/droplist.py`). The input is `drop_list.csv` from `global_dedup.py` (#1298); the older
`remove_list.csv` from `dedup.py` also works, since both start with pack_id, split, part, row_in_part, doc_id. Of
the other columns, only `reason` (H1 exact, H2 near, licence) is read, and counted in the log (`rows_by_reason`).

```yaml
drop_list:
  file: ../../../01-data-a/dedup/out/drop_list.csv   # global_dedup.py output (or dedup.py's remove_list.csv)
  unmatched: error                                   # error (default) | warn
```

First real run (TSAI): `unmatched: warn`, since some rows of the real list will match no shard document; the count
is in the log header (`unmatched`, per pack) and in a start-up note. Production shards ship `docs.parquet`.

- **Match.** A row names a document by (pack_id, split, part, doc_id). Each shard's `docs.parquet` (manifest
  `sample_metadata_uri`, sha256 checked against `sample_metadata_sha256`) gives `doc_id` and `input_part`
  (`<split>/<part>`) per document, in shard order. `row_in_part` does not locate the document (it counts rows of
  the cleaned part, a shard's `input_row` rows of the final part, after F2); it only counts copies.
- **Copies.** Team 1's doc_id is sha256(original text)[:16], so documents of one part with one doc_id are copies of
  one text. When a part holds d copies and the list names r of them (r distinct `row_in_part` values), the first
  min(r, d) in shard order are dropped and the rest kept (`copies_kept`): the text read is the same whichever
  copies go, and the copy the dedup kept stays. r > d leaves r - d rows `unmatched`. Only a 64-bit doc_id
  collision between two different texts of one part would drop the wrong text.
- **Effect.** Matched documents are removed from the pack's doc table at start-up, before shares, doc orders and
  caps are computed: they are never read, and supply, passes and caps count only what is kept. The sha256 of each
  pack's keep mask goes into `config_sha256` (`drop_list_sha256`; no code hash in it), so a resume that would keep
  other documents is refused; a list that drops nothing (for example, only packs not in this run) leaves the
  fingerprint and batches unchanged.
- **Counts.** The log header's `drop_list` gives rows, documents and tokens dropped per pack, rows for packs not in
  the run (`not_in_shards`) or for another split (`other_split`: pipeline `heldout` is shard split `validation`),
  `unmatched` and `copies_kept`.
- **Refused:** a listed pack whose shard has no `docs.parquet` (or one whose sha256 differs, or with a document
  that has no `doc_id` or `input_part`), a list without the four columns, an empty or unknown `drop_list` block,
  rows of the run's packs and split that match no document (unless `unmatched: warn`), and a list that removes
  every document of a pack.
- **Cost.** Only packs with rows are read, two parquet columns per shard, matched in pyarrow (one lookup set per
  part). Measured on a laptop CPU: 5M documents with 1M rows in about 3 s, with 5k rows (0.1%, Team 1's dedup rate)
  in 0.7 s. With `index_cache_dir`: the keep mask per pack is saved once (`drops/`), keyed by the doc table, each
  shard's `docs.parquet` (manifest sha256, else file size and times) and the pack's rows, so a rewritten
  `docs.parquet` is read again; the kept-document tables are saved in `tables/` and memory-mapped (shared by the
  ranks of a node, as the base tables are), keyed by the keep mask, and so are the epoch orders made from them. A
  cached start equals a fresh one (randomised check in `test_mixture_droplist.py`).
- **Needs** pyarrow, imported only when `drop_list` is set.
