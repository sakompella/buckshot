"""Tests of `BuckshotPolicy`, the PPO trainer and the PufferLib env. They skip
without PyTorch (and PufferLib), as in the NumPy-only dev shell."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest

import numpy as np

from buckshot_rl import NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, BuckshotVecEnv

HAVE_TORCH = importlib.util.find_spec("torch") is not None
HAVE_PUFFER = HAVE_TORCH and importlib.util.find_spec("pufferlib") is not None

if HAVE_TORCH:
    import torch

    from buckshot_rl.policy import MASKED_LOGIT, BuckshotPolicy, load_checkpoint, save_checkpoint
    from buckshot_rl.ppo import PPOConfig, evaluate_vs_random, parse_args, train_ppo


def random_batch(rows: int, seed: int = 0) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    generator = torch.Generator().manual_seed(seed)
    obs = torch.rand(rows, OBS_DIM, generator=generator)
    masks = (torch.rand(rows, NUM_ACTIONS, generator=generator) < 0.2).to(torch.uint8)
    masks[torch.arange(rows), torch.randint(NUM_ACTIONS, (rows,), generator=generator)] = 1
    return obs, masks, torch.rand(rows, PRIV_OBS_DIM, generator=generator)


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Policy(unittest.TestCase):
    def test_masked_actions_are_never_sampled_and_gradients_stay_finite(self) -> None:
        torch.manual_seed(0)
        policy = BuckshotPolicy(hidden=32)
        obs, masks, priv_obs = random_batch(64)
        for _ in range(50):
            actions, logprobs, entropy, values = policy.get_action_and_value(obs, masks, priv_obs)
            self.assertTrue(masks[torch.arange(64), actions].bool().all())
        illegal = masks.argmin(-1)
        _, illegal_logprobs, _, _ = policy.get_action_and_value(obs, masks, priv_obs, illegal)
        self.assertTrue((illegal_logprobs < MASKED_LOGIT / 2).all())
        names, parameters = zip(*policy.named_parameters(), strict=True)
        grads = torch.autograd.grad(logprobs.sum() + entropy.sum() + values.sum(), parameters)
        for name, grad in zip(names, grads, strict=True):
            self.assertTrue(torch.isfinite(grad).all(), name)

    def test_the_actor_never_reads_priv_obs(self) -> None:
        torch.manual_seed(0)
        policy = BuckshotPolicy(hidden=32, asymmetric=True)
        obs, masks, priv_a = random_batch(16, seed=1)
        priv_b = torch.rand_like(priv_a) * 10
        actions = masks.argmax(-1)
        actor = [p for name, p in policy.named_parameters() if name.startswith("actor")]
        results = []
        for priv_obs in (priv_a, priv_b):
            priv_obs = priv_obs.clone().requires_grad_(True)
            _, logprobs, _, value = policy.get_action_and_value(obs, masks, priv_obs, actions)
            (priv_grad,) = torch.autograd.grad(logprobs.sum(), priv_obs, allow_unused=True, retain_graph=True)
            self.assertIsNone(priv_grad)
            # The critic's loss is in the same backward pass in PPO: it must not reach the actor either.
            actor_grads = torch.autograd.grad(logprobs.sum() + value.pow(2).sum(), actor)
            results.append((policy.logits(obs, masks), actor_grads, value))
        torch.testing.assert_close(results[0][0], results[1][0], rtol=0, atol=0)
        for a, b in zip(results[0][1], results[1][1], strict=True):
            torch.testing.assert_close(a, b, rtol=0, atol=0)
        self.assertFalse(torch.equal(results[0][2], results[1][2]))

    def test_symmetric_critic_ignores_priv_obs_and_packing_matches(self) -> None:
        obs, masks, priv_obs = random_batch(8, seed=2)
        for asymmetric in (True, False):
            policy = BuckshotPolicy(hidden=16, asymmetric=asymmetric)
            parts = [obs, masks.float()] + ([priv_obs] if asymmetric else [])
            logits, value = policy.forward_eval(torch.cat(parts, dim=-1))
            torch.testing.assert_close(logits, policy.logits(obs, masks))
            torch.testing.assert_close(value.squeeze(-1), policy.value(obs, priv_obs if asymmetric else None))
        symmetric = BuckshotPolicy(hidden=16, asymmetric=False)
        torch.testing.assert_close(symmetric.value(obs, priv_obs), symmetric.value(obs))


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Training(unittest.TestCase):
    def check(self, config: PPOConfig) -> None:
        policy, history = train_ppo(config, log=False)
        self.assertEqual(len(history), config.total_timesteps // (config.num_envs * config.num_steps))
        for stats in history:
            self.assertGreater(stats["transitions"], 0)
            for name in ("policy_loss", "value_loss", "entropy", "approx_kl"):
                self.assertTrue(np.isfinite(stats[name]), (name, stats))
        result = history[-1]
        self.assertTrue(0 <= result["eval_win_rate"] <= 1)
        assert config.checkpoint_out is not None
        loaded, checkpoint = load_checkpoint(config.checkpoint_out)
        self.assertEqual(checkpoint["config"]["mode"], config.mode)
        obs, masks, priv_obs = random_batch(4)
        torch.testing.assert_close(loaded.logits(obs, masks), policy.logits(obs, masks))
        torch.testing.assert_close(loaded.value(obs, priv_obs), policy.value(obs, priv_obs))

    def test_vs_random(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ckpt.pt")
            config = PPOConfig(
                mode="vs-random",
                rounds=1,
                num_envs=16,
                num_steps=16,
                total_timesteps=16 * 16 * 3,
                hidden=32,
                eval_every=3,
                eval_episodes=32,
                checkpoint_out=path,
            )
            self.check(config)

    def test_self_play_against_a_pool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ckpt.pt")
            config = PPOConfig(
                mode="self-play",
                seats=3,
                rounds=1,
                num_envs=12,
                num_steps=16,
                total_timesteps=12 * 16 * 4,
                hidden=32,
                opponent_pool_size=2,
                opponent_pool_every=1,
                eval_every=4,
                eval_episodes=32,
                checkpoint_out=path,
            )
            self.check(config)

    def test_evaluate_vs_random_counts_episodes(self) -> None:
        policy = BuckshotPolicy(hidden=16)
        result = evaluate_vs_random(policy, seats=4, rounds=1, episodes=20, num_envs=8)
        self.assertEqual(result["episodes"], 20)
        self.assertTrue(-1 <= result["mean_return"] <= 1)

    def test_pinned_anchors_greedy_pool_and_critic_warmup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            anchor_path = os.path.join(tmp, "anchor.pt")
            ckpt_path = os.path.join(tmp, "ckpt.pt")
            save_checkpoint(anchor_path, BuckshotPolicy(hidden=32))
            for frac in (0.0, 0.5, 1.0):
                config = PPOConfig(
                    mode="self-play",
                    seats=2,
                    rounds=1,
                    num_envs=8,
                    num_steps=16,
                    total_timesteps=8 * 16 * 3,
                    hidden=32,
                    opponent_pool_size=1,
                    opponent_pool_every=1,
                    pin_init_opponent=True,
                    anchor_checkpoints=(anchor_path,),
                    opponent_greedy_frac=frac,
                    critic_warmup_updates=1,
                    eval_every=3,
                    eval_episodes=8,
                    checkpoint_out=ckpt_path,
                )
                self.check(config)

            init_path = os.path.join(tmp, "init.pt")
            init_policy = BuckshotPolicy(hidden=32)
            save_checkpoint(init_path, init_policy)
            warm_cfg = PPOConfig(
                mode="self-play",
                seats=2,
                rounds=1,
                num_envs=8,
                num_steps=16,
                total_timesteps=8 * 16 * 2,
                hidden=32,
                init_checkpoint=init_path,
                opponent_pool_size=2,
                critic_warmup_updates=2,
                eval_every=0,
            )
            trained, history = train_ppo(warm_cfg, log=False)
            self.assertEqual(len(history), 2)
            for name, param in trained.named_parameters():
                orig = init_policy.state_dict()[name]
                if name.startswith("actor"):
                    torch.testing.assert_close(param, orig, rtol=0, atol=0)
            critic_changed = any(
                not torch.equal(param, init_policy.state_dict()[name])
                for name, param in trained.named_parameters()
                if name.startswith("critic")
            )
            self.assertTrue(critic_changed)

            parsed = parse_args(["--no-pin-init-opponent", "--anchor-checkpoint", anchor_path, "--anchor-checkpoint", init_path])
            self.assertFalse(parsed.pin_init_opponent)
            self.assertEqual(parsed.anchor_checkpoints, (anchor_path, init_path))

        for bad in (
            PPOConfig(mode="vs-random", anchor_checkpoints=("a.pt",)),
            PPOConfig(mode="self-play", opponent_greedy_frac=1.5),
            PPOConfig(mode="self-play", critic_warmup_updates=-1),
            PPOConfig(mode="self-play", opponent_active_per_rollout=-1),
            PPOConfig(mode="self-play", checkpoint_every=-1),
            PPOConfig(mode="self-play", eval_episodes=-1),
        ):
            with self.assertRaises(ValueError):
                train_ppo(bad, log=False)

    def test_anneal_lr_active_subset_milestones_and_regret_eval(self) -> None:
        from buckshot_rl import generate_sft_dataset

        with tempfile.TemporaryDirectory() as tmp:
            regret_path = os.path.join(tmp, "regret.npz")
            ckpt_path = os.path.join(tmp, "run.pt")
            data = generate_sft_dataset(24, seats=2, depth=2, budget=1_000, num_threads=1)
            np.savez_compressed(regret_path, **data)

            config = PPOConfig(
                mode="self-play",
                seats=2,
                rounds=1,
                num_envs=8,
                num_steps=16,
                total_timesteps=8 * 16 * 3,
                hidden=32,
                anneal_lr=True,
                opponent_pool_size=4,
                opponent_pool_every=1,
                opponent_active_per_rollout=1,
                eval_every=2,
                eval_episodes=0,
                eval_regret_data=regret_path,
                checkpoint_every=2,
                checkpoint_out=ckpt_path,
            )
            policy, history = train_ppo(config, log=False)
            self.assertEqual(len(history), 3)
            self.assertGreater(history[0]["lr"], history[-1]["lr"])
            self.assertNotIn("eval_win_rate", history[1])
            self.assertIn("regret_mean_regret_pp", history[1])
            self.assertIn("regret_mean_regret_pp", history[2])
            self.assertTrue(os.path.exists(os.path.join(tmp, "run_u0002.pt")))
            self.assertTrue(os.path.exists(os.path.join(tmp, "run_u0003.pt")))
            loaded, meta = load_checkpoint(os.path.join(tmp, "run_u0002.pt"))
            self.assertEqual((meta["update"], meta["env_steps"]), (2, 8 * 16 * 2))
            obs, masks, _ = random_batch(4)
            self.assertTrue(torch.isfinite(loaded.logits(obs, masks)).all())
            parsed = parse_args(["--anneal-lr", "--eval-regret-data", regret_path, "--checkpoint-every", "5"])
            self.assertTrue(parsed.anneal_lr)
            self.assertEqual(parsed.eval_regret_data, regret_path)
            self.assertEqual(parsed.checkpoint_every, 5)
            final_loaded, _ = load_checkpoint(ckpt_path)
            torch.testing.assert_close(final_loaded.logits(obs, masks), policy.logits(obs, masks))


@unittest.skipUnless(HAVE_PUFFER, "needs torch and pufferlib")
class Puffer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Importing pufferlib links `resources` into the working directory: keep it out of the tree.
        cls.tmp = tempfile.TemporaryDirectory()
        cwd = os.getcwd()
        os.chdir(cls.tmp.name)
        try:
            import buckshot_rl.puffer as puffer
        finally:
            os.chdir(cwd)
        cls.puffer = puffer

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_packed_rows_match_the_vector(self) -> None:
        env = self.puffer.BuckshotPufferEnv(8, seats=3, rounds=1, controlled_seat=0, seed=5)
        reference = BuckshotVecEnv(8, seats=3, rounds=1, controlled_seat=0, seed=5)
        observations, _ = env.reset()
        reference.reset()
        self.assertEqual(observations.shape, (8, OBS_DIM + NUM_ACTIONS + PRIV_OBS_DIM))
        rng = np.random.default_rng(0)
        ended = 0
        for _ in range(200):
            np.testing.assert_array_equal(observations, np.concatenate([reference.obs, reference.action_masks, reference.priv_obs], axis=1))
            actions = reference.sample_legal_actions(rng)
            observations, rewards, terminals, truncations, infos = env.step(actions.astype(np.int32))
            reference.step(actions)
            np.testing.assert_array_equal(rewards, reference.rewards)
            np.testing.assert_array_equal(terminals, reference.terminals.astype(bool))
            self.assertIs(rewards, env.rewards)
            ended += int(terminals.sum())
            if terminals.any():
                self.assertEqual(set(infos[0]), {"episode_return", "win_rate"})
        self.assertGreater(ended, 0)

    def test_train_puffer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ckpt.pt")
            policy = self.puffer.train_puffer(
                rounds=1,
                num_envs=16,
                bptt_horizon=16,
                total_timesteps=16 * 16 * 3,
                hidden=32,
                device="cpu",
                data_dir=tmp,
                checkpoint_out=path,
            )
            for parameter in policy.parameters():
                self.assertTrue(torch.isfinite(parameter).all())
            loaded, _ = load_checkpoint(path)
            obs, masks, _ = random_batch(4)
            torch.testing.assert_close(loaded.logits(obs, masks), policy.logits(obs, masks))
        with self.assertRaises(ValueError):
            self.puffer.train_puffer(controlled_seat=None)


if __name__ == "__main__":
    unittest.main()
