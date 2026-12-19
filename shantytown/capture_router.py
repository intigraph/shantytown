"""Resolve capture visibility using only the deployment's ordered policy."""
from dataclasses import dataclass
from typing import Literal

Destination = Literal["quipu", "spool"]


@dataclass(frozen=True)
class Policy:
    default_level: str
    order: tuple[str, ...]
    destinations: dict[str, Destination]
    by_agent: dict[str, str]


@dataclass(frozen=True)
class Context:
    policy: Policy
    agent: str
    channel: str
    labels: tuple[str, ...] = ()


def resolve(ctx: Context) -> Destination:
    policy = ctx.policy
    candidates = {policy.default_level}
    if ctx.agent in policy.by_agent:
        candidates.add(policy.by_agent[ctx.agent])
    candidates.update(label.removeprefix("capture:") for label in ctx.labels
                      if label.startswith("capture:"))
    # Labels can change independently of validated configuration.
    if not candidates.issubset(policy.order):
        return "spool"
    return policy.destinations[max(candidates, key=policy.order.index)]
