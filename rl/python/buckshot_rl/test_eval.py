"""Tests of `NativeSearchMatchVec` (NumPy only) and `evaluate_vs_search` (skips without PyTorch)."""

from __future__ import annotations

import importlib.util
import unittest

import numpy as np

from buckshot_rl import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM, NativeSearchMatchVec

HAVE_TORCH = importlib.util.find_spec("torch") is not None

if HAVE_TORCH:
    import torch

    from buckshot_rl.eval import evaluate_vs_search, implied_elo, paired_diff_ci90
    from buckshot_rl.policy import BuckshotPolicy


def _random_legal(masks: np.ndarray, active: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    actions = np.zeros(len(active), dtype=np.int64)
    for i in np.flatnonzero(active):
        legal = np.flatnonzero(masks[i])
        actions[i] = int(rng.choice(legal))
    return actions


class NativeSearchVec(unittest.TestCase):
    def test_shapes_paired_blocks_and_determinism(self) -> None:
        def run(threads: int) -> dict[str, np.ndarray]:
            vec = NativeSearchMatchVec(3, seats=2, depth=2, budget=2_000, reload_samples=0, seed=5, num_threads=threads)
            self.assertEqual((vec.num_blocks, vec.num_matches), (3, 6))
            obs, masks, active = vec.reset()
            self.assertEqual((obs.shape, obs.dtype), ((6, OBS_DIM), np.float32))
            self.assertEqual((masks.shape, masks.dtype), ((6, NUM_ACTIONS), np.uint8))
            self.assertEqual((active.shape, active.dtype), ((6,), np.uint8))
            rng = np.random.default_rng(11)
            while active.any():
                self.assertEqual(vec.remaining, int(active.sum()))
                history = vec.history()
                self.assertEqual((history.shape, history.dtype), ((6, HISTORY_LEN, HISTORY_DIM), np.float32))
                self.assertFalse(history[active == 0].any(), "a finished match has no history")
                obs, masks, active = vec.step(_random_legal(masks, active, rng))
            self.assertEqual(vec.remaining, 0)
            return vec.results()

        one = run(1)
        three = run(3)
        for key in one:
            np.testing.assert_array_equal(one[key], three[key], key)
        np.testing.assert_array_equal(one["block_ids"], [0, 0, 1, 1, 2, 2])
        np.testing.assert_array_equal(one["policy_seats"], [0, 1, 0, 1, 0, 1])
        np.testing.assert_array_equal(one["policy_round_wins"] + one["opponent_round_wins"], 3)
        self.assertTrue(((one["match_shares"] >= 0) & (one["match_shares"] <= 1)).all())
        self.assertTrue(((one["pot_shares"] >= 0) & (one["pot_shares"] <= 1)).all())
        self.assertTrue((one["engine_moves"] > 0).all())

    def test_invalid_inputs_raise_value_error(self) -> None:
        for bad in (
            {"num_blocks": 0},
            {"num_blocks": 1, "seats": 5, "reload_samples": 0},
            {"num_blocks": 1, "seats": 3, "reload_samples": 2},
            {"num_blocks": 1, "depth": 0, "reload_samples": 0},
            {"num_blocks": 1, "budget": 0, "reload_samples": 0},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                NativeSearchMatchVec(**bad)

        vec = NativeSearchMatchVec(1, seats=2, depth=2, budget=2_000, reload_samples=0, seed=0, num_threads=1)
        _, masks, _ = vec.reset()
        illegal = int(np.flatnonzero(masks[0] == 0)[0])
        with self.assertRaises(ValueError):
            vec.step(np.array([illegal, 0], dtype=np.int64))
        with self.assertRaises(ValueError):
            vec.step(np.array([0], dtype=np.int64))


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class EvalVsSearch(unittest.TestCase):
    def test_evaluate_vs_search_and_paired_diff(self) -> None:
        torch.manual_seed(0)
        a = BuckshotPolicy(hidden=32)
        b = BuckshotPolicy(hidden=32)
        res_a = evaluate_vs_search(
            a, num_blocks=4, depth=2, budget=2_000, reload_samples=0, greedy=True, seed=17, num_threads=1, bootstrap_samples=200
        )
        res_b = evaluate_vs_search(
            b,
            num_blocks=4,
            depth=2,
            budget=2_000,
            reload_samples=0,
            greedy=False,
            temperature=0.8,
            seed=17,
            num_threads=1,
            bootstrap_samples=200,
        )
        for res in (res_a, res_b):
            self.assertEqual((res["blocks"], res["matches"], res["rounds"]), (4, 8, 24))
            self.assertEqual(res["policy_round_wins"] + res["opponent_round_wins"], 24)
            self.assertLessEqual(res["match_win_ci90"][0], res["match_win_share"])
            self.assertLessEqual(res["match_win_share"], res["match_win_ci90"][1])
            self.assertLessEqual(res["round_win_ci90"][0], res["round_win_share"])
            self.assertLessEqual(res["round_win_share"], res["round_win_ci90"][1])
            self.assertEqual(len(res["block_match_shares"]), 4)
            self.assertEqual(len(res["block_round_shares"]), 4)
            self.assertGreater(res["engine_moves"], 0)

        diff = paired_diff_ci90(res_a["block_round_shares"], res_b["block_round_shares"], samples=200)
        self.assertLessEqual(diff["ci90_lo"], diff["mean"])
        self.assertLessEqual(diff["mean"], diff["ci90_hi"])

    def test_implied_elo_multiseat(self) -> None:
        self.assertEqual(implied_elo(0.5, seats=2), 0.0)
        elo3 = implied_elo(1.0 / 3.0, seats=3)
        elo4 = implied_elo(0.25, seats=4)
        assert elo3 is not None and elo4 is not None
        self.assertAlmostEqual(elo3, 0.0, places=9)
        self.assertAlmostEqual(elo4, 0.0, places=9)
        elo_half_3 = implied_elo(0.5, seats=3)
        assert elo_half_3 is not None
        self.assertGreater(elo_half_3, 0.0)
        self.assertIsNone(implied_elo(0.0, seats=4))
        self.assertIsNone(implied_elo(1.0, seats=3))
        with self.assertRaises(ValueError):
            implied_elo(0.5, seats=1)

    def test_sampled_eval_extreme_temperatures(self) -> None:
        torch.manual_seed(0)
        policy = BuckshotPolicy(hidden=16)
        for temp in (1e-9, 1e9):
            res = evaluate_vs_search(
                policy, num_blocks=1, depth=2, budget=2_000, reload_samples=0, greedy=False, temperature=temp, seed=5, num_threads=1
            )
            self.assertEqual(res["matches"], 2)
        for bad_temp in (0.0, -1.0, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                evaluate_vs_search(
                    policy, num_blocks=1, depth=2, budget=2_000, reload_samples=0, greedy=False, temperature=bad_temp, seed=5, num_threads=1
                )


if __name__ == "__main__":
    unittest.main()
