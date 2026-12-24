"""``apply_embedder_checkpoint``: validated tensor bytes load into the baked model exactly, or
not at all. Uses a tiny ``torch.nn.Linear`` stand-in, never a real model."""

from __future__ import annotations

from typing import Any

import pytest

from helix.tools import model_policy as mp

# --- checkpoint applier --------------------------------------------------------------------------

torch = pytest.importorskip("torch")
safetensors_torch = pytest.importorskip("safetensors.torch")


class _Transformer:
    def __init__(self, inner: Any) -> None:
        self.auto_model = inner


def _model() -> list[Any]:
    torch.manual_seed(0)
    return [_Transformer(torch.nn.Linear(3, 2))]


def _checkpoint(tensors: dict[str, Any]) -> mp.ValidatedCheckpoint:
    data = safetensors_torch.save(tensors)
    return mp.ValidatedCheckpoint({mp.EMBEDDER_WEIGHTS: data}, len(data))


def test_validated_tensor_bytes_are_loaded_into_the_baked_model() -> None:
    model = _model()
    trained = {"weight": torch.ones(2, 3), "bias": torch.full((2,), 2.0)}
    mp.apply_embedder_checkpoint(model, _checkpoint(trained))
    state = model[0].auto_model.state_dict()
    assert torch.equal(state["weight"], trained["weight"])
    assert torch.equal(state["bias"], trained["bias"])


@pytest.mark.parametrize(
    "tensors",
    [
        {"weight": torch.ones(2, 3)},
        {"weight": torch.ones(2, 3), "bias": torch.ones(2), "extra": torch.ones(1)},
        {"weight": torch.ones(3, 3), "bias": torch.ones(2)},
        {"encoder.weight": torch.ones(2, 3), "encoder.bias": torch.ones(2)},
    ],
)
def test_a_checkpoint_that_does_not_fit_exactly_is_refused(tensors: dict[str, Any]) -> None:
    model = _model()
    before = {k: v.clone() for k, v in model[0].auto_model.state_dict().items()}
    with pytest.raises(mp.CheckpointRefused):
        mp.apply_embedder_checkpoint(model, _checkpoint(tensors))
    after = model[0].auto_model.state_dict()
    assert all(torch.equal(before[k], after[k]) for k in before)


def test_a_checkpoint_without_weights_is_refused() -> None:
    with pytest.raises(mp.CheckpointRefused, match="no model.safetensors"):
        mp.apply_embedder_checkpoint(_model(), mp.ValidatedCheckpoint({}, 0))
