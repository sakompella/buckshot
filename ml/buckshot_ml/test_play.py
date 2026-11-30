"""Tests of `NativePlayMatch` and `buckshot_ml.play`. With PyTorch, full matches play the PPO
checkpoint (when it is there) and a small `EntityHistoryPolicy` checkpoint saved for the test."""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

from buckshot_ml._native import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM, NativePlayMatch
from buckshot_ml.play import Bot, Session, Settings, make_server, softmax

HAVE_TORCH = importlib.util.find_spec("torch") is not None
PPO_100M = os.environ.get("BUCKSHOT_PPO_100M", "")
HAVE_POLICY = HAVE_TORCH and Path(PPO_100M).is_file()
SECRETS = {"glimpse", "clue", "no_clue"}


class UniformBot:
    """Every legal action equally likely, and no critic."""

    model: dict[str, str | None] = {"arch": "uniform", "checkpoint": None}

    def evaluate(self, obs: np.ndarray, mask: np.ndarray, priv_obs: np.ndarray, history: np.ndarray) -> tuple[np.ndarray, float | None]:
        return np.zeros(NUM_ACTIONS), None


def entity_history_checkpoint(test: unittest.TestCase) -> Path:
    """A small untrained `EntityHistoryPolicy` saved to a checkpoint that lasts as long as `test`."""
    from buckshot_ml.policy import save_checkpoint
    from buckshot_ml.transformer import EntityHistoryPolicy

    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    checkpoint = Path(directory.name) / "entity.pt"
    save_checkpoint(checkpoint, EntityHistoryPolicy(d_model=32, n_heads=4))
    return checkpoint


def random_legal(game: NativePlayMatch, rng: np.random.Generator) -> int:
    _, mask, _ = game.actor_inputs()
    return int(rng.choice(np.flatnonzero(mask)))


class PlayMatchViews(unittest.TestCase):
    def test_the_human_hears_only_its_own_secrets(self) -> None:
        """Bots' glass and phone results never reach the human: its read of the gun is the public one
        until it uses a glass or phone itself, and every secret in its log follows its own use."""
        rng = np.random.default_rng(0)
        bot_intel = 0
        for seats in (2, 3, 4):
            for seed in range(4):
                game = NativePlayMatch(seats=seats, rounds=3, human_seat=seed % seats, seed=seed)
                me = game.human_seat
                told = False
                while game.actor is not None:
                    view = game.human_view()
                    if not told:
                        self.assertEqual(view["your_shells"], view["public_shells"])
                    events = game.step_action(random_legal(game, rng))
                    used = None
                    for event in events:
                        if event["kind"] == "loaded":
                            told = False
                        elif event["kind"] == "used":
                            used = event
                            if event["seat"] != me and event["item"] in ("glass", "phone"):
                                bot_intel += 1
                        elif event["kind"] in SECRETS:
                            self.assertIsNotNone(used)
                            self.assertEqual((used["seat"], used["item"]), (me, "glass" if event["kind"] == "glimpse" else "phone"))
                            told = True
        self.assertGreater(bot_intel, 10, "the bots used few glasses and phones")

    def test_inputs_moves_and_errors(self) -> None:
        game = NativePlayMatch(seats=3, rounds=1, human_seat=2, seed=5)
        obs, mask, priv_obs = game.actor_inputs()
        self.assertEqual((obs.shape, mask.shape, priv_obs.shape), ((OBS_DIM,), (NUM_ACTIONS,), (PRIV_OBS_DIM,)))
        self.assertEqual([move["action"] for move in game.actor_moves()], list(np.flatnonzero(mask)))
        with self.assertRaises(ValueError):
            game.step_action(int(np.flatnonzero(mask == 0)[0]))
        for bad in ({"seats": 5}, {"rounds": 0}, {"seats": 2, "human_seat": 2}):
            with self.assertRaises(ValueError, msg=str(bad)):
                NativePlayMatch(**bad)
        spoiler = game.spoiler_state()
        self.assertEqual(len(spoiler["gun"]), game.human_view()["shells_left"])

    def test_the_actor_history_grows_with_each_move(self) -> None:
        game = NativePlayMatch(seats=2, rounds=1, human_seat=0, seed=6)
        rng = np.random.default_rng(3)
        history = game.actor_history()
        self.assertEqual((history.shape, history.dtype), ((HISTORY_LEN, HISTORY_DIM), np.float32))
        self.assertFalse(history.any(), "no move yet")
        moves = 0
        while game.actor is not None:
            history = game.actor_history()
            self.assertEqual(int(history[:, 0].sum()), min(moves, HISTORY_LEN), "one valid token per move")
            game.step_action(random_legal(game, rng))
            moves += 1
        with self.assertRaises(ValueError):
            game.actor_history()


