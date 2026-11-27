# rl: Buckshot as a reinforcement learning environment

A vectorized environment over the Rust rules (`sim/rust/rules`, the
`buckshot-rules` crate), with a Python binding that fills NumPy buffers in
place. Bend stays the source of truth for the rules (see `AGENTS.md`); this
directory only plays them.

It is its own Cargo workspace, not a member of `sim/rust`: the rules
workspace keeps its lints (`unsafe_code` and `float_arithmetic` forbidden),
its pre-commit hooks and its vendored lockfile, and none of them cover `rl/`.

| path | what |
|------|------|
| `core/` | `buckshot-env`: safe Rust (`#![forbid(unsafe_code)]`). Actions, observations, rewards and the vector. |
| `py/` | `buckshot-env-py`: the PyO3 module `buckshot_rl._native` (a cdylib). |
| `python/buckshot_rl/` | `BuckshotVecEnv`, the Python wrapper, and its tests. |
| `build.sh` | Builds `py/` in release and copies it to `python/buckshot_rl/_native.so`. |
| `bench.py` | Steps per second under random legal actions. |
| `pyproject.toml` | maturin metadata for a wheel of `py/` and `python/`. |

## Build and test

```bash
bash rl/build.sh                       # enters `nix develop` itself
nix develop -c python3 -m unittest discover -s rl/python/buckshot_rl -t rl/python -v
nix develop -c env PYTHONPATH=rl/python python3 rl/bench.py --envs 1024 --threads 1 4 0

cd rl
nix develop .. -c cargo fmt --check
nix develop .. -c cargo clippy --workspace --all-targets -- -D warnings
nix develop .. -c cargo test -p buckshot-env --release
```

The dev shell sets its own `PYTHONPATH`, so pass `-t rl/python` to unittest
or set `PYTHONPATH` inside the shell (`env PYTHONPATH=...`). `pyproject.toml`
builds the same module and the Python sources as a wheel with maturin
(`uvx maturin build --release -i $(command -v python3)` from `rl/`).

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
(`Shells::marginals`). The layout table is in `core/src/obs.rs`.

`priv_obs` (`PRIV_OBS_DIM` = 46) is the hidden state (the gun's shells,
true health, the deck), for an asymmetric critic. Never feed it to a policy.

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
