# ml: Buckshot as a reinforcement learning environment, and LLM imitation

A vectorized environment over the Rust rules (`sim/rust/rules`, the
`buckshot-rules` crate), with a Python binding that fills NumPy buffers in
place, the training code on top of it, and `mimic/`, which imitates the
arena's LLM players with the same environment and policies. Bend stays the
source of truth for the rules (see `AGENTS.md`); this directory only plays
them.

Its crates are members of the repository's one Cargo workspace (the root
`Cargo.toml`, `Cargo.lock` and `target/`), beside the `sim/rust` crates they
depend on: `buckshot-rules` and, for the search-labelled dataset,
`buckshot-search`. The workspace's default members are the `sim/rust` crates,
so build the ml crates with `-p`. They keep their own lint tables (`unsafe_code`
forbidden, clippy's pedantic lints warned): the strict workspace lints of
`sim/rust` (`float_arithmetic` forbidden among them), its feature matrix and its
pre-commit hooks do not cover `ml/`. `pyproject.toml` is a member of the
repository's uv workspace (the root `pyproject.toml` and `uv.lock`), and
`ruff.toml` here sets ml's ruff rules for both Python packages over the
workspace's.

| path | what |
|------|------|
| `env/` | `buckshot-env`: safe Rust (`#![forbid(unsafe_code)]`). Actions, observations, the turn history (`history.rs`), rewards, the vector and the search-labelled dataset (`sft.rs`). |
| `env-py/` | `buckshot-env-py`: the PyO3 module `buckshot_ml._native` (a cdylib). |
| `buckshot_ml/` | `BuckshotVecEnv`, the Python wrapper, and its tests. |
| `buckshot_ml/policy.py` | `BuckshotPolicy`: masked actor, asymmetric critic, checkpoints of every architecture (PyTorch). |
| `buckshot_ml/transformer.py` | `EntityHistoryPolicy`: a transformer over entity tokens and the turn history (PyTorch). |
| `buckshot_ml/rollout.py` | `RolloutRecorder`: per-seat transitions and GAE for self-play (NumPy). |
| `buckshot_ml/ppo.py` | Masked PPO trainer and `evaluate_vs_random` (`python -m buckshot_ml.ppo`). |
| `buckshot_ml/sft.py` | Supervised fine-tuning on search-labelled decisions and `evaluate_regret` (`python -m buckshot_ml.sft`). |
| `buckshot_ml/play.py` | Play a `BuckshotPolicy` checkpoint yourself: a local web table (`play.html`) or `--cli` (`python -m buckshot_ml.play`). |
| `buckshot_ml/puffer.py` | `BuckshotPufferEnv` and `train_puffer` over PufferLib 3 (`python -m buckshot_ml.puffer`). |
| `mimic/` | The LLM imitation (see "Imitating the arena's LLMs" below): `buckshot-mimic-extract` (`Cargo.toml`, `src/main.rs`) and the Python package `buckshot_mimic/`. |
| `build.sh` | Builds `env-py/` in release and copies it to `buckshot_ml/_native.so`. |
| `bench.py` | Steps per second under random legal actions. |
| `pyproject.toml` | maturin metadata for a wheel of `env-py/` and `buckshot_ml/`. |

The Python steps run from the repository root with `PYTHONPATH=ml:ml/mimic`
(`ml` alone for `buckshot_ml`).

## Play against a checkpoint

```bash
bash ml/build.sh
PYTHONPATH=ml /path/to/venv-with-torch/bin/python -m buckshot_ml.play \
  --checkpoint ppo-100m.pt            # then open http://127.0.0.1:8765
# --cli for the terminal; --seats 2|3|4, --rounds 1|2|3, --seat 0..3|random,
# --no-greedy --temperature T, --seed N, --host, --port
```

`NativePlayMatch` (`env/src/play.rs`) plays one match and keeps what the
human may know apart: its view and log come from the human seat's `View`
and its own secrets only; the hidden gun is a separate, opt-in spoiler.

## Build and test

`nix build .#checks.x86_64-linux.ml` runs every check below that needs no
PyTorch. By hand:

```bash
bash ml/build.sh                       # enters `nix develop` itself
nix develop -c python3 -m unittest discover -s ml/buckshot_ml -t ml -v
nix develop -c env PYTHONPATH=ml:ml/mimic python3 -m unittest discover -s ml/mimic/buckshot_mimic -t ml/mimic -v
nix develop -c env PYTHONPATH=ml python3 ml/bench.py --envs 1024 --threads 1 4 0

cd ml
nix develop .. -c cargo fmt --check -p buckshot-env -p buckshot-env-py -p buckshot-mimic-extract
nix develop .. -c cargo clippy -p buckshot-env -p buckshot-env-py -p buckshot-mimic-extract --all-targets -- -D warnings
nix develop .. -c cargo test -p buckshot-env --release
uvx ruff check
uvx ruff format --check
```

The dev shell sets its own `PYTHONPATH`, so pass `-t ml` to unittest
or set `PYTHONPATH` inside the shell (`env PYTHONPATH=...`). `pyproject.toml`
builds the same module and the Python sources as a wheel with maturin
(`uvx maturin build --release -i $(command -v python3)` from `ml/`).

The extension uses Python's stable ABI (PyO3's `abi3-py311`), so one build
loads on every CPython from 3.11 up: the `_native.so` that `build.sh` makes
with the dev shell's 3.14 also imports on 3.12, and a wheel is tagged
`cp311-abi3`.