class SessionPlay(unittest.TestCase):
    def play_out(self, session: Session, rng: np.random.Generator) -> list[dict[str, Any]]:
        steps = list(session.steps)
        while not session.game.match_over:
            moves = [move for group in session.game.human_view()["moves"] for move in group["moves"]]
            steps += session.act(int(rng.choice([move["action"] for move in moves])))
        return steps

    def check_whole_match(self, bot: Bot, seats: int, critic: bool) -> None:
        session = Session(bot, Settings(seats=seats, rounds=3, seat=None, seed=12))
        steps = self.play_out(session, np.random.default_rng(1))
        view = session.game.human_view()
        self.assertEqual(view["stage"], "match_over")
        kinds = [event["kind"] for step in steps for event in step["events"]]
        self.assertEqual(kinds.count("round_won"), 3)
        self.assertEqual(kinds[-1], "match_concluded")
        self.assertEqual(sum(player["cash"] for player in view["players"]), 70_000 + 75_000 + 80_000)
        bot_steps = [step for step in steps if step["actor"] not in (None, session.game.human_seat)]
        self.assertTrue(bot_steps)
        for step in bot_steps:
            top = step["brain"]["top"]
            self.assertTrue(0 < len(top) <= 5)
            self.assertAlmostEqual(sum(move["p"] for move in top), 1.0, delta=1.0 - top[0]["p"] + 1e-6)
            if session.settings.greedy:
                self.assertEqual(step["action"], top[0]["action"], "greedy plays the likeliest move")
            if critic:
                self.assertTrue(0.0 <= step["brain"]["value"] <= 1.0)

    def test_a_whole_match_against_the_bot(self) -> None:
        if HAVE_POLICY:
            from buckshot_ml.play import PolicyBot

            self.check_whole_match(PolicyBot(PPO_100M), seats=2, critic=True)
        else:
            self.check_whole_match(UniformBot(), seats=2, critic=False)

    @unittest.skipUnless(HAVE_TORCH, "needs torch")
    def test_a_whole_match_against_an_entity_history_checkpoint(self) -> None:
        from buckshot_ml.play import PolicyBot

        bot = PolicyBot(entity_history_checkpoint(self))
        self.assertEqual(bot.model, {"arch": "entity_history", "checkpoint": "entity.pt"})
        for seats in (2, 4):
            self.check_whole_match(bot, seats=seats, critic=True)

    def test_the_same_seed_replays_the_same_match(self) -> None:
        def run() -> list[dict[str, Any]]:
            session = Session(UniformBot(), Settings(seats=3, rounds=1, seat=1, greedy=False, temperature=0.5, seed=4))
            return self.play_out(session, np.random.default_rng(2))

        self.assertEqual(run(), run())

    def test_softmax_extreme_temp_and_safe_seeds(self) -> None:
        mask = np.zeros(NUM_ACTIONS, dtype=np.uint8)
        mask[[0, 2]] = 1
        logits = np.full(NUM_ACTIONS, -1e9, dtype=np.float64)
        logits[0] = -10.0
        logits[2] = -20.0
        probs = softmax(logits, mask, temperature=1e-9)
        self.assertTrue(np.isfinite(probs).all())
        self.assertAlmostEqual(float(probs.sum()), 1.0, places=9)
        self.assertAlmostEqual(float(probs[0]), 1.0, places=9)
        for seed_i in range(20):
            session = Session(UniformBot(), Settings(seats=2, rounds=1, seat=seed_i % 2, seed=None))
            self.assertLess(session.seed, 2**53)
            self.assertGreaterEqual(session.seed, 0)

    def test_bot_error_recovers_instead_of_wedging_session(self) -> None:
        class FlakyBot(UniformBot):
            def __init__(self) -> None:
                self.fail_once = True

            def evaluate(
                self, obs: np.ndarray, mask: np.ndarray, priv_obs: np.ndarray, history: np.ndarray
            ) -> tuple[np.ndarray, float | None]:
                if self.fail_once:
                    self.fail_once = False
                    raise RuntimeError("transient bot failure")
                return super().evaluate(obs, mask, priv_obs, history)

        session = Session(UniformBot(), Settings(seats=2, rounds=1, seat=0, seed=5))
        session.bot = FlakyBot()
        action = session.game.human_view()["moves"][0]["moves"][0]["action"]
        with self.assertRaises(RuntimeError):
            session.act(action)
        recovered = session.resume_bots()
        self.assertGreater(len(recovered), 0)
        self.assertIn(session.game.actor, (None, session.game.human_seat))
        if not session.game.match_over:
            next_action = session.game.human_view()["moves"][0]["moves"][0]["action"]
            steps = session.act(next_action)
            self.assertGreaterEqual(len(steps), 1)
            self.assertEqual(steps[0]["actor"], session.game.human_seat)


