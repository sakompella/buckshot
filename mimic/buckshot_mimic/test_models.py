"""Tests of the persona-conditioned policies (they skip without PyTorch)."""

from __future__ import annotations

import importlib.util
import unittest

import numpy as np

from buckshot_rl import NUM_ACTIONS, BuckshotVecEnv

HAVE_TORCH = importlib.util.find_spec("torch") is not None

if HAVE_TORCH:
    import torch

    from buckshot_mimic.models import (
        EFFORT_LOOPS,
        ConditionedEntityHistoryPolicy,
        LoopedConditionedEntityHistoryPolicy,
        PersonaBound,
        final_logits,
    )

SMALL = {"d_model": 32, "n_heads": 4}
VOCAB = (3, 7, 5)


def decisions(steps: int = 6) -> tuple[torch.Tensor, ...]:
    """`(obs, masks, history)` of two-seat decisions under random legal moves."""
    env = BuckshotVecEnv(4, seats=2, rounds=3, seed=1, with_history=True)
    env.reset()
    rng = np.random.default_rng(1)
    rows = []
    for _ in range(steps):
        rows.append(tuple(array.copy() for array in (env.obs, env.action_masks, env.history)))
        env.step(env.sample_legal_actions(rng))
    return tuple(torch.as_tensor(np.concatenate(parts)) for parts in zip(*rows, strict=True))


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class Personas(unittest.TestCase):
    def test_a_bound_persona_masks_illegal_actions_and_the_persona_changes_the_logits(self) -> None:
        torch.manual_seed(0)
        obs, masks, history = decisions()
        model = ConditionedEntityHistoryPolicy(*VOCAB, **SMALL).eval()
        with torch.no_grad():
            a = PersonaBound(model, 0, 1, 2).logits(obs, masks, history)
            b = PersonaBound(model, 1, 4, 3).logits(obs, masks, history)
        self.assertEqual(a.shape, (len(obs), NUM_ACTIONS))
        self.assertTrue((a[masks == 0] < -1e8).all())
        self.assertFalse(torch.allclose(a[masks > 0], b[masks > 0]))

    def test_a_looped_row_ends_at_its_own_loop_whatever_else_is_in_the_batch(self) -> None:
        torch.manual_seed(0)
        obs, masks, history = (x[:2] for x in decisions())
        model = LoopedConditionedEntityHistoryPolicy(*VOCAB, **SMALL).eval()
        ids = torch.zeros(2, dtype=torch.long)
        effort = torch.tensor([0, len(EFFORT_LOOPS) - 1])
        with torch.no_grad():
            outs = model.persona_logits(obs, masks, history, ids, effort, ids)
            together = final_logits(model, outs, effort)
            alone = final_logits(model, model.persona_logits(obs[:1], masks[:1], history[:1], ids[:1], effort[:1], ids[:1]), effort[:1])
        self.assertEqual(len(outs), max(EFFORT_LOOPS))
        torch.testing.assert_close(together[:1], alone)
        torch.testing.assert_close(together[1], outs[-1][1])


if __name__ == "__main__":
    unittest.main()
