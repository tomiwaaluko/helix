"""Paired statistics for the promotion canary: bootstrap CI, sign test, flip counts.

Shared by the promotion gate (``promote.py``) and ``scripts/analyze_canary_flips.py``, so the
gate decides on the same numbers the analysis script reports.
"""

from __future__ import annotations

import random
import statistics
from math import comb

_EPS = 1e-9


def paired_bootstrap_ci(
    deltas: list[float], *, samples: int, seed: int, alpha: float = 0.05
) -> dict[str, float]:
    """Bootstrap the mean of the *paired* per-question deltas (resample questions).

    The interval is two-sided at ``1 - alpha``. ``p_le_0`` is the fraction of resampled
    means ``<= 0`` (a one-sided bootstrap p-value). Raises on an empty list.
    """
    n = len(deltas)
    mean = statistics.fmean(deltas)
    rng = random.Random(seed)
    boot = sorted(sum(deltas[rng.randrange(n)] for _ in range(n)) / n for _ in range(samples))
    ci_low = boot[int((alpha / 2) * samples)]
    ci_high = boot[min(int((1 - alpha / 2) * samples), samples - 1)]
    p_le_0 = sum(1 for b in boot if b <= 0.0) / samples
    return {"mean": mean, "ci_low": ci_low, "ci_high": ci_high, "p_le_0": p_le_0, "n": n}


def sign_test_p(improved: int, regressed: int) -> float:
    """Two-sided exact binomial sign test p-value over questions that moved."""
    n = improved + regressed
    if n == 0:
        return 1.0
    k = min(improved, regressed)
    tail = sum(comb(n, i) for i in range(0, k + 1)) / (1 << n)  # 2**n, typed as int
    return min(1.0, 2 * tail)


def hit_to_miss_indices(before: list[float], after: list[float]) -> list[int]:
    """Questions that found gold before and none after (the gate's regression budget counts)."""
    return [i for i, (b, a) in enumerate(zip(before, after, strict=True)) if b > 0.0 and a == 0.0]


def flip_counts(before: list[float], after: list[float]) -> dict[str, int]:
    """Per-question movement between two arms (recall is fractional for multi-gold questions)."""
    pairs = list(zip(before, after, strict=True))
    return {
        "improved": sum(1 for b, a in pairs if a - b > _EPS),
        "regressed": sum(1 for b, a in pairs if a - b < -_EPS),
        "unchanged": sum(1 for b, a in pairs if abs(a - b) <= _EPS),
        "miss_to_hit": sum(1 for b, a in pairs if b == 0.0 and a > 0.0),
        "hit_to_miss": len(hit_to_miss_indices(before, after)),
    }