`import buckshot_ml` needs only NumPy, and so does `generate_sft_dataset`.
`BuckshotPolicy`, `train_ppo`, `PPOConfig`, `evaluate_vs_random`,
`train_sft`, `SFTConfig`, `evaluate_regret`, `load_checkpoint` and
`save_checkpoint` load PyTorch on first use, and `BuckshotPufferEnv` and `train_puffer`
PufferLib as well. The dev shell has neither, so their tests skip there; to
run them, use a virtual environment:

```bash
uv venv --python 3.12 /tmp/ml-venv
uv pip install --python /tmp/ml-venv/bin/python --index-url https://download.pytorch.org/whl/cpu torch
nix develop -c uv pip install --python /tmp/ml-venv/bin/python "./ml[puffer]"   # builds the wheel with the dev shell's Rust
# PufferLib (see "PufferLib" below): needs torch installed first, and compiles its C environments.
uv pip install --python /tmp/ml-venv/bin/python setuptools wheel cython numpy
# Its setup.py downloads raylib and box2d with urllib: with uv's own Pythons on NixOS, point
# SSL_CERT_FILE at /etc/ssl/certs/ca-certificates.crt.
uv pip install --python /tmp/ml-venv/bin/python --no-build-isolation --no-deps pufferlib==3.0.0
/tmp/ml-venv/bin/python -m unittest discover -s ml/buckshot_ml -t ml -v
PYTHONPATH=ml:ml/mimic /tmp/ml-venv/bin/python -m unittest discover -s ml/mimic/buckshot_mimic -t ml/mimic -v
```

Two tests load a trained checkpoint and skip unless `BUCKSHOT_PPO_100M` points at `ppo-100m.pt`.

## What an environment is

Each environment plays matches of 1 to 3 default rounds at a table of 2, 3
or 4 seats. Seats are numbered by their position in table order, `0..seats`.
The environment answers every draw (first seat, health, items, loads and
shuffles) from its own generator, so a run depends only on the seed and the
actions, on any number of threads.

- `controlled_seat=None` (self-play): every decision of every seat comes
  back; `acting_seats` says whose it is.
- `controlled_seat=c`: the other seats play uniformly random legal moves,
  and every decision is `c`'s.

At the end of a match `terminals` is 1, and the outputs already show the
next match's first decision. Matches always end, so `truncations` stays 0.

## Actions (44)

Seats in actions are offsets from the acting seat in table order: 0 is the
actor, `+1` the seat after it. One policy plays every seat.

