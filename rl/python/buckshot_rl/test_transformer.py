"""Tests of `EntityHistoryPolicy` and its place in the SFT, PPO and evaluation pipelines (they skip without PyTorch)."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

import numpy as np

from buckshot_rl import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, BuckshotVecEnv, generate_sft_dataset

HAVE_TORCH = importlib.util.find_spec("torch") is not None
PPO_100M = os.environ.get("BUCKSHOT_PPO_100M", "")

if HAVE_TORCH:
    import torch

    from buckshot_rl.eval import evaluate_vs_search
    from buckshot_rl.eval import main as eval_main
    from buckshot_rl.policy import MASKED_LOGIT, BuckshotPolicy, load_checkpoint, save_checkpoint
    from buckshot_rl.ppo import PPOConfig, parse_args, train_ppo
    from buckshot_rl.sft import SFTConfig, evaluate_regret, train_sft
    from buckshot_rl.transformer import EntityHistoryPolicy

SMALL = {"d_model": 32, "n_heads": 4}


def decisions(seats: int, steps: int, seed: int = 0) -> tuple[torch.Tensor, ...]:
    """`(obs, masks, priv_obs, history)` of self-play decisions under random legal moves, the first ones included."""
    env = BuckshotVecEnv(8, seats=seats, rounds=3, seed=seed, with_history=True)
    env.reset()
    rng = np.random.default_rng(seed)
    rows: list[tuple[np.ndarray, ...]] = []
    for _ in range(steps):
        rows.append(tuple(array.copy() for array in (env.obs, env.action_masks, env.priv_obs, env.history)))
        env.step(env.sample_legal_actions(rng))
    return tuple(torch.as_tensor(np.concatenate(parts)) for parts in zip(*rows, strict=True))


def finite_grads(policy: torch.nn.Module, loss: torch.Tensor) -> list[str]:
    names, parameters = zip(*policy.named_parameters(), strict=True)
    grads = torch.autograd.grad(loss, parameters, allow_unused=True)
    return [name for name, grad in zip(names, grads, strict=True) if grad is not None and not torch.isfinite(grad).all()]


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Policy(unittest.TestCase):
    def test_an_empty_history_gives_finite_outputs_and_gradients(self) -> None:
        torch.manual_seed(0)
        env = BuckshotVecEnv(16, seats=4, seed=3, with_history=True)
        env.reset()
        self.assertEqual(env.history.shape, (16, HISTORY_LEN, HISTORY_DIM))
        self.assertTrue((env.history == 0).all(), "the first decision of every match has no turn")
        obs, masks, priv_obs, history = (torch.as_tensor(a) for a in (env.obs, env.action_masks, env.priv_obs, env.history))
        policy = EntityHistoryPolicy(**SMALL)
        actions, logprobs, entropy, values = policy.get_action_and_value(obs, masks, priv_obs, history=history)
        for name, out in (("logprobs", logprobs), ("entropy", entropy), ("values", values)):
            self.assertTrue(torch.isfinite(out).all(), name)
        self.assertTrue(masks[torch.arange(16), actions].bool().all())
        self.assertEqual(finite_grads(policy, logprobs.sum() + entropy.sum() + values.pow(2).sum()), [])
        with self.assertRaises(ValueError):
            policy.logits(obs, masks)

    def test_every_table_size_masks_and_trains(self) -> None:
        for seats in (2, 3, 4):
            torch.manual_seed(seats)
            obs, masks, priv_obs, history = decisions(seats, 40, seed=seats)
            self.assertTrue((history[..., 0] == 1).any(), "later decisions have turns")
            policy = EntityHistoryPolicy(**SMALL)
            for _ in range(5):
                actions, logprobs, entropy, values = policy.get_action_and_value(obs, masks, priv_obs, history=history)
                self.assertTrue(masks[torch.arange(len(actions)), actions].bool().all(), seats)
            logits = policy.logits(obs, masks, history)
            self.assertTrue((logits[masks == 0] == MASKED_LOGIT).all())
            self.assertTrue(torch.isfinite(logits[masks == 1]).all())
            self.assertEqual(finite_grads(policy, logprobs.sum() + entropy.sum() + values.pow(2).sum()), [], seats)

    def test_the_actor_never_reads_priv_obs(self) -> None:
        torch.manual_seed(0)
        obs, masks, priv_obs, history = decisions(3, 10)
        policy = EntityHistoryPolicy(**SMALL)
        other = torch.rand_like(priv_obs) * 10
        torch.testing.assert_close(
            policy.get_action_and_value(obs, masks, priv_obs, masks.argmax(-1), history)[1],
            policy.get_action_and_value(obs, masks, other, masks.argmax(-1), history)[1],
            rtol=0,
            atol=0,
        )
        self.assertFalse(torch.equal(policy.value(obs, priv_obs, history), policy.value(obs, other, history)))

    def test_shared_heads_follow_a_swap_of_opponents(self) -> None:
        """With the seat offset embeddings zeroed and no turns, swapping opponents +1 and +2 swaps their actions' logits."""
        torch.manual_seed(1)
        obs, masks, priv_obs, history = decisions(4, 30, seed=7)
        history = torch.zeros_like(history)
        policy = EntityHistoryPolicy(**SMALL).eval()
        with torch.no_grad():
            policy.seat_offset.zero_()
        swapped = obs.clone()
        block = slice(91 + 20, 91 + 40), slice(91 + 40, 91 + 60)
        swapped[:, block[0]], swapped[:, block[1]] = obs[:, block[1]], obs[:, block[0]]
        # The action of each (seat, item) with +1 and +2 exchanged.
        swap = {1: 2, 2: 1, 3: 3}
        perm = list(range(4)) + list(range(4, 11))
        perm[1], perm[2] = 2, 1
        perm += [11 + swap[o] - 1 for o in (1, 2, 3)]
        perm += [14 + (swap[o] - 1) * 7 + i for o in (1, 2, 3) for i in range(7)]
        perm += [35 + (swap[o] - 1) * 3 + swap[t] - 1 for o in (1, 2, 3) for t in (1, 2, 3)]
        self.assertEqual(sorted(perm), list(range(NUM_ACTIONS)))
        everything = torch.ones_like(masks)
        with torch.no_grad():
            logits = policy.logits(obs, everything, history)
            logits_swapped = policy.logits(swapped, everything, history)
            torch.testing.assert_close(logits_swapped, logits[:, perm], rtol=1e-4, atol=1e-5)
            torch.testing.assert_close(policy.value(swapped, priv_obs, history), policy.value(obs, priv_obs, history), rtol=1e-4, atol=1e-5)

    def test_checkpoints_round_trip_and_old_ones_load_as_mlps(self) -> None:
        torch.manual_seed(0)
        obs, masks, priv_obs, history = decisions(2, 10)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "eh.pt")
            policy = EntityHistoryPolicy(d_model=32, n_heads=2, entity_layers=3, history_layers=2, ffn_mult=3, asymmetric=False)
            save_checkpoint(path, policy, note="x")
            loaded, checkpoint = load_checkpoint(path)
            self.assertIsInstance(loaded, EntityHistoryPolicy)
            self.assertEqual(checkpoint["arch"], "entity_history")
            self.assertEqual(checkpoint["policy"], policy.spec())
            torch.testing.assert_close(loaded.logits(obs, masks, history), policy.logits(obs, masks, history))
            torch.testing.assert_close(loaded.value(obs, None, history), policy.value(obs, None, history))
            old = os.path.join(tmp, "old.pt")
            mlp = BuckshotPolicy(hidden=16)
            torch.save({"state_dict": mlp.state_dict(), "policy": {"hidden": 16, "asymmetric": True}}, old)
            loaded_mlp, _ = load_checkpoint(old)
            self.assertIsInstance(loaded_mlp, BuckshotPolicy)
            torch.testing.assert_close(loaded_mlp.logits(obs, masks, history), mlp.logits(obs, masks))

    @unittest.skipUnless(os.path.isfile(PPO_100M), "set BUCKSHOT_PPO_100M to the ppo-100m checkpoint")
    def test_the_ppo_100m_checkpoint_still_loads(self) -> None:
        policy, checkpoint = load_checkpoint(PPO_100M)
        self.assertNotIn("arch", checkpoint)
        self.assertIsInstance(policy, BuckshotPolicy)
        self.assertFalse(policy.needs_history)
        obs, masks, priv_obs, _ = decisions(2, 5)
        logits = policy.logits(obs, masks)
        self.assertTrue(masks[torch.arange(len(obs)), logits.argmax(-1)].bool().all())
        self.assertTrue(torch.isfinite(policy.value(obs, priv_obs)).all())

    def test_critic_warmup_preserves_entity_history_actor(self) -> None:
        torch.manual_seed(0)
        obs, masks, priv_obs, history = decisions(2, 12, seed=4)
        self.assertTrue((history[..., 0] == 1).any())
        with tempfile.TemporaryDirectory() as tmp:
            init_path = os.path.join(tmp, "eh_init.pt")
            init_policy = EntityHistoryPolicy(**SMALL)
            save_checkpoint(init_path, init_policy)
            with torch.no_grad():
                before_logits = init_policy.logits(obs, masks, history)
            cfg = PPOConfig(
                mode="self-play",
                seats=2,
                rounds=1,
                num_envs=8,
                num_steps=16,
                total_timesteps=8 * 16 * 2,
                init_checkpoint=init_path,
                opponent_pool_size=2,
                critic_warmup_updates=2,
                eval_every=0,
            )
            trained, stats = train_ppo(cfg, log=False)
            self.assertEqual(len(stats), 2)
            critic_names = {f"critic.{name}" for name, _ in trained.critic.named_parameters()}
            for name, param in trained.named_parameters():
                orig = init_policy.state_dict()[name]
                if name not in critic_names:
                    torch.testing.assert_close(param, orig, rtol=0, atol=0, msg=name)
            critic_changed = any(
                not torch.equal(param, init_policy.state_dict()[name]) for name, param in trained.named_parameters() if name in critic_names
            )
            self.assertTrue(critic_changed)
            with torch.no_grad():
                after_logits = trained.logits(obs, masks, history)
            torch.testing.assert_close(after_logits, before_logits, rtol=0, atol=0)
            self.assertTrue(torch.isfinite(trained.value(obs, priv_obs, history)).all())


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Pipeline(unittest.TestCase):
    def test_sft_then_ppo_against_an_mlp_anchor_then_eval(self) -> None:
        data = generate_sft_dataset(300, seats=2, depth=2, budget=2_000, num_threads=0, with_history=True)
        self.assertEqual(data["history"].shape, (300, HISTORY_LEN, HISTORY_DIM))
        shape = {"arch": "entity_history", "d_model": 32, "n_heads": 4, "entity_layers": 1, "history_layers": 1}
        with tempfile.TemporaryDirectory() as tmp:
            sft_path, anchor_path, ppo_path, data_path = (os.path.join(tmp, name) for name in ("sft.pt", "anchor.pt", "ppo.pt", "d.npz"))
            sft_config = SFTConfig(
                epochs=2, batch_size=64, eval_episodes=8, device="cpu", checkpoint_out=sft_path, save_data=data_path, **shape
            )
            policy, history, summary = train_sft(sft_config, data, log=False)
            self.assertTrue(np.isfinite(history[-1]["train_loss"]))
            self.assertTrue(0 <= summary["eval_win_rate"] <= 1)
            regret = evaluate_regret(policy, data)
            self.assertGreaterEqual(regret["mean_regret_pp"], 0)
            with self.assertRaises(ValueError):
                evaluate_regret(policy, {key: value for key, value in data.items() if key != "history"})
            with self.assertRaises(ValueError):
                train_sft(SFTConfig(epochs=1, **shape), {key: value for key, value in data.items() if key != "history"}, log=False)
            reloaded, _, _ = train_sft(
                SFTConfig(epochs=2, batch_size=64, eval_episodes=0, device="cpu", load_data=data_path, **shape), log=False
            )
            self.assertIsInstance(reloaded, EntityHistoryPolicy)

            save_checkpoint(anchor_path, BuckshotPolicy(hidden=16))
            ppo = PPOConfig(
                mode="self-play",
                seats=2,
                rounds=1,
                num_envs=8,
                num_steps=16,
                total_timesteps=8 * 16 * 3,
                init_checkpoint=sft_path,
                opponent_pool_size=2,
                opponent_pool_every=1,
                anchor_checkpoints=(anchor_path,),
                eval_every=3,
                eval_episodes=8,
                checkpoint_out=ppo_path,
            )
            trained, stats = train_ppo(ppo, log=False)
            self.assertIsInstance(trained, EntityHistoryPolicy)
            self.assertEqual(len(stats), 3)
            for row in stats:
                for name in ("policy_loss", "value_loss", "entropy", "approx_kl"):
                    self.assertTrue(np.isfinite(row[name]), (name, row))
            loaded, checkpoint = load_checkpoint(ppo_path)
            self.assertEqual((checkpoint["config"]["arch"], checkpoint["config"]["d_model"]), ("entity_history", 32))

            plain_path = os.path.join(tmp, "plain.npz")
            np.savez_compressed(plain_path, **{key: value for key, value in data.items() if key != "history"})
            with self.assertRaises(ValueError):
                train_ppo(PPOConfig(**(vars(ppo) | {"eval_regret_data": plain_path, "checkpoint_out": None})), log=False)

            # An MLP learner against an entity_history anchor.
            mlp_run = PPOConfig(**(vars(ppo) | {"init_checkpoint": None, "anchor_checkpoints": (ppo_path,), "checkpoint_out": None}))
            mlp_run.hidden = 16
            mlp_policy, _ = train_ppo(mlp_run, log=False)
            self.assertIsInstance(mlp_policy, BuckshotPolicy)

            result = evaluate_vs_search(loaded, num_blocks=2, depth=2, budget=20_000, reload_samples=0, num_threads=1, bootstrap_samples=50)
            self.assertEqual((result["matches"], result["rounds"]), (4, 12))
            json_path = os.path.join(tmp, "eval.json")
            eval_main(
                ["--checkpoint", ppo_path, "--blocks", "2", "--depth", "2", "--budget", "20000", "--reload-samples", "0"]
                + ["--device", "cpu", "--json-out", json_path]
            )
            self.assertTrue(os.path.exists(json_path))

    def test_fresh_entity_history_ppo_vs_random_and_flags(self) -> None:
        config = PPOConfig(
            mode="vs-random",
            seats=3,
            rounds=1,
            num_envs=8,
            num_steps=8,
            total_timesteps=8 * 8 * 2,
            arch="entity_history",
            d_model=32,
            eval_every=2,
            eval_episodes=8,
        )
        policy, stats = train_ppo(config, log=False)
        self.assertIsInstance(policy, EntityHistoryPolicy)
        self.assertTrue(0 <= stats[-1]["eval_win_rate"] <= 1)
        flags = ["--arch", "entity_history", "--d-model", "128", "--n-heads", "8", "--entity-layers", "3", "--history-layers", "2"]
        parsed = parse_args(flags)
        self.assertEqual(
            (parsed.arch, parsed.d_model, parsed.n_heads, parsed.entity_layers, parsed.history_layers), ("entity_history", 128, 8, 3, 2)
        )

    def test_ppo_update_uneven_batch_and_post_warmup_unfreeze(self) -> None:
        from buckshot_rl.ppo import ppo_update

        torch.manual_seed(0)
        obs, masks, priv_obs, history = decisions(2, 6, seed=9)
        n = 33
        obs, masks, priv_obs, history = obs[:n], masks[:n], priv_obs[:n], history[:n]
        policy = EntityHistoryPolicy(**SMALL)
        with torch.no_grad():
            actions, logprobs, _, _ = policy.get_action_and_value(obs, masks, priv_obs, history=history)
        empty = ppo_update(
            policy,
            torch.optim.Adam(policy.parameters(), lr=1e-3),
            {
                "obs": obs[:0].numpy(),
                "action_masks": masks[:0].numpy(),
                "priv_obs": priv_obs[:0].numpy(),
                "actions": actions[:0].numpy(),
                "logprobs": logprobs[:0].numpy(),
                "advantages": np.zeros(0, np.float32),
                "returns": np.zeros(0, np.float32),
                "history": history[:0].numpy(),
            },
            PPOConfig(num_minibatches=4, update_epochs=2),
            torch.device("cpu"),
        )
        self.assertTrue(all(v == 0.0 for v in empty.values()))

        # Global advantage normalization keeps exact gradients invariant to permutation/length grouping.
        base_batch = {
            "obs": obs.numpy(),
            "action_masks": masks.numpy(),
            "priv_obs": priv_obs.numpy(),
            "actions": actions.numpy(),
            "logprobs": logprobs.numpy(),
            "advantages": np.linspace(-2.0, 2.0, n, dtype=np.float32),
            "returns": np.linspace(-1.0, 1.0, n, dtype=np.float32),
            "history": history.numpy(),
        }
        stats_uneven = ppo_update(
            policy,
            torch.optim.Adam(policy.parameters(), lr=1e-3),
            base_batch,
            PPOConfig(num_minibatches=4, update_epochs=2),
            torch.device("cpu"),
        )
        self.assertTrue(all(np.isfinite(v) for v in stats_uneven.values()))

        # Verify that after critic_warmup_updates=1 ends, update 2 trains the shared encoder/actor too.
        with tempfile.TemporaryDirectory() as tmp:
            init_path = os.path.join(tmp, "eh_unfreeze.pt")
            init_policy = EntityHistoryPolicy(**SMALL)
            save_checkpoint(init_path, init_policy)
            trained, run_stats = train_ppo(
                PPOConfig(
                    mode="self-play",
                    seats=2,
                    rounds=1,
                    num_envs=8,
                    num_steps=16,
                    total_timesteps=8 * 16 * 2,
                    init_checkpoint=init_path,
                    opponent_pool_size=2,
                    critic_warmup_updates=1,
                    eval_every=0,
                ),
                log=False,
            )
            self.assertEqual(len(run_stats), 2)
            with torch.no_grad():
                before = init_policy.logits(obs, masks, history)
                after = trained.logits(obs, masks, history)
            self.assertFalse(torch.equal(before, after))


if __name__ == "__main__":
    unittest.main()
