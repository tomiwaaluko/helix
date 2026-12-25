"""``apply_embedder_checkpoint``: validated tensor bytes and the input limit load into the baked
model exactly, or not at all. No model is downloaded: a ``torch.nn.Linear`` stand-in covers the
refusals and a tiny randomly initialised BERT covers host/image parity."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from helix.tools import model_policy as mp

# --- checkpoint applier --------------------------------------------------------------------------

torch = pytest.importorskip("torch")
safetensors_torch = pytest.importorskip("safetensors.torch")


class _Transformer:
    def __init__(self, inner: Any) -> None:
        self.auto_model = inner
        self.max_seq_length = 8192


def _model() -> list[Any]:
    torch.manual_seed(0)
    return [_Transformer(torch.nn.Linear(3, 2))]


def _checkpoint(tensors: dict[str, Any], tokenizer_config: object = None) -> mp.ValidatedCheckpoint:
    if tokenizer_config is None:
        tokenizer_config = {"model_max_length": 512}
    data = safetensors_torch.save(tensors)
    files = {
        mp.EMBEDDER_WEIGHTS: data,
        "tokenizer_config.json": json.dumps(tokenizer_config).encode("utf-8"),
    }
    return mp.ValidatedCheckpoint(files, len(data))


def _fitting_tensors() -> dict[str, Any]:
    return {"weight": torch.ones(2, 3), "bias": torch.full((2,), 2.0)}


def test_validated_tensor_bytes_are_loaded_into_the_baked_model() -> None:
    model = _model()
    trained = _fitting_tensors()
    mp.apply_embedder_checkpoint(model, _checkpoint(trained))
    state = model[0].auto_model.state_dict()
    assert torch.equal(state["weight"], trained["weight"])
    assert torch.equal(state["bias"], trained["bias"])
    assert model[0].max_seq_length == 512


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


@pytest.mark.parametrize(
    "tokenizer_config",
    [
        {},
        [],
        {"model_max_length": 0},
        {"model_max_length": -1},
        {"model_max_length": True},
        {"model_max_length": 512.0},
        {"model_max_length": "512"},
        {"model_max_length": 8193},
    ],
)
def test_an_input_limit_outside_the_baked_one_is_refused(tokenizer_config: object) -> None:
    model = _model()
    before = {k: v.clone() for k, v in model[0].auto_model.state_dict().items()}
    with pytest.raises(mp.CheckpointRefused, match="model_max_length"):
        mp.apply_embedder_checkpoint(model, _checkpoint(_fitting_tensors(), tokenizer_config))
    after = model[0].auto_model.state_dict()
    assert all(torch.equal(before[k], after[k]) for k in before)
    assert model[0].max_seq_length == 8192


def test_a_checkpoint_without_weights_is_refused() -> None:
    with pytest.raises(mp.CheckpointRefused, match="no model.safetensors"):
        mp.apply_embedder_checkpoint(_model(), mp.ValidatedCheckpoint({}, 0))


# --- host and image modes agree on long inputs ---------------------------------------------------


def _tiny_base(path: Path) -> None:
    """A randomly initialised, tiny real BERT with a long input limit. Nothing is downloaded."""
    transformers = pytest.importorskip("transformers")
    vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "ocean", "tide"]
    path.mkdir()
    (path / "vocab.txt").write_text("\n".join(vocab) + "\n", encoding="utf-8")
    torch.manual_seed(0)
    config = transformers.BertConfig(
        vocab_size=len(vocab),
        hidden_size=16,
        num_hidden_layers=1,
        num_attention_heads=2,
        intermediate_size=32,
        max_position_embeddings=1024,
    )
    transformers.BertModel(config).save_pretrained(path)
    transformers.BertTokenizerFast(str(path / "vocab.txt")).save_pretrained(path)


def test_a_long_input_embeds_the_same_in_host_and_image_modes(tmp_path: Path) -> None:
    sentence_transformers = pytest.importorskip("sentence_transformers")

    def load(path: Path) -> Any:
        return sentence_transformers.SentenceTransformer(str(path), local_files_only=True)

    base_dir, checkpoint_dir = tmp_path / "base", tmp_path / "checkpoint"
    _tiny_base(base_dir)
    trained = load(base_dir)
    trained.max_seq_length = 512  # what the trainer does before it saves
    with torch.no_grad():
        for parameter in trained.parameters():
            parameter.add_(0.01)
    trained.save(str(checkpoint_dir), create_model_card=False)

    host = load(checkpoint_dir)
    image = load(base_dir)
    assert image.max_seq_length > 512
    files = {
        name: (checkpoint_dir / name).read_bytes()
        for name in (mp.EMBEDDER_WEIGHTS, "tokenizer_config.json")
    }
    mp.apply_embedder_checkpoint(image, mp.ValidatedCheckpoint(files, 0))

    long_input = "ocean tide " * 400
    assert len(host.tokenizer(long_input, truncation=False)["input_ids"]) > 512
    texts = [long_input, "ocean tide"]
    torch.testing.assert_close(
        image.encode(texts, convert_to_tensor=True),
        host.encode(texts, convert_to_tensor=True),
        rtol=0,
        atol=1e-5,
    )
    assert image.max_seq_length == host.max_seq_length == 512