| actions | move |
|---------|------|
| `0..4` | shoot offset `0..4` (0 is oneself) |
| `4..11` | use saw, glass, cigarettes, beer, phone, inverter, remote |
| `11..14` | jam offset `+1..+3` |
| `14..35` | steal from offset `o` the direct item `i`: `14 + (o - 1) * 7 + i` |
| `35..44` | steal a jammer from offset `o` and jam offset `t`: `35 + (o - 1) * 3 + (t - 1)` |

`ACTION_NAMES` names each one. Every move of every menu has its own action;
`action_masks` marks the actor's menu. An action out of range or off the
menu raises `ValueError` (Rust: `EnvError`) before any environment moves.

## Observations

`obs` (`OBS_DIM` = 171, float32 in `[0, 1]`) is built from the acting seat's
`View` only (`buckshot_rules::view`): the board, what the public log and the
seat's own secrets tell of the shells, and the seat's menu. The encoder
takes no `State`, so it cannot read the gun's order, the decks or another
seat's secrets. Seat blocks come in offset order from the actor, padded with
zeros (`seated = 0`) to four, so every table has one shape. The shell blocks
hold exact probabilities over the orders the log allows
(`Shells::marginals`). The layout table is in `env/src/obs.rs`.

`priv_obs` (`PRIV_OBS_DIM` = 46) is the hidden state (the gun's shells,
true health, the deck), for an asymmetric critic. Never feed it to a policy.

### Turn history

`history` (`HISTORY_LEN` = 64 turns of `HISTORY_DIM` = 43 floats in
`[0, 1]`, the newest first, zero tokens after the last) holds the match's
last decisions of every seat: who acted, the move (kind, item, seats), the
round, load and shells left when it was made, whether it was made on the load
in the gun now and how many shells left the gun since, and what the table saw
follow it (a live or blank shot or ejection, damage, a heal, a glass or phone
used, a round won). `env/src/history.rs` has the layout. It reads the moves
and the public events only, never a seat's secret (what a glass or a phone
showed) and never the `State`; seats are offsets from the reader, as in
`obs`. A new match starts with no turn, so no turn crosses matches.

It is off by default, so `BuckshotPolicy` runs pay nothing for it:
`BuckshotVecEnv(..., with_history=True)` fills `info["history"]` after each
reset and step (`NativeVecEnv.history_into`), `NativeSearchMatchVec.history()`
returns the policy seats' histories, and `generate_sft_dataset(...,
with_history=True)` adds a `history` array to the rows.

## Rewards

Zero-sum over the seats of a match. For a seat's share `w` of an outcome at
a table of `n`, the reward is `(n * w - 1) / (n - 1)`: `+1` for a lone
winner, `-1 / (n - 1)` for each other seat.

- `round_win`: each round, `w = 1` for its winner.
- `match_win`: at the end, `w = 1 / k` for each of the `k` seats with the most cash.
- `pot_share`: at the end, `w` is the seat's share of all the cash.

A seat's reward is held until the seat chooses again after a choice of its
own, and then delivered in `seat_rewards[env, seat]` with that observation,
so it is the reward of the seat's last action. At the end of a match every
seat's held reward is delivered. Summing a seat's column over a match gives
its return. `rewards[env]` is `seat_rewards[env, c]` for a controlled seat
`c`; in self-play it is the column of the seat whose action was just played
(nonzero only when that seat chooses again next, or at the end of the match),
so self-play training should read `seat_rewards` and `acting_seats`.

## Training

`python -m buckshot_ml.ppo` is a self-contained masked PPO (NumPy, PyTorch
and this package). `--help` lists every option with its default.

```bash
python -m buckshot_ml.ppo --mode vs-random --seats 2 --rounds 1 --device auto
python -m buckshot_ml.ppo --mode self-play --seats 4 --rounds 3 --reward-mode match_win \
    --num-envs 1024 --num-steps 64 --total-timesteps 50000000 \
    --opponent-pool-size 8 --opponent-pool-every 10 --eval-every 20 --checkpoint-out ckpt.pt
