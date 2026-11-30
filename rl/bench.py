"""Steps per second of `BuckshotVecEnv` under random legal actions.

    PYTHONPATH=rl/python python3 rl/bench.py --envs 1024 --threads 1 4 0

Prints one line per thread count; `--threads 0` is rayon's default pool.
The time includes `sample_legal_actions`, as a training loop would pay it.
"""

from __future__ import annotations

import argparse
import os
import time

import numpy as np

from buckshot_rl import BuckshotVecEnv


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--envs", type=int, default=1024)
    parser.add_argument("--seats", type=int, default=2)
    parser.add_argument("--steps", type=int, default=500)
    parser.add_argument("--controlled", type=int, default=None)
    parser.add_argument("--threads", type=int, nargs="+", default=[1, os.cpu_count() or 1])
    args = parser.parse_args()
    for threads in args.threads:
        env = BuckshotVecEnv(args.envs, seats=args.seats, controlled_seat=args.controlled, num_threads=threads)
        rng = np.random.default_rng(0)
        env.reset(seed=0)
        actions = [env.sample_legal_actions(rng)]
        for _ in range(20):
            env.step(env.sample_legal_actions(rng))
        start = time.perf_counter()
        native = 0.0
        for _ in range(args.steps):
            actions = env.sample_legal_actions(rng)
            t = time.perf_counter()
            env.step(actions)
            native += time.perf_counter() - t
        wall = time.perf_counter() - start
        total = args.steps * args.envs
        print(
            f"seats={args.seats} envs={args.envs} threads={threads}: "
            f"{total / wall:,.0f} env steps/s with sampling, {total / native:,.0f} in step alone"
        )


if __name__ == "__main__":
    main()
