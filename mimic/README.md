# mimic: imitating the arena's LLMs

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

It builds on `rl/` and is its own project, in two parts:

| path | what |
|------|------|
| `src/main.rs`, `Cargo.toml` | `buckshot-mimic-extract`, safe Rust (its workspace lints forbid `unsafe_code`). It is its own Cargo workspace, with its own `Cargo.lock`, and depends by path on `rl/core` (`buckshot-env`) and `sim/rust/rules` (`buckshot-rules`). |
| `buckshot_mimic/` | The Python package: the models, training, the dataset and the evaluations. It imports `buckshot_rl` (the policies, the transformer, the vector environment, the checkpoints), so the steps run with `PYTHONPATH=rl/python:mimic`. |

## Build and run

Every database is opened read-only. Build the `buckshot_rl` extension once
with `bash rl/build.sh`. The Python steps need a venv that has PyTorch (see
`rl/README.md`, "Build and test"). Run from the repository root:

```bash
export PYTHONPATH=rl/python:mimic
python -m buckshot_mimic.dump_matches --db buckshot.sqlite --out matches.jsonl
nix develop -c cargo build --release --manifest-path mimic/Cargo.toml
mkdir -p rows && mimic/target/release/buckshot-mimic-extract rows/x < matches.jsonl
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

## Test

```bash
PYTHONPATH=rl/python:mimic /path/to/venv-with-torch/bin/python -m unittest discover -s mimic/buckshot_mimic -t mimic -v

cd mimic
nix develop .. -c cargo fmt --check
nix develop .. -c cargo clippy --all-targets -- -D warnings
```

The model tests skip without PyTorch. `uvx ruff check` and `uvx ruff format --check`
from `mimic/` use `ruff.toml`, which extends `rl/ruff.toml`.