```

`--total-timesteps` counts environment steps: every decision of every seat,
the frozen opponents' included. Every `--eval-every` updates the policy plays
`--eval-episodes` matches at seat 0 against uniformly random seats
(`evaluate_vs_random`, greedy); a match counts as won when the seat's return
is positive. The checkpoint (`--checkpoint-out`, written at each evaluation
and at the end) loads with `buckshot_ml.load_checkpoint(path)`, which returns
the policy and the saved config.

### The policy

`BuckshotPolicy` has two MLPs with orthogonal initialization. The actor reads
`obs` alone and sets the logits of illegal actions to `-1e9` (not `-inf`, so
the log-softmax and its gradients stay finite); a masked action is never
sampled. With `--asymmetric` (the default) the critic reads
`[obs, priv_obs]`: the hidden state sharpens the values, and so the
advantages, while the policy that is played never sees it. The tests check
that changing `priv_obs` changes neither the actor's logits nor its
gradients. `--no-asymmetric` gives the critic `obs` only.

### EntityHistoryPolicy

`--arch entity_history` (PPO and SFT) trains `EntityHistoryPolicy`
(`transformer.py`) in place of the MLP. It splits `obs` into 13 tokens (the
table, four seats and eight chamber offsets, with shared encoders and learned
offset embeddings; empty seats and offsets past the shells left are masked),
runs pre-norm self-attention over them and cross-attention to the 64 turns
(plus one learned key that is never masked, so the first decision of a match
is finite), and scores the 44 actions with heads shared across seats
(`shoot`, `jam`, `steal`) and opponent pairs (`steal_jam`). The value head
reads the table token, the actor's seat, the mean seat and, when asymmetric,
`priv_obs`. `--d-model` (64), `--n-heads` (4), `--entity-layers` (2),
`--history-layers` (1) and `--ffn-mult` (2) set its shape.

Checkpoints save `arch`; one without it is an MLP, so every older checkpoint
loads as before. Every policy takes `history=` in `logits`, `value` and
`get_action_and_value` (the MLP ignores it), so PPO pools mix
architectures: an `entity_history` learner can play pinned MLP anchors
(`--anchor-checkpoint sft-kl.pt`) and the other way round, and
`python -m buckshot_ml.eval` scores either.

### Self-play credit assignment

In self-play one policy plays every seat, and consecutive decisions in an
environment belong to different seats. `RolloutRecorder` (`rollout.py`)
builds each seat's own trajectory. A seat's transition opens when it acts
and closes when it acts again (reward `seat_rewards[env, seat]`, next value
the critic's value of that decision) or when the match ends (`terminals`,
`done`, next value 0). GAE then runs along each seat's decisions, so `gamma`
and `lambda` discount per decision of that seat, not per step of the table.
At the end of a rollout the acting seat's transition bootstraps from the
decision in front of it; the other seats' transitions are still open and
carry into the next rollout, which trains them when they close. Under a
controlled seat every decision is that seat's, and this is ordinary GAE.

`--opponent-pool-size K > 0` trains one seat per environment (`env % seats`)
against frozen snapshots: the pool keeps the last `K` (a copy every
`--opponent-pool-every` updates, starting with the initial policy), and each
environment draws one per rollout for its other seats. `K = 0` is symmetric
self-play, where every seat learns.

### Supervised fine-tuning from the search

`generate_sft_dataset` (Rust, `env/src/sft.rs`) plays default three-round
matches and, at every decision, runs the `bounded-v1` minimax player of
`sim/rust/search` (`buckshot-search`) on the acting seat's information set.
It writes the seat's board and its own log as the search's position line
(`encode_position_line`, the format of `web/src/analysis/native-input.ts`)
and reads it back with `InfoSet::parse`, the search's only way in
(ADR-0052), so the labels never see the gun's order or another seat's
secrets. Each row holds `obs`, `action_masks` and `priv_obs` as the vector
writes them, the search's best action (`best_actions`), every action's score
(`move_scores`: the round win chance it leaves the mover, in `[0, 1]`, and
`-1` off the menu) and the best score (`best_values`). Unpruned (the
default) every legal move's score is exact. With `expert_play_prob` the
match goes on with the search's move, otherwise with a uniformly random
legal one, so the rows cover positions both kinds of play reach. Match `i`
draws from stream `i` of the seed, so a dataset depends on its arguments,
not on `num_threads`.

`python -m buckshot_ml.sft` trains a fresh `BuckshotPolicy` on such rows:
cross-entropy on the best action (`--loss ce`) or KL divergence to a softmax
over the legal moves' scores (`--loss kl`, `--soft-temp`), and with
`--vf-coef` a critic regressing the best score as the centered reward
`(n * value - 1) / (n - 1)`. The last `--val-frac` of the rows are held out.
Each epoch prints the validation top-1 agreement with the search, the mean
regret in points of round win chance and the blunder share (15 points or
more, see `CONTEXT.md`); the epoch with the lowest validation regret is kept,
played against random seats and saved. `--save-data` and `--load-data` keep
a dataset as `.npz`. `python -m buckshot_ml.ppo --init-checkpoint` then
continues from those weights; the checkpoint's `hidden` and `asymmetric`
replace the flags.

```bash
python -m buckshot_ml.sft --seats 2 --samples 20000 --depth 5 --budget 50000 --epochs 25 \
    --save-data sft-2.npz --checkpoint-out sft.pt --device auto
