"""Persona-conditioned policies for imitating the arena's LLM players.

A persona is a `(model, effort)` config. Every policy here takes the persona's
`model_id`, `effort_id` and `pair_id` (the config's own index) next to the
observation, and `persona_logits` returns a list of masked logits: one entry,
or one per loop for the looped model. `PersonaBound` fixes one persona and
gives the `Policy` interface of `buckshot_rl.eval`.
"""

from __future__ import annotations

import torch
from torch import nn

from buckshot_rl._native import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM
from buckshot_rl.policy import MASKED_LOGIT
from buckshot_rl.transformer import OFFSETS, SEATS, EntityHistoryPolicy, entity_features

# Loop count per effort index (EFFORTS = off, minimal, low, medium, high, xhigh, max).
EFFORT_LOOPS = (1, 1, 2, 3, 4, 5, 6)


class Persona(nn.Module):
    """`model_emb + effort_emb + pair_emb` for a `(model, effort)` persona."""

    def __init__(self, n_models: int, n_efforts: int, n_pairs: int, width: int) -> None:
        super().__init__()
        self.model = nn.Embedding(n_models, width)
        self.effort = nn.Embedding(n_efforts, width)
        self.pair = nn.Embedding(n_pairs, width)
        for emb in (self.model, self.effort, self.pair):
            nn.init.normal_(emb.weight, std=0.02)

    def forward(self, model_id: torch.Tensor, effort_id: torch.Tensor, pair_id: torch.Tensor) -> torch.Tensor:
        return self.model(model_id) + self.effort(effort_id) + self.pair(pair_id)


def turns_of(history: torch.Tensor, dtype: torch.dtype) -> tuple[torch.Tensor, torch.Tensor]:
    """The turns (with the leading always-unmasked key) and their padding, as in `EntityHistoryPolicy.encode`."""
    batch = history.shape[0]
    valid = history[..., 0] != 0
    kept = max(int(valid.sum(1).max()), 0)
    turns = torch.cat([history.new_zeros(batch, 1, HISTORY_DIM), history[:, :kept]], dim=1).to(dtype)
    turn_pad = torch.cat([valid.new_zeros(batch, 1), ~valid[:, :kept]], dim=1)
    return turns, turn_pad


class ConditionedEntityHistoryPolicy(EntityHistoryPolicy):
    """`EntityHistoryPolicy` with a persona token among the entity tokens: [table, 4 seats, persona, 8 shells].

    The persona token attends to the turns with the table and seat tokens. The
    action heads are the parent's, so an `entity_history` checkpoint of the same
    shape loads into every shared weight.
    """

    arch = "conditioned_entity_history"

    def __init__(self, n_models: int, n_efforts: int, n_pairs: int, **kw) -> None:
        super().__init__(**kw)
        self.persona = Persona(n_models, n_efforts, n_pairs, self.d_model)

    def encode_persona(self, obs, history, model_id, effort_id, pair_id):
        batch = obs.shape[0]
        table, seats, slots, empty_seat, empty_slot = entity_features(obs)
        x = torch.cat(
            [
                self.table_in(table)[:, None],
                self.seat_in(seats) + self.seat_offset,
                self.persona(model_id, effort_id, pair_id)[:, None],
                self.slot_in(slots) + self.slot_offset,
            ],
            dim=1,
        )
        zero = empty_seat.new_zeros(batch, 1)
        pad = torch.cat([zero, empty_seat, zero, empty_slot], dim=1)
        x = self.first(x, pad)
        if self.cross:
            turns, turn_pad = turns_of(history, x.dtype)
            players, slots_x = x.split([2 + SEATS, OFFSETS], dim=1)
            for block in self.cross:
                players = block(players, turns, turn_pad)
            x = torch.cat([players, slots_x], dim=1)
        for block in self.rest:
            x = block(x, pad)
        table_out, seats_out, _, _ = self.out_norm(x).split([1, SEATS, 1, OFFSETS], dim=1)
        return table_out.squeeze(1), seats_out

    def persona_logits(self, obs, mask, history, model_id, effort_id, pair_id) -> list[torch.Tensor]:
        table, seats = self.encode_persona(obs, history, model_id, effort_id, pair_id)
        return [self._logits(table, seats, mask)]


