"""Play Buckshot Roulette against a trained policy, in the browser or the terminal.

    python -m buckshot_rl.play                    # a web table at http://127.0.0.1:8765
    python -m buckshot_rl.play --cli              # the same match in the terminal

The rules are `NativePlayMatch` (Rust): it answers every draw and stops at
each move, the human's and the bots' alike. A `Session` plays the bots'
moves with the policy until it is the human's turn again, and keeps each
move as a step: who moved, the move, the log lines it led to, and the bot's
policy over its legal moves and the critic's value ("brain"). Any checkpoint
`load_checkpoint` reads plays: a `BuckshotPolicy` (`mlp`) or an
`EntityHistoryPolicy` (`entity_history`), which also reads the acting seat's
turn history.

What the human may not know stays out of the default payloads: the brain
(the critic reads the hidden state) only comes with `brain=1`, and the
gun's hidden shells only from `/api/spoiler`.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

import numpy as np

from ._native import NativePlayMatch

DEFAULT_CHECKPOINT = "ppo-100m.pt"
PAGE = Path(__file__).with_name("play.html")
TOP_MOVES = 5
MAX_SEED = (1 << 53) - 1
MAX_BODY_BYTES = 1 << 16


class BadRequest(ValueError):
    """A client request that cannot be accepted; session state stays intact."""


def _strict_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{name} must be an integer, not {value!r}")
    return value


def _strict_optional_int(value: Any, name: str) -> int | None:
    if value in (None, "", "random"):
        return None
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as error:
            raise BadRequest(f"{name} must be an integer, not {value!r}") from error
    return _strict_int(value, name)


def _strict_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise BadRequest(f"{name} must be a boolean, not {value!r}")
    return value


def _strict_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BadRequest(f"{name} must be a number, not {value!r}")
    return float(value)


class Bot(Protocol):
    """Scores a decision: masked logits over every action, and the critic's value (or None).

    `model` names it for the player: its `arch` and its `checkpoint` file name (or None).
    """

    model: dict[str, str | None]

    def evaluate(self, obs: np.ndarray, mask: np.ndarray, priv_obs: np.ndarray, history: np.ndarray) -> tuple[np.ndarray, float | None]: ...


class PolicyBot:
    """A policy checkpoint of any architecture, on the CPU."""

    def __init__(self, checkpoint: str | Path, *, single_thread: bool = False) -> None:
        import torch

        from .policy import load_checkpoint

        if single_thread:
            torch.set_num_threads(1)
        self.torch = torch
        self.policy, _ = load_checkpoint(checkpoint)
        self.policy.eval()
        self.model: dict[str, str | None] = {"arch": self.policy.arch, "checkpoint": Path(checkpoint).name}

    def evaluate(self, obs: np.ndarray, mask: np.ndarray, priv_obs: np.ndarray, history: np.ndarray) -> tuple[np.ndarray, float | None]:
        torch = self.torch
        with torch.no_grad():
            obs_t = torch.from_numpy(obs)[None]
            history_t = torch.from_numpy(history)[None]
            priv_t = torch.from_numpy(priv_obs)[None] if self.policy.asymmetric else None
            logits = self.policy.logits(obs_t, torch.from_numpy(mask)[None], history_t)[0]
            value = self.policy.value(obs_t, priv_t, history_t)[0]
        return logits.numpy().astype(np.float64), float(value)


def softmax(logits: np.ndarray, mask: np.ndarray, temperature: float = 1.0) -> np.ndarray:
    """The policy over the legal actions, 0 elsewhere."""
    legal = mask.astype(bool)
    shifted = np.where(legal, logits - logits[legal].max(), -np.inf)
    scaled = np.where(legal, shifted / temperature, -np.inf)
    exp = np.exp(scaled)
    return exp / exp.sum()


def expected_share(value: float, seats: int) -> float:
    """A match-win value `(n * w - 1) / (n - 1)` as the share `w` in 0..1."""
    return min(1.0, max(0.0, (value * (seats - 1) + 1) / seats))


@dataclass(frozen=True)
class Settings:
    seats: int = 2
    rounds: int = 3
    seat: int | None = None  # the human's table position; None draws one
    greedy: bool = True
    temperature: float = 1.0
    seed: int | None = None  # None draws one

    def checked(self) -> Settings:
        if self.seats not in (2, 3, 4):
            raise BadRequest(f"seats must be 2, 3 or 4, not {self.seats}")
        if self.rounds not in (1, 2, 3):
            raise BadRequest(f"rounds must be 1, 2 or 3, not {self.rounds}")
        if self.seat is not None and not 0 <= self.seat < self.seats:
            raise BadRequest(f"seat must be below seats ({self.seats}), not {self.seat}")
        if not (self.temperature > 0 and math.isfinite(self.temperature)):
            raise BadRequest(f"temperature must be positive, not {self.temperature}")
        if self.seed is not None and (isinstance(self.seed, bool) or not 0 <= self.seed <= MAX_SEED):
            raise BadRequest(f"seed must be in 0..{MAX_SEED}, not {self.seed}")
        return self


def _play_bots_on(
    game: NativePlayMatch,
    rng: random.Random,
    settings: Settings,
    bot: Bot,
    history_steps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    played = []
    while (actor := game.actor) is not None and actor != game.human_seat:
        obs, mask, priv_obs = game.actor_inputs()
        logits, value = bot.evaluate(obs, mask, priv_obs, game.actor_history())
        policy = softmax(logits, mask)
        if settings.greedy:
            action = int(np.argmax(np.where(mask.astype(bool), logits, -np.inf)))
        else:
            sampled = softmax(logits, mask, settings.temperature)
            action = rng.choices(range(len(sampled)), weights=sampled.tolist())[0]
        labels = {move["action"]: move["label"] for move in game.actor_moves()}
        top = sorted(labels, key=lambda a: -policy[a])[:TOP_MOVES]
        brain = {
            "top": [{"action": a, "label": labels[a], "p": float(policy[a])} for a in top],
            "value": None if value is None else expected_share(value, settings.seats),
        }
        step = {"actor": actor, "action": action, "label": labels[action], "brain": brain}
        step["events"] = game.step_action(action)
        history_steps.append(step)
        played.append(step)
    return played


@dataclass
class Session:
    """One human against the bot at every other seat, one match at a time."""

    bot: Bot
    settings: Settings = field(default_factory=Settings)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.new_match(self.settings)

    def new_match(self, settings: Settings) -> list[dict[str, Any]]:
        """Starts a match and plays the bots up to the human's first turn; returns its steps."""
        settings = settings.checked()
        seed = settings.seed if settings.seed is not None else random.randrange(2**53)
        rng = random.Random(seed)
        seat = settings.seat if settings.seat is not None else rng.randrange(settings.seats)
        game = NativePlayMatch(seats=settings.seats, rounds=settings.rounds, human_seat=seat, seed=seed)
        steps: list[dict[str, Any]] = [{"actor": None, "label": "The match begins.", "events": game.events(), "brain": None}]
        opened = _play_bots_on(game, rng, settings, self.bot, steps)
        self.settings = settings
        self.seed = seed
        self.rng = rng
        self.game = game
        self.steps = steps
        return [steps[0], *opened]

    def resume_bots(self) -> list[dict[str, Any]]:
        """Plays any pending bot turns (recovering cleanly if a prior bot step failed)."""
        return self._play_bots()

    def act(self, action: int) -> list[dict[str, Any]]:
        """Plays the human's action, then the bots up to the human's next turn; returns the new steps."""
        pre = self.resume_bots()
        if self.game.actor != self.game.human_seat:
            raise BadRequest("it is not your turn")
        labels = {move["action"]: move["label"] for move in self.game.actor_moves()}
        if action not in labels:
            raise BadRequest(f"action {action} is not one of your legal moves")
        step = self._step(action, labels[action], None)
        return [*pre, step, *self._play_bots()]

    def _step(self, action: int, label: str, brain: dict[str, Any] | None) -> dict[str, Any]:
        actor = self.game.actor
        step = {"actor": actor, "action": action, "label": label, "brain": brain}
        step["events"] = self.game.step_action(action)
        self.steps.append(step)
        return step

    def _play_bots(self) -> list[dict[str, Any]]:
        return _play_bots_on(self.game, self.rng, self.settings, self.bot, self.steps)

    def payload(self, steps: list[dict[str, Any]], brain: bool) -> dict[str, Any]:
        """What the page or the terminal shows: the human's view and `steps`, the brain only with `brain`."""
        return {
            "settings": asdict(self.settings),
            "model": self.bot.model,
            "seed": self.seed,
            "view": self.game.human_view(),
            "steps": steps if brain else [{**step, "brain": None} for step in steps],
            "total_steps": len(self.steps),
        }

    def spoiler(self) -> dict[str, Any]:
        """The hidden state: the gun's shells, chamber first, and true health."""
        return self.game.spoiler_state()