python -m buckshot_ml.ppo --mode self-play --seats 2 --rounds 3 --init-checkpoint sft.pt \
    --num-envs 1024 --num-steps 64 --total-timesteps 20000000 --opponent-pool-size 8 --checkpoint-out ppo.pt
```

With `--samples 4000 --depth 4 --budget 20000 --epochs 25` on 12 CPU
threads, generation runs at about 2,000 rows per second and the policy
agrees with the search on 63% of validation decisions, with a mean regret of
1.2 points, 1.5% blunders and a 99% win rate against random seats (an
untrained policy: 35%, 12.9 points, 30% blunders).

From Python:

```python
from buckshot_ml import generate_sft_dataset
from buckshot_ml.sft import SFTConfig, evaluate_regret, train_sft

data = generate_sft_dataset(20000, seats=2, depth=5, budget=50_000, seed=0)
policy, history, summary = train_sft(SFTConfig(seats=2, epochs=25, checkpoint_out="sft.pt"), data)
```

### PufferLib

`BuckshotPufferEnv` is a native `pufferlib.PufferEnv` (PufferLib 3.0.0). Each
environment is one agent whose observation row is
`[obs | action_mask | priv_obs]` (`priv_obs` only when asymmetric), a flat
`Box`; `BuckshotPolicy.forward` and `forward_eval` unpack it and return
masked logits, which PufferLib's sampler uses as they are. PufferLib's
`rewards`, `terminals` and `truncations` are the native vector's outputs,
written in place.

`train_puffer` and `python -m buckshot_ml.puffer` train with `PuffeRL`
against random seats (`controlled_seat=0`), from PufferLib's
`config/default.ini` with Adam. They refuse self-play: `PuffeRL` runs GAE
along each row as one agent, and in self-play a row's seat changes every
turn. Self-play trains with `buckshot_ml.ppo`.

PufferLib's metadata pins `gymnasium<=0.29.1` (and 3.0.0 `numpy<2`), which
cannot install beside this package, so the `puffer` extra lists only what
`pufferlib.pufferl` imports, and PufferLib itself installs without its
dependencies, after PyTorch:

```bash
pip install "./ml[puffer]"
pip install setuptools wheel cython
pip install --no-build-isolation --no-deps pufferlib==3.0.0
python -m buckshot_ml.puffer --seats 2 --rounds 1 --num-envs 256 --total-timesteps 1000000 --checkpoint-out puffer.pt
```

PufferLib 3.0.0 has side effects to know of: `import pufferlib` links
`resources` into the working directory, `import pufferlib.pufferl` turns
every `RuntimeWarning` in the process into an error, and `PuffeRL` writes
checkpoints under `--data-dir` (default `experiments/`).

### Google Colab

The wheel builds from a clone of the whole repository (`ml/` compiles
against `sim/rust/rules` and `sim/rust/search`; the search's SQLite
dependency compiles its bundled C source), with Rust from rustup. Pick a GPU runtime, then:

```python
!curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
import os
os.environ["PATH"] += ":/root/.cargo/bin"
!git clone <this repository> buckshot
!pip install "./buckshot/ml[train]"
!python -m buckshot_ml.ppo --device cuda --mode self-play --seats 2 --rounds 3 \
    --num-envs 2048 --num-steps 64 --total-timesteps 50000000 --num-threads 0 \
    --opponent-pool-size 8 --checkpoint-out /content/ckpt.pt
