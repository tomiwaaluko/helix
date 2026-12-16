"""The paired promotion gate, on the recorded BRIGHT canaries and synthetic edge cases."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from helix.rag.promotion.promote import GateConfig, PromoteConfig, paired_gate
from helix.rag.promotion.stats import flip_counts, paired_bootstrap_ci, sign_test_p

_BASELINES = Path(__file__).resolve().parents[2] / "evals" / "baselines"


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((_BASELINES / f"bright_{name}_canary_flips.json").read_text())
    return data


def _arms(data: dict[str, Any]) -> tuple[list[float], list[float]]:
    rows = data["per_question"]
    return [r["base"] for r in rows], [r["candidate"] for r in rows]


def _synthetic(*moves: tuple[int, float], n: int = 30) -> tuple[list[float], list[float]]:
    """``moves`` = (count, delta) groups; the rest of the ``n`` questions do not move."""
    deltas = [d for count, d in moves for _ in range(count)]
    deltas += [0.0] * (n - len(deltas))
    before = [0.5] * n
    return before, [b + d for b, d in zip(before, deltas, strict=True)]


@pytest.mark.parametrize(
    ("name", "p"),
    [("b3", 0.041389), ("b5", 0.041389), ("b4", 0.052479)],  # b4 is the borderline one
)
def test_recorded_bright_canaries_promote_at_the_default_alpha(name: str, p: float) -> None:
    passed, m = paired_gate(*_arms(_fixture(name)), PromoteConfig())

    assert passed
    assert m["gate"]["checks"] == {
        "min_n": True,
        "ci_low_gt_min_effect": True,
        "sign_test": True,
        "regression_budget": True,
    }
    assert m["paired"]["sign_test_p"] == pytest.approx(p, abs=1e-6)
    assert m["paired"]["ci_low"] > 0.02  # the 90% interval sits inside the recorded 95% one
    assert len(m["deltas"]) == m["paired"]["n"] == 51


def test_alpha_is_the_one_level_both_conditions_use() -> None:
    """At alpha 0.05 the borderline B4 canary archives on the sign test, not the interval."""
    passed, m = paired_gate(*_arms(_fixture("b4")), PromoteConfig(gate=GateConfig(alpha=0.05)))

    assert not passed
    assert m["gate"]["checks"]["sign_test"] is False
    assert m["gate"]["checks"]["ci_low_gt_min_effect"] is True
    assert m["paired"]["ci_low"] == pytest.approx(0.010458, abs=1e-6)  # the recorded 95% CI


def test_a_mean_positive_but_non_significant_candidate_archives() -> None:
    passed, m = paired_gate(*_synthetic((6, 0.2), (4, -0.1)), PromoteConfig())

    assert m["paired"]["mean"] > 0
    assert not passed
    assert m["gate"]["checks"]["sign_test"] is False


def test_a_few_large_gains_pass_the_interval_but_not_the_sign_test() -> None:
    """4 movers can never reach p < 0.10 (2/16); the magnitude-blind sign test vetoes."""
    passed, m = paired_gate(*_synthetic((4, 0.5)), PromoteConfig())

    assert m["gate"]["checks"] == {
        "min_n": True,
        "ci_low_gt_min_effect": True,
        "sign_test": False,
        "regression_budget": True,
    }
    assert m["paired"]["sign_test_p"] == pytest.approx(0.125)
    assert not passed


def test_many_small_gains_and_a_few_large_losses_fail_the_interval() -> None:
    passed, m = paired_gate(*_synthetic((12, 0.05), (2, -0.5)), PromoteConfig())

    assert m["gate"]["checks"] == {
        "min_n": True,
        "ci_low_gt_min_effect": False,
        "sign_test": True,
        "regression_budget": True,
    }
    assert not passed


def test_a_significant_sign_test_in_the_regressing_direction_is_no_lift() -> None:
    """Most questions got worse: p < alpha, a positive interval, and still no promotion."""
    passed, m = paired_gate(*_synthetic((5, 0.5), (20, -0.02)), PromoteConfig())

    assert m["paired"]["sign_test_p"] < 0.10
    assert m["gate"]["checks"] == {
        "min_n": True,
        "ci_low_gt_min_effect": True,
        "sign_test": False,
        "regression_budget": True,
    }
    assert not passed


def test_too_small_a_canary_archives_however_large_the_lift() -> None:
    passed, m = paired_gate(*_synthetic((29, 0.5), n=29), PromoteConfig())

    assert m["gate"]["checks"]["min_n"] is False
    assert m["gate"]["checks"]["sign_test"] is True
    assert not passed


def test_min_effect_raises_the_interval_bar() -> None:
    arms = _arms(_fixture("b5"))
    passed, m = paired_gate(*arms, PromoteConfig(gate=GateConfig(min_effect=0.05)))

    assert m["paired"]["ci_low"] < 0.05
    assert not passed


def test_gate_config_reads_and_validates_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert GateConfig.from_env() == GateConfig(alpha=0.10, min_n=30, min_effect=0.0)
    monkeypatch.setenv("HELIX_GATE_ALPHA", "0.05")
    monkeypatch.setenv("HELIX_GATE_MIN_N", "50")
    monkeypatch.setenv("HELIX_GATE_MIN_EFFECT", "0.01")
    assert GateConfig.from_env() == GateConfig(alpha=0.05, min_n=50, min_effect=0.01)
    monkeypatch.setenv("HELIX_GATE_ALPHA", "5")
    with pytest.raises(ValueError, match="alpha"):
        GateConfig.from_env()
    monkeypatch.setenv("HELIX_GATE_ALPHA", "abc")
    with pytest.raises(ValueError, match="HELIX_GATE_ALPHA='abc' is not a valid float"):
        GateConfig.from_env()
    with pytest.raises(ValueError, match="min_n"):
        GateConfig(min_n=0)


@pytest.mark.parametrize("bad", ["nan", "inf", "1", "-1"])
def test_gate_config_rejects_an_impossible_min_effect(
    monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    """A recall delta lies in [-1, 1]: such a bar would archive every candidate silently."""
    monkeypatch.setenv("HELIX_GATE_MIN_EFFECT", bad)
    with pytest.raises(ValueError, match="min_effect"):
        GateConfig.from_env()


@pytest.mark.parametrize("name", ["b3", "b4", "b5"])
def test_shared_stats_reproduce_the_recorded_analysis_output(name: str) -> None:
    """scripts/analyze_canary_flips.py (95%, 10k resamples, seed 0) imports these functions."""
    data = _fixture(name)
    before, after = _arms(data)
    flips = flip_counts(before, after)

    deltas = [r["delta"] for r in data["per_question"]]
    assert paired_bootstrap_ci(deltas, samples=10000, seed=0) == data["delta_ci"]
    assert flips == {k: data[k] for k in flips}
    assert sign_test_p(flips["improved"], flips["regressed"]) == data["sign_test_p"]


@pytest.mark.parametrize(("name", "hit_to_miss"), [("b3", 3), ("b4", 4), ("b5", 4)])
def test_a_zero_budget_would_veto_every_recorded_canary(name: str, hit_to_miss: int) -> None:
    """Borderline results promote (the default has no budget); a budget of 0 would archive."""
    arms = _arms(_fixture(name))
    assert GateConfig().max_hit_to_miss is None
    assert GateConfig().max_hit_to_miss_per_signature == {}

    passed, m = paired_gate(*arms, PromoteConfig(gate=GateConfig(max_hit_to_miss=0)))

    assert m["paired"]["hit_to_miss"] == hit_to_miss
    assert m["gate"]["checks"]["regression_budget"] is False
    assert not passed
    assert paired_gate(*arms, PromoteConfig(gate=GateConfig(max_hit_to_miss=hit_to_miss)))[0]


def _five_hit_to_miss() -> tuple[list[float], list[float], list[dict[str, str]]]:
    """20 Miss->Hit-sized gains and 5 Hit->Miss questions (20-24) on one signature."""
    before, after = _synthetic((20, 0.5), (5, -0.5))
    flips = [{"question_id": f"q{i}", "signature": "lexical_only"} for i in range(20, 25)]
    return before, after, flips


def test_five_hit_to_miss_on_one_signature_archive_under_a_budget_of_two() -> None:
    before, after, flips = _five_hit_to_miss()
    budget = GateConfig(max_hit_to_miss_per_signature={"lexical_only": 2})

    passed, m = paired_gate(before, after, PromoteConfig(gate=budget), flips)

    assert m["paired"]["mean"] > 0
    assert m["gate"]["checks"] == {
        "min_n": True,
        "ci_low_gt_min_effect": True,
        "sign_test": True,
        "regression_budget": False,
    }
    assert m["gate"]["hit_to_miss"] == flips
    assert m["gate"]["max_hit_to_miss_per_signature"] == {"lexical_only": 2}
    assert not passed
    other = GateConfig(max_hit_to_miss_per_signature={"semantic_mismatch": 2})
    assert paired_gate(before, after, PromoteConfig(gate=other), flips)[0]
    assert paired_gate(before, after, PromoteConfig(), flips)[0]
    at_cap = GateConfig(max_hit_to_miss_per_signature={"lexical_only": 5})
    assert paired_gate(before, after, PromoteConfig(gate=at_cap), flips)[0]


def test_a_per_signature_budget_refuses_unlabelled_hit_to_miss_questions() -> None:
    before, after, _ = _five_hit_to_miss()
    budget = GateConfig(max_hit_to_miss_per_signature={"lexical_only": 2})
    with pytest.raises(ValueError, match="labelled"):
        paired_gate(before, after, PromoteConfig(gate=budget))


def test_gate_config_reads_and_validates_the_regression_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HELIX_GATE_MAX_HIT_TO_MISS", "3")
    monkeypatch.setenv("HELIX_GATE_MAX_HIT_TO_MISS_LEXICAL_ONLY", "0")
    assert GateConfig.from_env() == GateConfig(
        max_hit_to_miss=3, max_hit_to_miss_per_signature={"lexical_only": 0}
    )
    monkeypatch.setenv("HELIX_GATE_MAX_HIT_TO_MISS", "-1")
    with pytest.raises(ValueError, match="max_hit_to_miss must be >= 0"):
        GateConfig.from_env()
    monkeypatch.setenv("HELIX_GATE_MAX_HIT_TO_MISS", "two")
    with pytest.raises(ValueError, match="HELIX_GATE_MAX_HIT_TO_MISS='two' is not a valid int"):
        GateConfig.from_env()
    with pytest.raises(ValueError, match="caps >= 0"):
        GateConfig(max_hit_to_miss_per_signature={"lexical_only": -1})


@pytest.mark.parametrize("suffix", ["LEXICAL", "MULTI_HOP_MISS", "AMBIGUOUS"])
def test_a_budget_on_a_signature_no_hit_to_miss_question_can_get_fails_at_startup(
    monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    """A typo, or a signature classify() never gives a question with no gold retrieved, would
    otherwise leave the gate silently without the budget the operator set."""
    monkeypatch.setenv(f"HELIX_GATE_MAX_HIT_TO_MISS_{suffix}", "0")
    with pytest.raises(ValueError, match=f"HELIX_GATE_MAX_HIT_TO_MISS_{suffix} names no budget"):
        GateConfig.from_env()
    with pytest.raises(ValueError, match="only labels a Hit->Miss question can get"):
        GateConfig(max_hit_to_miss_per_signature={suffix.lower(): 0})


def test_gate_config_reads_and_validates_the_canary_use_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert GateConfig().max_canary_uses == 5
    monkeypatch.setenv("HELIX_GATE_MAX_CANARY_USES", "8")
    assert GateConfig.from_env() == GateConfig(max_canary_uses=8)
    monkeypatch.setenv("HELIX_GATE_MAX_CANARY_USES", "0")
    with pytest.raises(ValueError, match="max_canary_uses must be >= 1"):
        GateConfig.from_env()