def settings_from(data: dict[str, Any], base: Settings) -> Settings:
    """`base` with the fields `data` gives, from JSON or a form."""
    return replace(
        base,
        seats=_strict_int(data["seats"], "seats") if "seats" in data else base.seats,
        rounds=_strict_int(data["rounds"], "rounds") if "rounds" in data else base.rounds,
        seat=_strict_optional_int(data["seat"], "seat") if "seat" in data else base.seat,
        greedy=_strict_bool(data["greedy"], "greedy") if "greedy" in data else base.greedy,
        temperature=_strict_float(data["temperature"], "temperature") if "temperature" in data else base.temperature,
        seed=_strict_optional_int(data["seed"], "seed") if "seed" in data else None,
    ).checked()


def make_handler(session: Session) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(data).encode(), "application/json")

        def do_GET(self) -> None:
            url = urlparse(self.path)
            query = parse_qs(url.query)
            try:
                if url.path == "/":
                    self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
                elif url.path == "/api/state":
                    with session.lock:
                        session.resume_bots()
                        self._json(session.payload(session.steps, query.get("brain") == ["1"]))
                elif url.path == "/api/spoiler":
                    with session.lock:
                        self._json(session.spoiler())
                else:
                    self._json({"error": f"no such page: {url.path}"}, HTTPStatus.NOT_FOUND)
            except Exception as error:
                self._json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                raw_length = self.headers.get("Content-Length") or "0"
                try:
                    length = int(raw_length)
                except ValueError as error:
                    raise BadRequest(f"invalid Content-Length: {raw_length!r}") from error
                if not 0 <= length <= MAX_BODY_BYTES:
                    raise BadRequest(f"Content-Length must be in 0..{MAX_BODY_BYTES}, not {length}")
                body = self.rfile.read(length) if length else b"{}"
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise BadRequest("request body must be a JSON object")
                if path not in ("/api/new", "/api/act"):
                    self._json({"error": f"no such endpoint: {path}"}, HTTPStatus.NOT_FOUND)
                    return
                if path == "/api/act" and "action" not in data:
                    raise BadRequest("missing action")
                brain_raw = data.get("brain")
                brain = False if brain_raw is None else _strict_bool(brain_raw, "brain")
                with session.lock:
                    if path == "/api/new":
                        steps = session.new_match(settings_from(data, session.settings))
                    else:
                        steps = session.act(_strict_int(data["action"], "action"))
                    self._json(session.payload(steps, brain))
            except (BadRequest, json.JSONDecodeError) as error:
                self._json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
            except Exception as error:
                self._json({"error": str(error)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def make_server(session: Session, host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(session))


# The terminal game.

ITEM_WORDS = {
    "saw": "handsaw",
    "glass": "magnifying glass",
    "jammer": "jammer",
    "cigarettes": "cigarettes",
    "beer": "beer",
    "phone": "burner phone",
    "inverter": "inverter",
    "adrenaline": "adrenaline",
    "remote": "remote",
}


def player_name(view: dict[str, Any], position: int | None) -> str:
    return "Table" if position is None else view["players"][position]["name"]


def health_bar(health: int | None, top: int) -> str:
    if health is None:
        return "?" * top
    return "♥" * health + "·" * max(0, top - health)


def shell_line(shells: dict[str, Any]) -> str:
    parts = []
    for i, shell in enumerate(shells["shells"]):
        if shell["known"]:
            what = shell["known"].upper()
        elif shell["p_live"] is not None:
            what = f"{shell['p_live']:.0%} live"
        else:
            what = "?"
        parts.append(f"{'chamber' if i == 0 else f'#{i + 1}'}: {what}{' (inverted)' if shell['inverted'] else ''}")
    return " | ".join(parts) or "empty"


def board_text(view: dict[str, Any]) -> str:
    lines = [
        f"== Round {view['round'] + 1}/{view['rounds']} · {view['shells_left']} shells left "
        f"(loaded {view['load_live']} live, {view['load_blank']} blank)"
        f"{' · SAWED' if view['sawed'] else ''} · {'clockwise' if view['clockwise'] else 'counterclockwise'} =="
    ]
    for player in view["players"]:
        mark = "▶" if player["position"] == view["turn"] else " "
        status = [] if player["jam"] == "free" else [player["jam"]]
        if not player["alive"]:
            status.append("out")
        items = ", ".join(ITEM_WORDS[item] for item in player["items"]) or "no items"
        lines.append(
            f"{mark} {player['name']:<9} {health_bar(player['health'], view['round_health']):<8} "
            f"{'$' + format(player['cash'], ','):>9}  {items}{'  [' + ', '.join(status) + ']' if status else ''}"
        )
    lines.append(f"  Your read of the gun: {shell_line(view['your_shells'])}")
    return "\n".join(lines)


def step_text(view: dict[str, Any], step: dict[str, Any], show_minor: bool, brain: bool) -> list[str]:
    lines = []
    if step["actor"] is not None:
        lines.append(f"{player_name(view, step['actor'])}: {step['label']}")
        if brain and step["brain"]:
            top = ", ".join(f"{move['label']} {move['p']:.0%}" for move in step["brain"]["top"])
            value = step["brain"]["value"]
            lines.append(f"    brain: {top}" + ("" if value is None else f" · expects {value:.0%} of the match"))
    lines += [f"  - {event['text']}" for event in step["events"] if show_minor or not event["minor"]]
    return lines


CLI_HELP = """Type a move's number, or:
  :peek   show or hide the gun's hidden shells (spoiler)
  :brain  show or hide the bot's move probabilities and value
  :all    show or hide minor log lines
  :new    start a new match with the same settings
  :quit   leave"""


def model_text(model: dict[str, str | None]) -> str:
    return f"the {model['arch']} policy" + (f" from {model['checkpoint']}" if model["checkpoint"] else "")


def run_cli(session: Session, steps: list[dict[str, Any]]) -> None:
    peek = brain = show_minor = False
    pause = 0.4 if sys.stdout.isatty() else 0.0
    print(f"You are playing {model_text(session.bot.model)}.")
    print(CLI_HELP)
    while True:
        view = session.game.human_view()
        for step in steps:
            for line in step_text(view, step, show_minor, brain):
                print(line)
            if step["actor"] is not None and step["actor"] != view["human"]:
                time.sleep(pause)
        print()
        print(board_text(view))
        if peek:
            spoiler = session.spoiler()
            print(f"  [peek] gun: {' '.join(shell.upper() for shell in spoiler['gun']) or 'empty'}")
        if view["match_over"]:
            ranked = sorted(view["players"], key=lambda p: -p["cash"])
            print(f"Match over. {ranked[0]['name']} {'win' if ranked[0]['is_human'] else 'wins'} with ${ranked[0]['cash']:,}.")
        moves = [move for group in view["moves"] for move in group["moves"]]
        for i, move in enumerate(moves, 1):
            print(f"  {i:>2}. {move['label']}")
        steps = []
        try:
            answer = input("> " if moves else "(:new or :quit) > ").strip()
        except EOFError:
            return
        if answer == ":quit":
            return
        if answer == ":new":
            steps = session.new_match(replace(session.settings, seed=None))
        elif answer in (":peek", ":brain", ":all"):
            peek, brain, show_minor = (
                not peek if answer == ":peek" else peek,
                not brain if answer == ":brain" else brain,
                not show_minor if answer == ":all" else show_minor,
            )
        elif answer.isdigit() and 1 <= int(answer) <= len(moves):
            steps = session.act(moves[int(answer) - 1]["action"])
        else:
            print(CLI_HELP)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m buckshot_rl.play", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--checkpoint", default=DEFAULT_CHECKPOINT, help="a policy checkpoint, MLP or entity-history (default: %(default)s)"
    )
    parser.add_argument("--seats", type=int, choices=(2, 3, 4), default=2)
    parser.add_argument("--rounds", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--seat", choices=("0", "1", "2", "3", "random"), default="random", help="your table position")
    parser.add_argument("--greedy", action=argparse.BooleanOptionalAction, default=True, help="bots play their most likely move")
    parser.add_argument("--temperature", type=float, default=1.0, help="the sampling temperature with --no-greedy")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--cli", action="store_true", help="play in the terminal instead of the browser")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    settings = Settings(
        seats=args.seats,
        rounds=args.rounds,
        seat=None if args.seat == "random" else int(args.seat),
        greedy=args.greedy,
        temperature=args.temperature,
        seed=args.seed,
    )
    try:
        settings.checked()
    except ValueError as error:
        sys.exit(f"error: {error}")
    session = Session(PolicyBot(args.checkpoint, single_thread=True), settings)
    if args.cli:
        run_cli(session, session.steps)
        return
    server = make_server(session, args.host, args.port)
    print(f"Buckshot table at http://{args.host}:{server.server_port} against {model_text(session.bot.model)}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
