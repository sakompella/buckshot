"""`EntityHistoryPolicy`: a transformer over the table's entities and the match's last turns.

The actor reads `obs` and `history` alone; `priv_obs` reaches only the value
head (an asymmetric critic, as in `BuckshotPolicy`).

`obs` (`rl/core/src/obs.rs`) becomes 13 entity tokens:

- 1 table token: the header (`obs[:, 0:17]`) and both shell blocks'
  summaries (expected live and blank left, gone live and blank, any order
  possible), public and the actor's own.
- 4 seat tokens, one shared encoder over each 20-wide seat block plus a
  learned embedding of its offset (self, +1, +2, +3). Empty seats are masked.
- 8 shell tokens, one shared encoder over each chamber offset's 8 features
  (known live, known blank, inverted and the chance of live, public and the
  actor's own) plus a learned embedding of the offset. Offsets past the
  shells left are masked.

`history` (`rl/core/src/history.rs`, `HISTORY_LEN` turns, newest first) is
projected per turn plus a learned embedding of its age. The entity tokens run
one self-attention block, then the table and seat tokens run
`history_layers` cross-attention blocks over the turns, then all tokens run
the other `entity_layers - 1` self-attention blocks (all pre-norm). The keys
of the cross-attention start with a learned key that is never masked, so the
first decision of a match (no turn yet) attends to it and the softmax always
has a key.

The action head follows the 44 actions of `rl/core/src/action.rs`: shared
heads score each seat for `shoot` and each opponent for `jam` and `steal`,
and each (from, onto) pair of opponents for `steal_jam`; `use` reads the table
and the actor's own seat. Every head also reads the table and the actor's
seat. Empty seats' actions are illegal, so their scores are masked.
"""

from __future__ import annotations

from typing import Any

import torch
import torch.nn.functional as F
from torch import nn
from torch.distributions import Categorical

from ._native import HISTORY_DIM, HISTORY_LEN, NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM
from .policy import MASKED_LOGIT

# `obs` layout (rl/core/src/obs.rs).
HEADER = 17
SHELLS_LEFT = 8
PUBLIC_SHELLS = 17
OWN_SHELLS = 54
OFFSETS = 8
# Per shells block: known live, known blank, inverted and live chance at each offset, then the summary.
SLOT_FIELDS = 4
SUMMARY = 5
SEAT_AT = 91
SEAT_DIM = 20
SEATS = 4
TABLE_DIM = HEADER + 2 * SUMMARY
SLOT_DIM = 2 * SLOT_FIELDS
DIRECT_ITEMS = 7
OPPONENTS = SEATS - 1