class HttpApi(unittest.TestCase):
    def make_bot(self) -> Bot:
        return UniformBot()

    def setUp(self) -> None:
        self.session = Session(self.make_bot(), Settings(seats=2, rounds=1, seed=3))
        self.server = make_server(self.session, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def call(self, path: str, body: dict[str, Any] | None = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=30) as response:
            self.assertEqual(response.status, 200)
            raw = response.read()
            return raw if path == "/" else json.loads(raw)

    def test_new_state_act_round_trip(self) -> None:
        self.assertIn(b"<title>", self.call("/"))
        new = self.call("/api/new", {"seats": 2, "rounds": 1, "seat": 0, "seed": 8})
        self.assertEqual((new["seed"], new["view"]["human"]), (8, 0))
        self.assertTrue(all(step["brain"] is None for step in new["steps"]), "no brain unless asked")
        state = self.call("/api/state?brain=1")
        self.assertEqual(state["view"], new["view"])
        self.assertEqual(state["model"], self.session.bot.model)
        self.assertEqual(len(state["steps"]), state["total_steps"])
        while not state["view"]["match_over"]:
            action = state["view"]["moves"][0]["moves"][0]["action"]
            state = self.call("/api/act", {"action": action, "brain": True})
            self.assertEqual(state["steps"][0]["actor"], 0)
            self.assertTrue(all(step["brain"] for step in state["steps"][1:]))
        self.assertEqual(state["view"]["moves"], [])
        self.assertEqual(set(self.call("/api/spoiler")), {"gun", "health", "jam"})

    def post_raw(self, path: str, raw: bytes, headers: dict[str, str] | None = None) -> int:
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        request = urllib.request.Request(self.base + path, data=raw, headers=hdrs)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=30)
        code = caught.exception.code
        caught.exception.close()
        return code

    def test_bad_requests_are_refused(self) -> None:
        before = self.call("/api/state")
        for path, body in (
            ("/api/act", {"action": 99}),
            ("/api/act", {}),
            ("/api/act", {"action": True}),
            ("/api/act", {"action": 1.5}),
            ("/api/act", {"action": before["view"]["moves"][0]["moves"][0]["action"], "brain": "false"}),
            ("/api/new", {"seats": 7}),
            ("/api/new", {"rounds": True}),
            ("/api/new", {"greedy": "false"}),
            ("/api/new", {"seed": -1}),
            ("/api/new", {"seed": 1.9}),
            ("/api/new", {"seed": 2**53}),
            ("/api/new", {"seed": 2**64}),
        ):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.call(path, body)
            self.assertEqual(caught.exception.code, 400, (path, body))
            caught.exception.close()
        for raw in (b"[]", b"null", b"{not json"):
            self.assertEqual(self.post_raw("/api/new", raw), 400, raw)
        self.assertEqual(self.post_raw("/api/new", b"{}", headers={"Content-Length": "-1"}), 400)
        after = self.call("/api/state")
        self.assertEqual((after["seed"], after["view"]), (before["seed"], before["view"]))

    def test_bot_failures_return_500_and_preserve_or_recover(self) -> None:
        class ConditionalFailBot(UniformBot):
            def __init__(self) -> None:
                self.should_fail = False

            def evaluate(
                self, obs: np.ndarray, mask: np.ndarray, priv_obs: np.ndarray, history: np.ndarray
            ) -> tuple[np.ndarray, float | None]:
                if self.should_fail:
                    raise ValueError("simulated bot fault")
                return super().evaluate(obs, mask, priv_obs, history)

        bot = ConditionalFailBot()
        session = Session(bot, Settings(seats=2, rounds=1, seat=0, seed=5))
        server = make_server(session, "127.0.0.1", 0)
        base = f"http://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:

            def get_json(url: str) -> dict[str, Any]:
                with urllib.request.urlopen(url, timeout=30) as resp:
                    return json.loads(resp.read())

            # 1. Bot error during /api/new opening (seat=1, seed=0 has bot move first) returns 500 and keeps old state.
            before = get_json(f"{base}/api/state")
            bot.should_fail = True
            req_new = urllib.request.Request(
                f"{base}/api/new",
                data=json.dumps({"seats": 2, "rounds": 1, "seat": 1, "seed": 0}).encode(),
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as caught_new:
                urllib.request.urlopen(req_new, timeout=30)
            self.assertEqual(caught_new.exception.code, 500)
            caught_new.exception.close()
            bot.should_fail = False
            after_new = get_json(f"{base}/api/state")
            self.assertEqual((after_new["seed"], after_new["view"]), (before["seed"], before["view"]))

            # 2. Bot error during /api/act returns 500 JSON and /api/state recovers once bot recovers.
            action = after_new["view"]["moves"][0]["moves"][0]["action"]
            bot.should_fail = True
            req_act = urllib.request.Request(
                f"{base}/api/act", data=json.dumps({"action": action}).encode(), headers={"Content-Type": "application/json"}
            )
            with self.assertRaises(urllib.error.HTTPError) as caught_act:
                urllib.request.urlopen(req_act, timeout=30)
            self.assertEqual(caught_act.exception.code, 500)
            caught_act.exception.close()
            bot.should_fail = False
            recovered = get_json(f"{base}/api/state")
            self.assertIn(recovered["view"]["turn"], (None, recovered["view"]["human"]))
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


@unittest.skipUnless(HAVE_TORCH, "needs torch")
class EntityHistoryHttpApi(HttpApi):
    """The same round trips against an `EntityHistoryPolicy` checkpoint."""

    def make_bot(self) -> Bot:
        from buckshot_ml.play import PolicyBot

        return PolicyBot(entity_history_checkpoint(self))

    def test_the_state_names_the_model(self) -> None:
        self.assertEqual(self.call("/api/state")["model"], {"arch": "entity_history", "checkpoint": "entity.pt"})


if __name__ == "__main__":
    unittest.main()
