"""Tests of `RolloutRecorder`: per-seat transitions and GAE, with hand-computed numbers."""

from __future__ import annotations

import unittest
from collections.abc import Sequence

import numpy as np

from buckshot_ml import HISTORY_DIM, HISTORY_LEN, MAX_SEATS, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, RolloutRecorder

GAMMA, LAMBDA = 0.9, 0.8


def act(recorder: RolloutRecorder, seats: list[int], values: list[float], record: list[bool] | None = None, logprob: float = 0.0) -> None:
    n = len(seats)
    recorder.act(
        np.array(seats),
        np.zeros((n, OBS_DIM), np.float32),
        np.ones((n, NUM_ACTIONS), np.uint8),
        np.zeros((n, PRIV_OBS_DIM), np.float32),
        np.zeros(n, np.int64),
        np.full(n, logprob, np.float32),
        np.array(values, np.float32),
        record=None if record is None else np.array(record),
    )


def observe(recorder: RolloutRecorder, seat_rewards: Sequence[Sequence[float]], terminals: list[int]) -> None:
    rewards = np.zeros((len(terminals), MAX_SEATS), np.float32)
    rewards[:, : len(seat_rewards[0])] = seat_rewards
    recorder.observe(rewards, np.array(terminals, np.uint8))


class Stitching(unittest.TestCase):
    def test_four_seats_across_a_match_end_and_a_rollout_boundary(self) -> None:
        recorder = RolloutRecorder(1, 6)
        recorder.begin()
        third = -1 / 3
        for seat, value, rewards, terminal in [
            (0, 0.1, [0, 0, 0, 0], 0),
            (1, 0.2, [0, 0, 0, 0], 0),
            (2, 0.3, [0.5, 0, 0, 0], 0),  # seat 0 acts next: its reward comes with that decision
            (0, 0.4, [1, third, third, third], 1),  # seat 3 never chose: its reward has no transition
            (3, 0.5, [0, 0, 0, 0], 0),
            (1, 0.6, [0, 0.25, 0, 0], 0),
        ]:
            act(recorder, [seat], [value], logprob=-value)
            observe(recorder, [rewards], [terminal])
        recorder.finish(np.array([3]), np.array([0.7], np.float32))

        rows = slice(MAX_SEATS, MAX_SEATS + 6)
        np.testing.assert_array_equal(recorder.closed[rows, 0], [True, True, True, True, True, False])
        np.testing.assert_allclose(recorder.rewards[rows, 0][:5], [0.5, third, third, 1, 0], rtol=1e-6)
        np.testing.assert_array_equal(recorder.dones[rows, 0][:5], [False, True, True, True, False])
        np.testing.assert_allclose(recorder.next_values[rows, 0][:5], [0.4, 0, 0, 0, 0.7], rtol=1e-6)
        batch = recorder.batch(GAMMA, LAMBDA)
        last = 1 - 0.4
        expected = [0.5 + GAMMA * 0.4 - 0.1 + GAMMA * LAMBDA * last, third - 0.2, third - 0.3, last, GAMMA * 0.7 - 0.5]
        np.testing.assert_allclose(batch["advantages"], expected, rtol=1e-5)
        np.testing.assert_allclose(batch["returns"], np.array(expected) + [0.1, 0.2, 0.3, 0.4, 0.5], rtol=1e-5)

        # Seat 1's open transition (value 0.6, reward 0.25 so far) is carried into row 1.
        recorder.begin()
        act(recorder, [1], [0.9], logprob=-0.9)
        observe(recorder, [[0, 0, 0, 0]], [0])
        recorder.finish(np.array([1]), np.array([1.1], np.float32))
        batch = recorder.batch(GAMMA, LAMBDA)
        tail = GAMMA * 1.1 - 0.9
        np.testing.assert_allclose(batch["advantages"], [0.25 + GAMMA * 0.9 - 0.6 + GAMMA * LAMBDA * tail, tail], rtol=1e-5)
        np.testing.assert_allclose(batch["logprobs"], [-0.6, -0.9], rtol=1e-6)

    def test_two_seats_recording_one_learner(self) -> None:
        # Seat 0 learns; seat 1 is a frozen opponent. Seat 0 shoots a blank at itself at step 2 and goes again.
        recorder = RolloutRecorder(1, 5)
        recorder.begin()
        for seat, value, rewards, terminal in [
            (0, 0.1, [0, 0], 0),
            (1, 0.0, [0.3, 0], 0),
            (0, 0.2, [0.2, 0], 0),
            (0, 0.3, [-1, 1], 1),
            (1, 0.0, [0, 0], 0),
        ]:
            act(recorder, [seat], [value], record=[seat == 0])
            observe(recorder, [rewards], [terminal])
        recorder.finish(np.array([1]), np.array([0.0], np.float32), record=np.array([False]))

        rows = slice(MAX_SEATS, MAX_SEATS + 5)
        np.testing.assert_array_equal(recorder.closed[rows, 0], [True, False, True, True, False])
        last = -1 - 0.3
        middle = 0.2 + GAMMA * 0.3 - 0.2 + GAMMA * LAMBDA * last
        first = 0.3 + GAMMA * 0.2 - 0.1 + GAMMA * LAMBDA * middle
        np.testing.assert_allclose(recorder.batch(GAMMA, LAMBDA)["advantages"], [first, middle, last], rtol=1e-5)

    def test_one_seat_is_plain_gae(self) -> None:
        rng = np.random.default_rng(0)
        steps = 40
        rewards = rng.normal(size=steps).astype(np.float32)
        terminals = (rng.random(steps) < 0.2).astype(np.uint8)
        values = rng.normal(size=steps + 1).astype(np.float32)
        recorder = RolloutRecorder(1, steps)
        recorder.begin()
        for t in range(steps):
            act(recorder, [0], [values[t]])
            observe(recorder, [[rewards[t]]], [terminals[t]])
        recorder.finish(np.array([0]), values[steps:])

        expected = np.zeros(steps)
        following = 0.0
        for t in reversed(range(steps)):
            live = 1.0 - terminals[t]
            delta = rewards[t] + GAMMA * values[t + 1] * live - values[t]
            following = delta + GAMMA * LAMBDA * live * following
            expected[t] = following
        np.testing.assert_allclose(recorder.batch(GAMMA, LAMBDA)["advantages"], expected, rtol=1e-4, atol=1e-5)


