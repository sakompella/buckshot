"""Tests of the `buckshot_rl` binding, after `bash rl/build.sh`:

    nix develop -c python3 -m unittest discover -s rl/python/buckshot_rl -t rl/python -v

(`-t rl/python` puts the package on the path: the dev shell sets its own
`PYTHONPATH`.)
"""

from __future__ import annotations

import time
import unittest

import numpy as np

from buckshot_rl import ACTION_NAMES, MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, BuckshotVecEnv, NativeVecEnv


def play(env: BuckshotVecEnv, steps: int, seed: int = 0) -> list[tuple[np.ndarray, ...]]:
    """Copies of every step's outputs under random legal actions."""
    rng = np.random.default_rng(seed)
    obs, info = env.reset()
    seen = [(obs.copy(), info["action_masks"].copy(), info["acting_seats"].copy())]
    for _ in range(steps):
        obs, rewards, terminals, _, info = env.step(env.sample_legal_actions(rng))
        seen.append((obs.copy(), rewards.copy(), terminals.copy(), info["seat_rewards"].copy(), info["acting_seats"].copy()))
    return seen


class Constants(unittest.TestCase):
    def test_constants(self) -> None:
        self.assertEqual((OBS_DIM, PRIV_OBS_DIM, NUM_ACTIONS, MAX_SEATS), (171, 46, 44, 4))
        self.assertEqual(len(ACTION_NAMES), NUM_ACTIONS)
        self.assertEqual(len(set(ACTION_NAMES)), NUM_ACTIONS)
        self.assertEqual(ACTION_NAMES[0], "shoot:self")


class Buffers(unittest.TestCase):
    def test_steps_reuse_the_buffers(self) -> None:
        env = BuckshotVecEnv(8, seats=3)
        obs, info = env.reset(seed=1)
        masks = info["action_masks"]
        rng = np.random.default_rng(0)
        for _ in range(20):
            stepped, rewards, terminals, truncations, info = env.step(env.sample_legal_actions(rng))
            self.assertIs(stepped, obs)
            self.assertIs(info["action_masks"], masks)
            self.assertIs(rewards, env.rewards)
            self.assertIs(terminals, env.terminals)
            self.assertIs(truncations, env.truncations)
        self.assertTrue(obs.flags.c_contiguous)
        self.assertEqual(obs.dtype, np.float32)
        self.assertEqual(masks.dtype, np.uint8)

    def test_native_refuses_wrong_buffers(self) -> None:
        native = NativeVecEnv(2)
        obs, masks, priv_obs, rewards, seat_rewards, terminals, truncations, acting = native.allocate()
        self.assertEqual((obs.shape, masks.dtype, seat_rewards.shape), ((2, OBS_DIM), np.uint8, (2, MAX_SEATS)))
        rest = (masks, priv_obs, rewards, seat_rewards, terminals, truncations, acting)
        native.reset_into(0, obs, *rest)
        with self.assertRaises(ValueError):
            native.reset_into(0, np.zeros((3, OBS_DIM), np.float32), *rest)
        with self.assertRaises(ValueError):
            native.reset_into(0, np.zeros((OBS_DIM, 2), np.float32).T, *rest)
        with self.assertRaises(TypeError):
            native.reset_into(0, np.zeros((2, OBS_DIM), np.float64), *rest)  # ty: ignore[invalid-argument-type]


class Determinism(unittest.TestCase):
    def test_same_seed_same_run_on_any_threads(self) -> None:
        runs = [play(BuckshotVecEnv(16, seats=4, seed=3, num_threads=threads), 200) for threads in (1, 1, 4)]
        for run in runs[1:]:
            for a, b in zip(runs[0], run, strict=True):
                for x, y in zip(a, b, strict=True):
                    np.testing.assert_array_equal(x, y)

    def test_reset_seed_restarts_the_run(self) -> None:
        env = BuckshotVecEnv(4)
        first = env.reset(seed=9)[0].copy()
        env.step(env.sample_legal_actions(np.random.default_rng(0)))
        np.testing.assert_array_equal(env.reset(seed=9)[0], first)


class Errors(unittest.TestCase):
    def test_illegal_and_out_of_range_actions(self) -> None:
        env = BuckshotVecEnv(2, seats=2, controlled_seat=0)
        _, info = env.reset()
        before = env.obs.copy()
        illegal = np.argmin(info["action_masks"], axis=1)
        for actions in (illegal, [NUM_ACTIONS, 0], [-1, 0], [0]):
            with self.assertRaises(ValueError):
                env.step(actions)
        np.testing.assert_array_equal(env.obs, before)
        env.step(env.sample_legal_actions(np.random.default_rng(0)))

    def test_bad_configs(self) -> None:
        for make in (
            lambda: BuckshotVecEnv(1, seats=5),
            lambda: BuckshotVecEnv(1, rounds=0),
            lambda: BuckshotVecEnv(1, controlled_seat=2),
            lambda: BuckshotVecEnv(1, reward_mode="cash"),
        ):
            with self.assertRaises(ValueError):
                make()


class Rollouts(unittest.TestCase):
    def test_whole_matches(self) -> None:
        for seats in (2, 3, 4):
            for controlled in (None, 0):
                for mode in ("round_win", "match_win", "pot_share"):
                    with self.subTest(seats=seats, controlled=controlled, mode=mode):
                        env = BuckshotVecEnv(16, seats=seats, reward_mode=mode, controlled_seat=controlled, seed=seats)
                        self.check(env, seats, controlled)

    def check(self, env: BuckshotVecEnv, seats: int, controlled: int | None) -> None:
        rng = np.random.default_rng(seats)
        obs, info = env.reset()
        returns = np.zeros((env.num_envs, MAX_SEATS), np.float64)
        ended = 0
        for _ in range(600):
            self.assertTrue((info["action_masks"].sum(axis=1) >= 1).all())
            self.assertTrue((info["acting_seats"] < seats).all())
            if controlled is not None:
                self.assertTrue((info["acting_seats"] == controlled).all())
            obs, rewards, terminals, truncations, info = env.step(env.sample_legal_actions(rng))
            self.assertTrue(np.isfinite(obs).all() and np.isfinite(info["priv_obs"]).all())
            self.assertTrue(((obs >= 0) & (obs <= 1)).all())
            self.assertFalse(truncations.any())
            self.assertFalse(info["seat_rewards"][:, seats:].any())
            if controlled is not None:
                np.testing.assert_array_equal(rewards, info["seat_rewards"][:, controlled])
            returns += info["seat_rewards"]
            for i in np.flatnonzero(terminals):
                self.assertAlmostEqual(returns[i].sum(), 0.0, places=4)
                returns[i] = 0
                ended += 1
        self.assertGreater(ended, 0)


class Throughput(unittest.TestCase):
    def test_steps_per_second(self) -> None:
        for threads in (1, 4):
            env = BuckshotVecEnv(256, seats=2, num_threads=threads)
            rng = np.random.default_rng(0)
            env.reset()
            steps = 200
            start = time.perf_counter()
            for _ in range(steps):
                env.step(env.sample_legal_actions(rng))
            rate = steps * env.num_envs / (time.perf_counter() - start)
            print(f"\n  {threads} thread(s), 256 envs: {rate:,.0f} env steps/s", end="")
            self.assertGreater(rate, 10_000)


if __name__ == "__main__":
    unittest.main()