```

`--num-threads 0` steps the environments on every core. Colab ships PyTorch,
so `[train]` only adds what is missing.

To warm-start PPO from the search, train the policy by supervised
fine-tuning first. Generating the dataset runs on the CPU cores
(`--num-threads 0`); training then uses the GPU:

```python
!python -m buckshot_ml.sft --device cuda --seats 2 --samples 50000 --depth 5 --budget 50000 \
    --epochs 25 --save-data /content/sft-2.npz --checkpoint-out /content/sft.pt
!python -m buckshot_ml.ppo --device cuda --mode self-play --seats 2 --rounds 3 \
    --init-checkpoint /content/sft.pt --num-envs 2048 --num-steps 64 --total-timesteps 50000000 \
    --num-threads 0 --opponent-pool-size 8 --checkpoint-out /content/ckpt.pt
```

A rerun with other training flags can reuse the rows with
`--load-data /content/sft-2.npz` instead of generating them again. From Python, the same run is
`train_ppo(PPOConfig(...))`, and `evaluate_vs_random(policy, ...)` scores a
loaded checkpoint.

## Imitating the arena's LLMs (mimic/)

`buckshot_mimic` clones how each arena LLM plays. A persona is one model at
one effort, what the arena calls a config (`CONTEXT.md`). The policies read it
with the observation and the turn history, so one network plays every persona.
The pipeline, from the arena's SQLite import to the evaluations:

| step | what |
|------|------|
| `python -m buckshot_mimic.dump_matches` | Completed, replay-validated matches as JSONL: the recorded events and secrets in the order the rules emit them, and each non-forced decision's legal moves and choice. |
| `buckshot-mimic-extract` | Replays each match through `buckshot-rules`, searching the draw answers that reproduce the recorded stream (the gun order comes from the recorded shots, ejections and clues), then plays them again with `Observer` and `History` and writes a row per agent decision. It checks every menu against the recorded legal moves and the replayed move against the recorded one; a match that does not replay is skipped with its reason in the report. |
| `python -m buckshot_mimic.build_dataset` | Joins the rows with each seat's persona, checks the masks and moves again from the database's labels, and splits by match: 10% held out, stratified by the match's two seats (each a persona or `engine`), and 5% of the rest as a dev set. |
| `python -m buckshot_mimic.train` | Cross-entropy training with early stopping on the dev NLL. `--arch ceh`: `ConditionedEntityHistoryPolicy`, an `EntityHistoryPolicy` with a persona token (`model + effort + pair` embeddings) among the entity tokens, optionally warm-started from an `entity_history` checkpoint (`--init`). `--arch mlp`: `ConditionedMLP`, `obs` and the persona embeddings through two ReLU layers. `--arch looped`: one shared block run once per effort level (1 for `off` up to 6 for `max`). |
| `python -m buckshot_mimic.offline_eval` | Held-out accuracy, NLL and calibration per persona, with shuffled personas, and how often given personas disagree on the same states. `offline_paired` bootstraps the differences between models over held-out matches. |
| `python -m buckshot_mimic.online` | Mimics (the model fixed to one persona) play against Engine/2 or Engine/7 (`engine`), in a round robin with other checkpoints (`h2h`), and on a depth-7 regret set (`regret`). Mimics sample at `--temperature` (0.85) unless `--greedy`. |
| `python -m buckshot_mimic.real_stats`, `summary` | The real arena's per-persona scores, regret and action profile, and one JSON of every result next to them. |

It is two parts of this project:

| path | what |
|------|------|
| `mimic/src/main.rs`, `mimic/Cargo.toml` | `buckshot-mimic-extract`, safe Rust (its lints forbid `unsafe_code`). It depends on `buckshot-env` and `buckshot-rules`. |
| `mimic/buckshot_mimic/` | The Python package: the models, training, the dataset and the evaluations. It imports `buckshot_ml` (the policies, the transformer, the vector environment, the checkpoints), so the steps run with `PYTHONPATH=ml:ml/mimic`. |

### Build and run

Every database is opened read-only. Build the `buckshot_ml` extension once
with `bash ml/build.sh`. The Python steps need a venv that has PyTorch (see
"Build and test" above). Run from the repository root:

```bash
export PYTHONPATH=ml:ml/mimic
python -m buckshot_mimic.dump_matches --db buckshot.sqlite --out matches.jsonl
nix develop -c cargo build --release -p buckshot-mimic-extract
mkdir -p rows && target/release/buckshot-mimic-extract rows/x < matches.jsonl
python -m buckshot_mimic.build_dataset --db buckshot.sqlite --rows rows/x --out llm-traces