def entity_features(obs: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
    """`(table (B, TABLE_DIM), seats (B, 4, 20), slots (B, 8, 8), empty seat (B, 4), empty slot (B, 8))` of `obs`."""
    batch = obs.shape[0]

    def summary(at: int) -> torch.Tensor:
        return obs[:, at + SLOT_FIELDS * OFFSETS : at + SLOT_FIELDS * OFFSETS + SUMMARY]

    def per_slot(at: int) -> torch.Tensor:
        return obs[:, at : at + SLOT_FIELDS * OFFSETS].reshape(batch, SLOT_FIELDS, OFFSETS).transpose(1, 2)

    table = torch.cat([obs[:, :HEADER], summary(PUBLIC_SHELLS), summary(OWN_SHELLS)], dim=-1)
    seats = obs[:, SEAT_AT:].reshape(batch, SEATS, SEAT_DIM)
    slots = torch.cat([per_slot(PUBLIC_SHELLS), per_slot(OWN_SHELLS)], dim=-1)
    left = torch.round(obs[:, SHELLS_LEFT] * OFFSETS)
    empty_slot = torch.arange(OFFSETS, device=obs.device)[None, :] >= left[:, None]
    return table, seats, slots, seats[..., 0] == 0, empty_slot


def ffn(width: int, mult: int) -> nn.Sequential:
    return nn.Sequential(nn.Linear(width, mult * width), nn.GELU(), nn.Linear(mult * width, width))


def attend(q: torch.Tensor, k: torch.Tensor, v: torch.Tensor, pad: torch.Tensor, heads: int) -> torch.Tensor:
    """Multi-head attention of `q (B, T, d)` over `k`, `v (B, L, d)`, skipping keys where `pad (B, L)`."""
    batch, queries, width = q.shape
    keys = k.shape[1]

    def split(x: torch.Tensor, length: int) -> torch.Tensor:
        return x.reshape(batch, length, heads, width // heads).transpose(1, 2)

    out = F.scaled_dot_product_attention(split(q, queries), split(k, keys), split(v, keys), attn_mask=~pad[:, None, None, :])
    return out.transpose(1, 2).reshape(batch, queries, width)


class SelfBlock(nn.Module):
    """Pre-norm self-attention and feed-forward over the entity tokens."""

    def __init__(self, d_model: int, n_heads: int, ffn_mult: int) -> None:
        super().__init__()
        self.heads = n_heads
        self.norm = nn.LayerNorm(d_model)
        self.qkv = nn.Linear(d_model, 3 * d_model)
        self.out = nn.Linear(d_model, d_model)
        self.ffn_norm = nn.LayerNorm(d_model)
        self.ffn = ffn(d_model, ffn_mult)

    def forward(self, x: torch.Tensor, pad: torch.Tensor) -> torch.Tensor:
        q, k, v = self.qkv(self.norm(x)).chunk(3, dim=-1)
        x = x + self.out(attend(q, k, v, pad, self.heads))
        return x + self.ffn(self.ffn_norm(x))


class CrossBlock(nn.Module):
    """Pre-norm cross-attention from the table and seat tokens to the turns, then feed-forward.

    Keys and values are linear in each turn's token plus a learned vector per
    age. The turns come after a zero token whose key and value are learned
    alone: the key that is never masked.
    """

    def __init__(self, d_model: int, n_heads: int, ffn_mult: int) -> None:
        super().__init__()
        self.heads = n_heads
        self.norm = nn.LayerNorm(d_model)
        self.q = nn.Linear(d_model, d_model)
        self.kv = nn.Linear(HISTORY_DIM, 2 * d_model)
        self.age = nn.Parameter(torch.randn(1 + HISTORY_LEN, 2 * d_model) * 0.02)
        self.out = nn.Linear(d_model, d_model)
        self.ffn_norm = nn.LayerNorm(d_model)
        self.ffn = ffn(d_model, ffn_mult)

    def forward(self, x: torch.Tensor, turns: torch.Tensor, pad: torch.Tensor) -> torch.Tensor:
        k, v = (self.kv(turns) + self.age[: turns.shape[1]]).chunk(2, dim=-1)
        x = x + self.out(attend(self.q(self.norm(x)), k, v, pad, self.heads))
        return x + self.ffn(self.ffn_norm(x))


def zero_ish(layer: nn.Linear, std: float = 0.01) -> nn.Linear:
    """A layer whose output starts near zero (near-uniform logits)."""
    nn.init.normal_(layer.weight, std=std)
    nn.init.zeros_(layer.bias)
    return layer


class EntityHistoryPolicy(nn.Module):
    """One policy for every seat over entity tokens and the turn history (see the module docs).

    `asymmetric=True` adds `priv_obs` to the value head's input.
    """

    arch = "entity_history"
    needs_history = True
    # The constructor arguments a checkpoint saves (`spec`).
    SHAPE = ("d_model", "n_heads", "entity_layers", "history_layers", "ffn_mult", "asymmetric")

    def __init__(
        self,
        d_model: int = 64,
        n_heads: int = 4,
        entity_layers: int = 2,
        history_layers: int = 1,
        ffn_mult: int = 2,
        asymmetric: bool = True,
    ) -> None:
        super().__init__()
        if entity_layers < 1:
            raise ValueError(f"entity_layers must be at least 1, not {entity_layers}")
        if d_model % n_heads:
            raise ValueError(f"d_model ({d_model}) must be a multiple of n_heads ({n_heads})")
        self.d_model = d_model
        self.n_heads = n_heads
        self.entity_layers = entity_layers
        self.history_layers = history_layers
        self.ffn_mult = ffn_mult
        self.asymmetric = asymmetric
        d = d_model
        self.table_in = nn.Linear(TABLE_DIM, d)
        self.seat_in = nn.Linear(SEAT_DIM, d)
        self.seat_offset = nn.Parameter(torch.randn(SEATS, d) * 0.02)
        self.slot_in = nn.Linear(SLOT_DIM, d)
        self.slot_offset = nn.Parameter(torch.randn(OFFSETS, d) * 0.02)
        self.first = SelfBlock(d, n_heads, ffn_mult)
        self.cross = nn.ModuleList(CrossBlock(d, n_heads, ffn_mult) for _ in range(history_layers))
        self.rest = nn.ModuleList(SelfBlock(d, n_heads, ffn_mult) for _ in range(entity_layers - 1))
        self.out_norm = nn.LayerNorm(d)
        # The heads' hidden layers add a projection of each seat (or pair) to one of the context `[table, own seat]`.
        self.context = nn.Linear(2 * d, 2 * d)
        # Per seat: shoot (all four), jam and steal from it (opponents).
        self.seat_hidden = nn.Linear(d, d, bias=False)
        self.seat_out = zero_ish(nn.Linear(d, 2 + DIRECT_ITEMS))
        self.use = nn.Sequential(nn.Linear(2 * d, d), nn.GELU(), zero_ish(nn.Linear(d, DIRECT_ITEMS)))
        # Per (from, onto) pair of opponents: steal a jammer from one and jam the other.
        self.from_hidden = nn.Linear(d, d, bias=False)
        self.onto_hidden = nn.Linear(d, d, bias=False)
        self.pair_out = zero_ish(nn.Linear(d, 1))
        critic_in = 3 * d + (PRIV_OBS_DIM if asymmetric else 0)
        self.critic = nn.Sequential(nn.Linear(critic_in, d), nn.GELU(), zero_ish(nn.Linear(d, 1), std=1.0 / d**0.5))

    def spec(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.SHAPE}

    def encode(self, obs: torch.Tensor, history: torch.Tensor | None) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        """`(table (B, d), seats (B, 4, d), empty seat (B, 4))`: the entity tokens after every block."""
        if history is None:
            raise ValueError("EntityHistoryPolicy needs history")
        if obs.shape[-1] != OBS_DIM or history.shape[-2:] != (HISTORY_LEN, HISTORY_DIM):
            raise ValueError(f"obs {tuple(obs.shape)} and history {tuple(history.shape)} do not match OBS_DIM and HISTORY_LEN, HISTORY_DIM")
        batch = obs.shape[0]
        table, seats, slots, empty_seat, empty_slot = entity_features(obs)
        x = torch.cat(
            [
                self.table_in(table)[:, None],
                self.seat_in(seats) + self.seat_offset,
                self.slot_in(slots) + self.slot_offset,
            ],
            dim=1,
        )
        pad = torch.cat([empty_seat.new_zeros(batch, 1), empty_seat, empty_slot], dim=1)
        x = self.first(x, pad)
        if self.cross:
            # Padding only follows the last turn, so turns past the batch's longest history are dropped.
            valid = history[..., 0] != 0
            kept = int(valid.sum(1).max())
            turns = torch.cat([history.new_zeros(batch, 1, HISTORY_DIM), history[:, :kept]], dim=1).to(x.dtype)
            turn_pad = torch.cat([valid.new_zeros(batch, 1), ~valid[:, :kept]], dim=1)
            players, slots_x = x.split([1 + SEATS, OFFSETS], dim=1)
            for block in self.cross:
                players = block(players, turns, turn_pad)
            x = torch.cat([players, slots_x], dim=1)
        for block in self.rest:
            x = block(x, pad)
        table_out, seats_out, _ = self.out_norm(x).split([1, SEATS, OFFSETS], dim=1)
        return table_out.squeeze(1), seats_out, empty_seat

    def _logits(self, table: torch.Tensor, seats: torch.Tensor, action_mask: torch.Tensor) -> torch.Tensor:
        batch = table.shape[0]
        own, _ = seats.split([1, OPPONENTS], dim=1)
        context = torch.cat([table, own.squeeze(1)], dim=-1)
        seat_context, pair_context = self.context(context).chunk(2, dim=-1)
        per_seat = self.seat_out(F.gelu(self.seat_hidden(seats) + seat_context[:, None]))
        opponents = seats[:, 1:]
        pairs = self.from_hidden(opponents)[:, :, None] + self.onto_hidden(opponents)[:, None, :] + pair_context[:, None, None]
        logits = torch.cat(
            [
                per_seat[:, :, 0],
                self.use(context),
                per_seat[:, 1:, 1],
                per_seat[:, 1:, 2:].reshape(batch, OPPONENTS * DIRECT_ITEMS),
                self.pair_out(F.gelu(pairs)).reshape(batch, OPPONENTS * OPPONENTS),
            ],
            dim=-1,
        )
        return logits.masked_fill(action_mask == 0, MASKED_LOGIT)

    def _value(self, table: torch.Tensor, seats: torch.Tensor, empty_seat: torch.Tensor, priv_obs: torch.Tensor | None) -> torch.Tensor:
        seated = (~empty_seat).to(seats.dtype)[..., None]
        mean_seat = (seats * seated).sum(1) / seated.sum(1).clamp(min=1.0)
        parts = [table, seats[:, 0], mean_seat]
        if self.asymmetric:
            if priv_obs is None:
                raise ValueError("an asymmetric critic needs priv_obs")
            parts.append(priv_obs)
        return self.critic(torch.cat(parts, dim=-1)).squeeze(-1)

    def critic_parameters(self) -> list[nn.Parameter]:
        """Parameters belonging strictly to the critic head (excluding the shared encoder)."""
        return list(self.critic.parameters())

    def logits(self, obs: torch.Tensor, action_mask: torch.Tensor, history: torch.Tensor | None = None) -> torch.Tensor:
        """Action logits from `obs` and `history`, `MASKED_LOGIT` where `action_mask` is 0."""
        table, seats, _ = self.encode(obs, history)
        return self._logits(table, seats, action_mask)

    def value(
        self,
        obs: torch.Tensor,
        priv_obs: torch.Tensor | None = None,
        history: torch.Tensor | None = None,
        *,
        detach_encoder: bool = False,
    ) -> torch.Tensor:
        """The critic's value, shape `(batch,)`. `detach_encoder=True` keeps gradients out of the shared encoder."""
        if detach_encoder:
            with torch.no_grad():
                table, seats, empty_seat = self.encode(obs, history)
        else:
            table, seats, empty_seat = self.encode(obs, history)
        return self._value(table, seats, empty_seat, priv_obs)

    def get_action_and_value(
        self,
        obs: torch.Tensor,
        action_mask: torch.Tensor,
        priv_obs: torch.Tensor | None = None,
        action: torch.Tensor | None = None,
        history: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """`(action, log_prob, entropy, value)` from one pass of the encoder; samples when `action` is None."""
        table, seats, empty_seat = self.encode(obs, history)
        dist = Categorical(logits=self._logits(table, seats, action_mask))
        if action is None:
            action = dist.sample()
        return action, dist.log_prob(action), dist.entropy(), self._value(table, seats, empty_seat, priv_obs)


assert NUM_ACTIONS == SEATS + DIRECT_ITEMS + OPPONENTS + OPPONENTS * DIRECT_ITEMS + OPPONENTS * OPPONENTS
