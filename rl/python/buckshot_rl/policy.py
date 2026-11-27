"""`BuckshotPolicy`: a masked actor over `obs` and a critic that may also read `priv_obs`.

The actor reads `obs` alone, never `priv_obs`: the hidden state is for the
critic, which only shapes the advantages during training (an asymmetric
actor-critic). Illegal actions get a logit of `MASKED_LOGIT`, so they are
never sampled and their probability is exactly zero in float32, while the
log-softmax and its gradients stay finite (`-inf` would turn them to NaN).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import torch
from torch import nn
from torch.distributions import Categorical

from ._native import NUM_ACTIONS, OBS_DIM, PRIV_OBS_DIM

MASKED_LOGIT = -1e9


def layer_init(layer: nn.Linear, std: float = float(np.sqrt(2)), bias: float = 0.0) -> nn.Linear:
    """Orthogonal weights and a constant bias."""
    nn.init.orthogonal_(layer.weight, std)
    nn.init.constant_(layer.bias, bias)
    return layer


def mlp(width_in: int, hidden: int) -> nn.Sequential:
    return nn.Sequential(
        layer_init(nn.Linear(width_in, hidden)),
        nn.ReLU(),
        layer_init(nn.Linear(hidden, hidden)),
        nn.ReLU(),
    )


class BuckshotPolicy(nn.Module):
    """One policy for every seat (actions and observations are relative to the actor).

    `asymmetric=True` feeds the critic `[obs, priv_obs]`; `False` feeds it `obs`.

    `forward` and `forward_eval` take PufferLib's packed observations,
    `[obs | action_mask | priv_obs]` per row (`priv_obs` only when
    asymmetric), as `BuckshotPufferEnv` writes them, and return
    `(masked logits, value)`.
    """

    def __init__(self, hidden: int = 256, asymmetric: bool = True) -> None:
        super().__init__()
        self.hidden = hidden
        self.asymmetric = asymmetric
        self.actor = mlp(OBS_DIM, hidden)
        self.actor_head = layer_init(nn.Linear(hidden, NUM_ACTIONS), std=0.01)
        self.critic = mlp(OBS_DIM + PRIV_OBS_DIM if asymmetric else OBS_DIM, hidden)
        self.critic_head = layer_init(nn.Linear(hidden, 1), std=1.0)

    @property
    def packed_dim(self) -> int:
        """The width of one packed observation row."""
        return OBS_DIM + NUM_ACTIONS + (PRIV_OBS_DIM if self.asymmetric else 0)

    def logits(self, obs: torch.Tensor, action_mask: torch.Tensor) -> torch.Tensor:
        """Action logits from `obs` alone, `MASKED_LOGIT` where `action_mask` is 0."""
        logits = self.actor_head(self.actor(obs))
        return logits.masked_fill(action_mask == 0, MASKED_LOGIT)

    def value(self, obs: torch.Tensor, priv_obs: torch.Tensor | None = None) -> torch.Tensor:
        """The critic's value, shape `(batch,)`."""
        if self.asymmetric:
            if priv_obs is None:
                raise ValueError("an asymmetric critic needs priv_obs")
            obs = torch.cat([obs, priv_obs], dim=-1)
        return self.critic_head(self.critic(obs)).squeeze(-1)

    def get_action_and_value(
        self,
        obs: torch.Tensor,
        action_mask: torch.Tensor,
        priv_obs: torch.Tensor | None = None,
        action: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor, torch.Tensor]:
        """`(action, log_prob, entropy, value)`; samples a legal action when `action` is None."""
        dist = Categorical(logits=self.logits(obs, action_mask))
        if action is None:
            action = dist.sample()
        return action, dist.log_prob(action), dist.entropy(), self.value(obs, priv_obs)

    def unpack(self, observations: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor | None]:
        """Splits packed rows into `(obs, action_mask, priv_obs or None)`."""
        if observations.shape[-1] != self.packed_dim:
            raise ValueError(f"packed observations have width {observations.shape[-1]}, expected {self.packed_dim}")
        obs, action_mask, priv_obs = torch.split(
            observations, [OBS_DIM, NUM_ACTIONS, observations.shape[-1] - OBS_DIM - NUM_ACTIONS], dim=-1
        )
        return obs, action_mask, priv_obs if self.asymmetric else None

    def forward_eval(self, observations: torch.Tensor, state: Any = None) -> tuple[torch.Tensor, torch.Tensor]:
        obs, action_mask, priv_obs = self.unpack(observations.float())
        return self.logits(obs, action_mask), self.value(obs, priv_obs).unsqueeze(-1)

    def forward(self, observations: torch.Tensor, state: Any = None) -> tuple[torch.Tensor, torch.Tensor]:
        return self.forward_eval(observations, state)


def save_checkpoint(path: str | Path, policy: BuckshotPolicy, **extra: Any) -> None:
    """Saves the weights, the shape of the policy and `extra` (plain data)."""
    torch.save(
        {"state_dict": policy.state_dict(), "policy": {"hidden": policy.hidden, "asymmetric": policy.asymmetric}, **extra},
        path,
    )


def load_checkpoint(path: str | Path, device: str | torch.device = "cpu") -> tuple[BuckshotPolicy, dict[str, Any]]:
    """The policy saved at `path` and the whole checkpoint dict."""
    checkpoint = torch.load(path, map_location=device, weights_only=True)
    policy = BuckshotPolicy(**checkpoint["policy"]).to(device)
    policy.load_state_dict(checkpoint["state_dict"])
    return policy, checkpoint