class History(unittest.TestCase):
    def test_histories_are_kept_and_carried_like_observations(self) -> None:
        recorder = RolloutRecorder(1, 2, use_history=True)
        with self.assertRaises(ValueError):
            act(recorder, [0], [0.0])
        recorder.begin()
        for step, seat in enumerate([0, 1]):
            history = np.full((1, HISTORY_LEN, HISTORY_DIM), step + 1, np.float32)
            recorder.act(
                np.array([seat]),
                np.zeros((1, OBS_DIM), np.float32),
                np.ones((1, NUM_ACTIONS), np.uint8),
                np.zeros((1, PRIV_OBS_DIM), np.float32),
                np.zeros(1, np.int64),
                np.zeros(1, np.float32),
                np.zeros(1, np.float32),
                history=history,
            )
            observe(recorder, [[0, 0]], [0])
        recorder.finish(np.array([0]), np.array([0.0], np.float32))
        # Seat 0's transition closed with its own history.
        np.testing.assert_array_equal(recorder.batch(GAMMA, LAMBDA)["history"], np.ones((1, HISTORY_LEN, HISTORY_DIM)))
        # Seat 1's transition is still open: it carries its history into the next rollout.
        recorder.begin()
        np.testing.assert_array_equal(recorder.history[1, 0], 2)
        self.assertNotIn("history", RolloutRecorder(1, 1).batch(GAMMA, LAMBDA))


if __name__ == "__main__":
    unittest.main()
