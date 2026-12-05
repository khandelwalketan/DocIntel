"""Exponential backoff with full jitter.

ceiling(attempt) = min(cap, base * 2^(attempt-1)); delay = uniform(0, ceiling).
Jitter stops many failed jobs from retrying in lockstep and hammering a recovering service.
"""

import random

_default_rng = random.Random()


def backoff_seconds(
    attempt: int, base: float, cap: float, rng: random.Random | None = None
) -> float:
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    ceiling = min(cap, base * (2 ** (attempt - 1)))
    return (rng or _default_rng).uniform(0.0, ceiling)