python -m buckshot_mimic.train --dataset llm-traces --arch ceh --out ceh.pt
python -m buckshot_mimic.train --dataset llm-traces --arch ceh --init sft-eh.pt --lr 5e-4 --out ceh-warm.pt
python -m buckshot_mimic.train --dataset llm-traces --arch mlp --out mlp.pt
python -m buckshot_mimic.train --dataset llm-traces --arch looped --out looped.pt

python -m buckshot_mimic.offline_eval --dataset llm-traces --runs ceh=ceh.pt ceh_warm=ceh-warm.pt mlp=mlp.pt looped=looped.pt \
    --refs sft-eh=sft-eh.pt ppo-eh=ppo-eh.pt --personas "MODEL|EFFORT" ... --out offline.json
python -m buckshot_mimic.offline_paired --dataset llm-traces --runs ceh=ceh.pt ceh_warm=ceh-warm.pt mlp=mlp.pt looped=looped.pt --out paired.json

python -m buckshot_mimic.online engine --dataset llm-traces --checkpoint ceh.pt --engine d2 --blocks 500 --out engine-d2.json
python -m buckshot_mimic.online engine --dataset llm-traces --checkpoint ceh.pt --engine d7 --blocks 24 --personas "MODEL|EFFORT" ... --out engine-d7.json
python -m buckshot_mimic.online h2h --dataset llm-traces --checkpoint ceh.pt --opponents ppo-eh=ppo-eh.pt ppo-100m=ppo-100m.pt \
    --per-side 250 --personas "MODEL|EFFORT" ... --out h2h.json
python -m buckshot_mimic.online regret --dataset llm-traces --eval-set eval-d7-history.npz --runs ceh=ceh.pt \
    --refs ppo-eh=ppo-eh.pt --out regret.json

python -m buckshot_mimic.real_stats --db buckshot.sqlite --regret-db regret.sqlite --knowledge-db knowledge.sqlite --out real_stats.json
python -m buckshot_mimic.summary --dataset llm-traces --real real_stats.json --runs ceh=ceh.pt --offline offline.json \
    --paired paired.json --engine engine-d2.json engine-d7.json --h2h h2h.json --regret regret.json --out summary.json
```


`--personas` picks the personas a command plays (default: every persona of the
dataset). The extractor plays two-seat matches of three default rounds; the
regret set is a `generate_sft_dataset` `.npz` saved with `history`.

### Test

```bash
PYTHONPATH=ml:ml/mimic /path/to/venv-with-torch/bin/python -m unittest discover -s ml/mimic/buckshot_mimic -t ml/mimic -v
```

The model tests skip without PyTorch. The extractor is checked with the rest
of the ml crates (`cargo fmt`, `cargo clippy`, see "Build and test").