class LoopedConditionedEntityHistoryPolicy(ConditionedEntityHistoryPolicy):
    """One shared refinement block (self-attention, cross-attention to the turns, self-attention) run
    `EFFORT_LOOPS[effort]` times; every loop's output goes through the shared action head.

    `persona_logits` returns the logits after each loop up to the batch's largest loop count; a
    row's prediction is the logits at its own loop count (`select_loops`).
    """

    arch = "looped_conditioned_entity_history"

    def __init__(self, n_models: int, n_efforts: int, n_pairs: int, **kw) -> None:
        kw.setdefault("entity_layers", 2)
        kw.setdefault("history_layers", 1)
        super().__init__(n_models, n_efforts, n_pairs, **kw)
        self.loop_emb = nn.Parameter(torch.randn(max(EFFORT_LOOPS), self.d_model) * 0.02)
        self.register_buffer("loops_of_effort", torch.tensor(EFFORT_LOOPS), persistent=False)

    def persona_logits(self, obs, mask, history, model_id, effort_id, pair_id) -> list[torch.Tensor]:
        batch = obs.shape[0]
        table, seats, slots, empty_seat, empty_slot = entity_features(obs)
        x = torch.cat(
            [
                self.table_in(table)[:, None],
                self.seat_in(seats) + self.seat_offset,
                self.persona(model_id, effort_id, pair_id)[:, None],
                self.slot_in(slots) + self.slot_offset,
            ],
            dim=1,
        )
        zero = empty_seat.new_zeros(batch, 1)
        pad = torch.cat([zero, empty_seat, zero, empty_slot], dim=1)
        turns, turn_pad = turns_of(history, x.dtype)
        loops = self.loops_of_effort[effort_id]
        out = []
        for t in range(int(loops.max())):
            persona_at = 1 + SEATS
            step = torch.zeros_like(x)
            step[:, persona_at] = self.loop_emb[t]
            y = self.first(x + step, pad)
            players, slots_x = y.split([2 + SEATS, OFFSETS], dim=1)
            for block in self.cross:
                players = block(players, turns, turn_pad)
            y = torch.cat([players, slots_x], dim=1)
            for block in self.rest:
                y = block(y, pad)
            # Rows whose loop count is done keep their state.
            active = (t < loops)[:, None, None]
            x = torch.where(active, y, x)
            table_out, seats_out, _, _ = self.out_norm(x).split([1, SEATS, 1, OFFSETS], dim=1)
            out.append(self._logits(table_out.squeeze(1), seats_out, mask))
        return out

    def loop_weights(self, effort_id: torch.Tensor, n_out: int) -> torch.Tensor:
        """(B, n_out) weights of the per-loop losses: uniform over each row's own loops."""
        loops = self.loops_of_effort[effort_id]
        t = torch.arange(n_out, device=effort_id.device)[None]
        w = (t < loops[:, None]).float()
        return w / w.sum(1, keepdim=True)


def final_logits(model: nn.Module, outs: list[torch.Tensor], effort_id: torch.Tensor) -> torch.Tensor:
    """Each row's logits at its own last loop (a non-looped model returns one output)."""
    if len(outs) == 1:
        return outs[0]
    stacked = torch.stack(outs, 1)
    last = (model.loops_of_effort[effort_id] - 1).clamp(max=len(outs) - 1)
    return stacked[torch.arange(stacked.shape[0]), last]


class ConditionedMLP(nn.Module):
    """Flat baseline: `[obs, model_emb, effort_emb]` through a 2-layer ReLU MLP (hidden 256)."""

    arch = "conditioned_mlp"
    needs_history = False

    def __init__(self, n_models: int, n_efforts: int, n_pairs: int, hidden: int = 256, emb: int = 16) -> None:
        super().__init__()
        self.model_emb = nn.Embedding(n_models, emb)
        self.effort_emb = nn.Embedding(n_efforts, emb)
        self.net = nn.Sequential(
            nn.Linear(OBS_DIM + 2 * emb, hidden), nn.ReLU(), nn.Linear(hidden, hidden), nn.ReLU(), nn.Linear(hidden, NUM_ACTIONS)
        )
        nn.init.normal_(self.net[-1].weight, std=0.01)
        nn.init.zeros_(self.net[-1].bias)

    def persona_logits(self, obs, mask, history, model_id, effort_id, pair_id) -> list[torch.Tensor]:
        x = torch.cat([obs, self.model_emb(model_id), self.effort_emb(effort_id)], dim=-1)
        return [self.net(x).masked_fill(mask == 0, MASKED_LOGIT)]


class PersonaBound(nn.Module):
    """A conditioned policy fixed to one persona, with the `Policy` interface `buckshot_rl.eval` expects."""

    needs_history = True

    def __init__(self, inner: nn.Module, model_id: int, effort_id: int, pair_id: int) -> None:
        super().__init__()
        self.inner = inner
        self.ids = (model_id, effort_id, pair_id)

    def logits(self, obs: torch.Tensor, action_mask: torch.Tensor, history: torch.Tensor | None = None) -> torch.Tensor:
        b = obs.shape[0]
        m, e, p = (torch.full((b,), i, dtype=torch.long, device=obs.device) for i in self.ids)
        if history is None:
            history = obs.new_zeros(b, HISTORY_LEN, HISTORY_DIM)
        outs = self.inner.persona_logits(obs, action_mask, history.float(), m, e, p)
        return final_logits(self.inner, outs, e)


ARCHS = ("ceh", "looped", "mlp")


def build(arch: str, n_models: int, n_efforts: int, n_pairs: int) -> nn.Module:
    if arch == "ceh":
        return ConditionedEntityHistoryPolicy(n_models, n_efforts, n_pairs, d_model=64, n_heads=4, entity_layers=2, history_layers=1)
    if arch == "looped":
        return LoopedConditionedEntityHistoryPolicy(n_models, n_efforts, n_pairs, d_model=64, n_heads=4, entity_layers=2, history_layers=1)
    if arch == "mlp":
        return ConditionedMLP(n_models, n_efforts, n_pairs, hidden=256)
    raise ValueError(arch)


def load(path: str) -> tuple[nn.Module, dict]:
    """The model saved by `buckshot_mimic.train` at `path`, in eval mode, and the whole checkpoint."""
    ck = torch.load(path, map_location="cpu", weights_only=False)
    model = build(ck["arch_key"], *ck["vocab_sizes"])
    model.load_state_dict(ck["state_dict"])
    model.eval()
    return model, ck
