"""Tests of `generate_sft_dataset` (NumPy only, as in the dev shell) and of the
SFT trainer and the PPO warm start (they skip without PyTorch)."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from typing import Any

import numpy as np

from buckshot_ml import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, generate_sft_dataset

HAVE_TORCH = importlib.util.find_spec("torch") is not None

if HAVE_TORCH:
    import torch

    from buckshot_ml.policy import BuckshotPolicy, load_checkpoint
    from buckshot_ml.ppo import PPOConfig, train_ppo
    from buckshot_ml.sft import SFTConfig, evaluate_regret, train_sft

SMALL = {"depth": 2, "budget": 2_000, "num_threads": 1}


class Dataset(unittest.TestCase):
    def test_shapes_dtypes_and_labels(self) -> None:
        for seats in (2, 3, 4):
            data = generate_sft_dataset(30, seats=seats, seed=1, **SMALL)
            expected = {
                "obs": ((30, OBS_DIM), np.float32),
                "action_masks": ((30, NUM_ACTIONS), np.uint8),
                "priv_obs": ((30, PRIV_OBS_DIM), np.float32),
                "best_actions": ((30,), np.int64),
                "move_scores": ((30, NUM_ACTIONS), np.float32),
                "best_values": ((30,), np.float32),
            }
            self.assertEqual({key: (array.shape, array.dtype) for key, array in data.items()}, expected)
            rows = np.arange(30)
            best = data["best_actions"]
            masks, scores, values = data["action_masks"], data["move_scores"], data["best_values"]
            np.testing.assert_array_equal(masks[rows, best], 1)
            np.testing.assert_array_equal(scores[rows, best], values)
            self.assertTrue(((values >= 0) & (values <= 1)).all())
            np.testing.assert_array_equal(scores[masks == 0], -1.0)
            legal = scores[masks == 1]
            self.assertTrue(((legal >= 0) & (legal <= 1)).all())
            np.testing.assert_array_equal(scores.max(axis=1), values)
            self.assertTrue((masks.sum(axis=1) > 1).all(), "forced decisions are skipped")
            np.testing.assert_array_equal(data["obs"][:, seats - 2], 1.0)

    def test_rows_keep_their_history_when_asked(self) -> None:
        plain = generate_sft_dataset(30, seats=3, seed=2, **SMALL)
        with_history = generate_sft_dataset(30, seats=3, seed=2, with_history=True, **SMALL)
        self.assertNotIn("history", plain)
        history = with_history.pop("history")
        self.assertEqual((history.shape, history.dtype), ((30, HISTORY_LEN, HISTORY_DIM), np.float32))
        self.assertTrue(((history >= 0) & (history <= 1)).all())
        self.assertTrue(history[:, :, 0].any())
        for key in plain:
            np.testing.assert_array_equal(plain[key], with_history[key], key)

    def test_runs_are_deterministic(self) -> None:
        one = generate_sft_dataset(25, seats=3, seed=9, **SMALL)
        again = generate_sft_dataset(25, seats=3, seed=9, **SMALL)
        threaded = generate_sft_dataset(25, seats=3, seed=9, **(SMALL | {"num_threads": 3}))
        for key in one:
            np.testing.assert_array_equal(one[key], again[key], key)
            np.testing.assert_array_equal(one[key], threaded[key], key)
        other = generate_sft_dataset(25, seats=3, seed=10, **SMALL)
        self.assertFalse(np.array_equal(one["obs"], other["obs"]))
        softmax = generate_sft_dataset(25, seats=2, seed=4, expert_play_prob=0.0, explore_temp=0.05, **SMALL)
        softmax_threaded = generate_sft_dataset(
            25, seats=2, seed=4, expert_play_prob=0.0, explore_temp=0.05, **(SMALL | {"num_threads": 3})
        )
        for key in softmax:
            np.testing.assert_array_equal(softmax[key], softmax_threaded[key], key)

    def test_invalid_configs_raise_value_error(self) -> None:
        for bad in (
            {"seats": 5},
            {"seats": 3, "reload_samples": 2},
            {"expert_play_prob": 1.5},
            {"explore_temp": -0.1},
            {"explore_temp": float("nan")},
            {"depth": 0},
            {"budget": 0},
        ):
            with self.assertRaises(ValueError, msg=str(bad)):
                generate_sft_dataset(4, **(SMALL | bad))


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Training(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.data = generate_sft_dataset(1500, seed=0, depth=3, budget=5_000, num_threads=0)

    def config(self, **overrides: Any) -> SFTConfig:
        base: dict[str, Any] = {"hidden": 64, "epochs": 6, "batch_size": 128, "lr": 3e-3, "eval_episodes": 32, "device": "cpu"}
        return SFTConfig(**(base | overrides))

    def test_training_lowers_regret(self) -> None:
        for loss in ("ce", "kl"):
            torch.manual_seed(0)
            untrained = evaluate_regret(BuckshotPolicy(hidden=64), {key: array[-150:] for key, array in self.data.items()})
            policy, history, summary = train_sft(self.config(loss=loss), self.data, log=False)
            self.assertEqual(len(history), 6)
            for stats in history:
                for name in ("train_loss", "val_loss", "val_top1_acc", "val_mean_regret_pp", "val_blunder_pct"):
                    self.assertTrue(np.isfinite(stats[name]), (loss, name, stats))
            self.assertLess(history[-1]["train_loss"], history[0]["train_loss"], loss)
            self.assertLess(summary["val_mean_regret_pp"], untrained["mean_regret_pp"], loss)
            self.assertGreater(summary["val_top1_acc"], untrained["top1_acc"], loss)
            self.assertEqual(summary["val_mean_regret_pp"], min(stats["val_mean_regret_pp"] for stats in history), "the best epoch is kept")
            self.assertTrue(0 <= summary["eval_win_rate"] <= 1)

    def test_evaluate_regret(self) -> None:
        policy = BuckshotPolicy(hidden=16)
        result = evaluate_regret(policy, self.data)
        self.assertTrue(0 <= result["top1_acc"] <= 1)
        self.assertGreaterEqual(result["mean_regret_pp"], 0)
        self.assertTrue(0 <= result["blunder_pct"] <= 100)
        # Every legal move scored as the best: no regret whatever the policy plays.
        level = dict(self.data)
        level["move_scores"] = np.where(self.data["action_masks"] == 1, self.data["best_values"][:, None], -1.0).astype(np.float32)
        tied = evaluate_regret(policy, level)
        self.assertEqual((tied["mean_regret_pp"], tied["blunder_pct"]), (0.0, 0.0))

    def test_checkpoint_warm_starts_ppo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sft_path, ppo_path, data_path = (os.path.join(tmp, name) for name in ("sft.pt", "ppo.pt", "data.npz"))
            sft_config = self.config(epochs=2, eval_episodes=0, checkpoint_out=sft_path, save_data=data_path)
            policy, _, summary = train_sft(sft_config, self.data, log=False)
            loaded, checkpoint = load_checkpoint(sft_path)
            self.assertEqual(checkpoint["summary"], summary)
            self.assertEqual(checkpoint["policy"], {"hidden": 64, "asymmetric": True})
            obs = torch.as_tensor(self.data["obs"][:8])
            masks = torch.as_tensor(self.data["action_masks"][:8])
            torch.testing.assert_close(loaded.logits(obs, masks), policy.logits(obs, masks))
            from_file = SFTConfig(**(vars(sft_config) | {"save_data": None, "load_data": data_path, "checkpoint_out": None}))
            reloaded, _, _ = train_sft(from_file, log=False)
            torch.testing.assert_close(reloaded.logits(obs, masks), policy.logits(obs, masks))

            # lr 0 keeps the loaded weights, so the trained policy is the SFT one; its shape replaces hidden=32.
            ppo = PPOConfig(
                mode="self-play",
                rounds=1,
                hidden=32,
                num_envs=8,
                num_steps=8,
                total_timesteps=8 * 8 * 2,
                lr=0.0,
                opponent_pool_size=2,
                eval_every=2,
                eval_episodes=8,
                init_checkpoint=sft_path,
                checkpoint_out=ppo_path,
            )
            warm, history = train_ppo(ppo, log=False)
            self.assertEqual(len(history), 2)
            self.assertEqual((warm.hidden, warm.asymmetric), (64, True))
            torch.testing.assert_close(warm.logits(obs, masks), policy.logits(obs, masks))
            _, saved = load_checkpoint(ppo_path)
            self.assertEqual((saved["config"]["hidden"], saved["config"]["init_checkpoint"]), (64, sft_path))


if __name__ == "__main__":
    unittest.main()
