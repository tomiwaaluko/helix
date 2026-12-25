"""Embedder, Reranker and trainer constructors go through the model policy (spies only).

``sentence_transformers.SentenceTransformer`` / ``CrossEncoder`` are replaced by recorders, so no
model, tokenizer, network or remote code is ever touched.
"""

from __future__ import annotations

from typing import Any

import pytest

from helix.rag.trainer.train import DEFAULT_TRAIN_CONFIG, _default_train_fn
from helix.tools import model_policy as mp
from helix.tools.embedder import Embedder
from helix.tools.reranker import Reranker


class Constructed(Exception):
    """Raised by a spy to stop the caller right after construction."""


def _spy(monkeypatch: pytest.MonkeyPatch, attr: str, *, stop: bool = False) -> list[Any]:
    calls: list[Any] = []

    def construct(*args: Any, **kwargs: Any) -> object:
        calls.append((args, kwargs))
        if stop:
            raise Constructed
        return object()

    monkeypatch.setattr(f"sentence_transformers.{attr}", construct)
    return calls


@pytest.fixture(autouse=True)
def _host_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("HELIX_MODEL_POLICY", "HF_HUB_OFFLINE", "HELIX_MODELS_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mp, "image_marker_present", lambda: False)


def _image(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mp, "image_marker_present", lambda: True)
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HELIX_MODELS_DIR", "/models")


def test_host_embedder_construction_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spy(monkeypatch, "SentenceTransformer")
    Embedder().load()
    Embedder("/some/checkpoint").load()
    assert calls == [
        (("nomic-ai/nomic-embed-text-v1.5",), {"trust_remote_code": True}),
        (("/some/checkpoint",), {"trust_remote_code": True}),
    ]


def test_host_reranker_construction_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spy(monkeypatch, "CrossEncoder")
    Reranker()._load()
    assert calls == [(("BAAI/bge-reranker-base",), {})]


def test_image_embedder_and_reranker_get_only_baked_locations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _image(monkeypatch)
    st = _spy(monkeypatch, "SentenceTransformer")
    ce = _spy(monkeypatch, "CrossEncoder")
    Embedder().load()
    Reranker()._load()
    assert st == [
        (
            (mp.BAKED_MODELS["embedder"].path,),
            {"trust_remote_code": True, "local_files_only": True},
        )
    ]
    assert ce == [
        (
            (mp.BAKED_MODELS["reranker"].path,),
            {"trust_remote_code": False, "local_files_only": True},
        )
    ]


@pytest.mark.parametrize("name", ["someone/else", "/models/job1", "relative/ckpt"])
def test_image_embedder_refuses_unknown_models_and_checkpoints_without_constructing(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _image(monkeypatch)
    calls = _spy(monkeypatch, "SentenceTransformer")
    with pytest.raises(mp.ModelPolicyError):
        Embedder(name).load()
    assert calls == []


def test_image_reranker_refuses_other_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _image(monkeypatch)
    calls = _spy(monkeypatch, "CrossEncoder")
    with pytest.raises(mp.ModelPolicyError):
        Reranker("someone/else")._load()
    assert calls == []


def test_a_bad_marker_fails_the_load_instead_of_falling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> bool:
        raise mp.ModelPolicyError("marker is writable by others")

    monkeypatch.setattr(mp, "image_marker_present", broken)
    st = _spy(monkeypatch, "SentenceTransformer")
    ce = _spy(monkeypatch, "CrossEncoder")
    with pytest.raises(mp.ModelPolicyError):
        Embedder().load()
    with pytest.raises(mp.ModelPolicyError):
        Reranker()._load()
    assert st == [] and ce == []


def test_the_retired_environment_flag_does_not_enable_image_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HELIX_MODEL_POLICY", "image-strict-v1")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("HELIX_MODELS_DIR", "/models")
    calls = _spy(monkeypatch, "SentenceTransformer")
    Embedder("some/model").load()
    assert calls == [(("some/model",), {"trust_remote_code": True})]


def test_trainer_base_model_goes_through_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _spy(monkeypatch, "SentenceTransformer", stop=True)
    with pytest.raises(Constructed):
        _default_train_fn("some/base", [], "out", DEFAULT_TRAIN_CONFIG)
    assert calls == [(("some/base",), {"trust_remote_code": True})]

    _image(monkeypatch)
    calls.clear()
    with pytest.raises(Constructed):
        _default_train_fn(mp.BAKED_MODELS["embedder"].name, [], "out", DEFAULT_TRAIN_CONFIG)
    assert calls == [
        (
            (mp.BAKED_MODELS["embedder"].path,),
            {"trust_remote_code": True, "local_files_only": True},
        )
    ]
    calls.clear()
    with pytest.raises(mp.ModelPolicyError):
        _default_train_fn("some/base", [], "out", DEFAULT_TRAIN_CONFIG)
    assert calls == []
