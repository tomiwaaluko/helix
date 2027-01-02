"""Unit tests for the embedding trainer: triplet construction, train loop, jobs.

Training tests use a stub backend or a tiny offline encoder.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from helix.rag.miner.miner import FailureCase
from helix.rag.trainer.train import (
    DEFAULT_BASE_MODEL,
    TrainConfig,
    Triplet,
    train_embedding,
)
from helix.rag.trainer.triplets import build_triplets
from helix.runtime.sqlite_store import SqliteStore
from helix.tools.embedder import DOCUMENT_PREFIX, QUERY_PREFIX

_GOLD = "wiki_gold"
_NEG_A = "wiki_neg_a"
_NEG_B = "wiki_neg_b"

_CORPUS = {
    _GOLD: "The gold passage with the answer.",
    _NEG_A: "A distractor passage that was wrongly retrieved.",
    _NEG_B: "Another distractor passage.",
}


def _case(
    *,
    gold_text: str = _CORPUS[_GOLD],
    hard_negatives: list[str] | None = None,
    query: str = "what is the answer?",
) -> FailureCase:
    return FailureCase(
        example_id="ex_001",
        span_id="span_1",
        query=query,
        gold_doc_id=_GOLD,
        gold_text=gold_text,
        retrieved_top_k=[],
        hard_negatives=hard_negatives if hard_negatives is not None else [_NEG_A, _NEG_B],
        signature="semantic_mismatch",
    )


# ---------------------------------------------------------------------------
# build_triplets
# ---------------------------------------------------------------------------


def test_build_triplets_applies_prefixes() -> None:
    (triplet,) = build_triplets([_case()], _CORPUS)
    assert triplet.query == QUERY_PREFIX + "what is the answer?"
    assert triplet.positive == DOCUMENT_PREFIX + _CORPUS[_GOLD]
    assert triplet.negatives[0] == DOCUMENT_PREFIX + _CORPUS[_NEG_A]


def test_build_triplets_caps_negatives() -> None:
    (triplet,) = build_triplets([_case()], _CORPUS, negatives_per_query=1)
    assert len(triplet.negatives) == 1


def test_build_triplets_skips_case_without_gold_text() -> None:
    assert build_triplets([_case(gold_text="")], _CORPUS) == []


def test_build_triplets_skips_case_without_resolvable_negative() -> None:
    # Hard negatives not in the corpus → no usable negative → dropped by default.
    assert build_triplets([_case(hard_negatives=["wiki_missing"])], _CORPUS) == []


def test_build_triplets_allows_no_negative_when_not_required() -> None:
    (triplet,) = build_triplets([_case(hard_negatives=[])], _CORPUS, require_negative=False)
    assert triplet.negatives == ()


def test_triplet_to_texts_order() -> None:
    triplet = Triplet(query="q", positive="p", negatives=("n1", "n2"))
    assert triplet.to_texts() == ["q", "p", "n1", "n2"]


# ---------------------------------------------------------------------------
# train_embedding (stubbed backend)
# ---------------------------------------------------------------------------


def test_train_embedding_invokes_backend_and_returns_result(tmp_path: Path) -> None:
    triplets = build_triplets([_case()], _CORPUS)
    captured: dict[str, object] = {}

    def stub_train(
        base_model: str, ts: list[Triplet], output_dir: str, config: TrainConfig
    ) -> None:
        captured["base_model"] = base_model
        captured["n_triplets"] = len(ts)
        Path(output_dir, "model.sentinel").write_text("trained", encoding="utf-8")

    out = tmp_path / "candidate"
    result = train_embedding(triplets, out, train_fn=stub_train)

    assert result.base_model == DEFAULT_BASE_MODEL
    assert result.triplets_count == 1
    assert result.output_dir == str(out)
    assert (out / "model.sentinel").read_text(encoding="utf-8") == "trained"
    assert captured["n_triplets"] == 1


def test_train_embedding_rejects_empty_triplets(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one triplet"):
        train_embedding([], tmp_path / "candidate", train_fn=lambda *a: None)


def test_train_embedding_passes_config_through(tmp_path: Path) -> None:
    triplets = build_triplets([_case()], _CORPUS)
    seen: dict[str, TrainConfig] = {}

    def stub_train(
        base_model: str, ts: list[Triplet], output_dir: str, config: TrainConfig
    ) -> None:
        seen["config"] = config

    cfg = TrainConfig(lr=1e-4, batch_size=8, epochs=1)
    train_embedding(triplets, tmp_path / "c", config=cfg, train_fn=stub_train)
    assert seen["config"].lr == 1e-4
    assert seen["config"].epochs == 1


def test_train_config_to_dict_round_trips() -> None:
    cfg = TrainConfig(lr=2e-5, batch_size=16, epochs=3, negatives_per_query=4)
    d = cfg.to_dict()
    assert d["lr"] == 2e-5
    assert d["loss"] == "info_nce"
    assert d["negatives_per_query"] == 4


def _stub_encoder(monkeypatch: pytest.MonkeyPatch, vocab: list[str], *layers):
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.sentence_transformer.modules import BoW

    bow = BoW(vocab)
    bow.max_seq_length = 8192
    model = SentenceTransformer(modules=[bow, *layers], device="cpu")
    monkeypatch.setattr("helix.rag.trainer.train.load_model", lambda *args, **kwargs: model)
    monkeypatch.setattr(model, "save", lambda *args, **kwargs: None)
    return model


@pytest.mark.parametrize(
    ("counts", "batch_size"),
    [((1, 3, 2), 2), ((0, 2, 1), 2), ((0, 2, 1), 1), ((2, 2, 2), 2), ((0, 0, 0), 2)],
)
def test_default_trainer_preserves_negative_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, counts: tuple[int, ...], batch_size: int
) -> None:
    from datasets import Dataset
    from sentence_transformers.sentence_transformer.losses import MultipleNegativesRankingLoss
    from sentence_transformers.sentence_transformer.trainer import SentenceTransformerTrainer

    rows = [
        [f"q{i}", f"p{i}", *(f"n{i}_{j}" for j in range(count))] for i, count in enumerate(counts)
    ]
    triplets = [Triplet(query, positive, tuple(negatives)) for query, positive, *negatives in rows]
    vocab = [text for row in rows for text in row]
    model = _stub_encoder(monkeypatch, vocab)

    def decode(trainer: SentenceTransformerTrainer, batch) -> list[list[str]]:
        features, _ = trainer.collect_features(batch)
        return [
            [vocab[i] for i in feature["sentence_embedding"].argmax(dim=1)] for feature in features
        ]

    def inspect_batches(trainer: SentenceTransformerTrainer) -> None:
        batches = [decode(trainer, batch) for batch in trainer.get_train_dataloader()]
        assert sorted(anchor for anchors, *_ in batches for anchor in anchors) == [
            row[0] for row in rows
        ]
        assert [len(batch[0]) for batch in batches] == [
            min(batch_size, len(rows) - start) for start in range(0, len(rows), batch_size)
        ]
        for batch in batches:
            originals = [rows[int(anchor[1:])] for anchor in batch[0]]
            assert batch == [
                [row[rank] for row in originals if rank < len(row)]
                for rank in range(max(map(len, originals)))
            ]

        if len(set(counts)) == 1:
            legacy = SentenceTransformerTrainer(
                model=model,
                args=trainer.args,
                train_dataset=Dataset.from_dict(
                    {f"sentence_{i}": list(col) for i, col in enumerate(zip(*rows, strict=True))}
                ),
                loss=MultipleNegativesRankingLoss(model),
            )
            assert batches == [decode(legacy, batch) for batch in legacy.get_train_dataloader()]

    monkeypatch.setattr(SentenceTransformerTrainer, "train", inspect_batches)
    train_embedding(triplets, tmp_path, config=TrainConfig(batch_size=batch_size, seed=21))
    assert model.max_seq_length == 512


def test_default_trainer_rejects_router_without_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.sentence_transformer.modules import BoW, Router
    from sentence_transformers.sentence_transformer.trainer import SentenceTransformerTrainer

    query_encoder = BoW(["q", "p", "n"])
    document_encoder = BoW(["p", "n", "q"])
    query_encoder.max_seq_length = document_encoder.max_seq_length = 8192
    router = Router.for_query_document([query_encoder], [document_encoder])
    model = SentenceTransformer(modules=[router], device="cpu")
    monkeypatch.setattr("helix.rag.trainer.train.load_model", lambda *args, **kwargs: model)
    monkeypatch.setattr(model, "save", lambda *args, **kwargs: None)

    def unexpected_train(trainer: SentenceTransformerTrainer) -> None:
        (batch,) = trainer.get_train_dataloader()
        features, _ = trainer.collect_features(batch)
        pytest.fail(
            f"Unmapped Router reached training with routes {[f.get('task') for f in features]}"
        )

    monkeypatch.setattr(SentenceTransformerTrainer, "train", unexpected_train)
    with pytest.raises(ValueError, match="did not provide a `router_mapping`"):
        train_embedding([Triplet("q", "p", ("n",))], tmp_path)


def test_default_trainer_mixed_counts_match_infonce_loss_and_gradient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import torch
    from sentence_transformers.sentence_transformer.modules import Dense
    from sentence_transformers.sentence_transformer.trainer import SentenceTransformerTrainer

    triplets = [
        Triplet("q0", "p0", ("n0", "n5")),
        Triplet("q1", "p1", ("n1",)),
        Triplet("q2", "p2", ("n2",)),
        Triplet("q3", "p3", ("n3",)),
        Triplet("q4", "p4", ("n4", "n6")),
    ]
    batch_size = len(triplets)
    vocab = [*(t.query for t in triplets), *(t.positive for t in triplets)]
    vocab.extend(f"n{i}" for i in range(7))
    vectors = torch.tensor(
        [
            [1.0, 0.0],
            [0.0, 1.0],
            [-1.0, 0.0],
            [0.0, -1.0],
            [0.6, 0.8],
            [0.8, 0.6],
            [0.6, 0.8],
            [-0.8, 0.6],
            [0.6, -0.8],
            [0.8, 0.6],
            [0.0, 1.0],
            [1.0, 0.0],
            [0.6, -0.8],
            [-0.8, -0.6],
            [-0.6, 0.8],
            [0.8, -0.6],
            [-1.0, 0.0],
        ]
    )
    dense = Dense(
        len(vocab), 2, bias=False, activation_function=None, init_weight=vectors.T.clone()
    )
    model = _stub_encoder(monkeypatch, vocab, dense)

    expected_loss = 0.0
    expected_grad = torch.zeros_like(vectors)
    for query in range(batch_size):
        candidates = vectors[batch_size:]
        # The vectors are unit length, so cos(q, d) = q · d and its gradient
        # with respect to q is d - cos(q, d) * q. Each query sees every positive
        # and explicit negative in its softmax denominator.
        cosines = [vectors[query].dot(doc).item() for doc in candidates]
        numerators = [math.exp(20 * cosine) for cosine in cosines]
        denominator = sum(numerators)
        expected_loss += (math.log(denominator) - 20 * cosines[query]) / batch_size
        for index, (cosine, numerator) in enumerate(zip(cosines, numerators, strict=True)):
            doc = batch_size + index
            scale = 20 * (numerator / denominator - (query == index)) / batch_size
            expected_grad[query] += scale * (vectors[doc] - cosine * vectors[query])
            expected_grad[doc] += scale * (vectors[query] - cosine * vectors[doc])

    def check_training_step(trainer: SentenceTransformerTrainer) -> None:
        (batch,) = trainer.get_train_dataloader()
        features, _ = trainer.collect_features(batch)
        assert [len(feature["sentence_embedding"]) for feature in features] == [5, 5, 5, 2]
        assert trainer.loss.mini_batch_size == 4
        loss = trainer.compute_loss(model, batch)
        loss.backward()
        assert loss.item() == pytest.approx(expected_loss, abs=1e-6)
        torch.testing.assert_close(
            dense.linear.weight.grad.T.cpu(), expected_grad, atol=1e-5, rtol=1e-5
        )

    monkeypatch.setattr(SentenceTransformerTrainer, "train", check_training_step)
    train_embedding(triplets, tmp_path, config=TrainConfig(batch_size=batch_size))


# ---------------------------------------------------------------------------
# _normalize_nomic_checkpoint — fixes the doubled-prefix save/reload bug
# ---------------------------------------------------------------------------


def _write_safetensors(path: Path, keys: list[str]) -> None:
    torch = pytest.importorskip("torch")
    from safetensors.torch import save_file

    save_file({k: torch.zeros(2) for k in keys}, path, metadata={"format": "pt"})


def test_normalize_nomic_checkpoint_dedoubles_prefix(tmp_path: Path) -> None:
    pytest.importorskip("safetensors")
    from safetensors import safe_open

    from helix.rag.trainer.train import _normalize_nomic_checkpoint

    shard = tmp_path / "model.safetensors"
    _write_safetensors(
        shard,
        [
            "embeddings.word_embeddings.weight",  # untouched
            "emb_ln.weight",  # untouched
            "encoder.encoder.layers.0.attn.Wqkv.weight",  # de-doubled
            "encoder.encoder.layers.1.mlp.fc2.weight",  # de-doubled
        ],
    )

    rewritten = _normalize_nomic_checkpoint(str(tmp_path))

    assert rewritten == 2
    with safe_open(shard, framework="pt") as handle:
        keys = set(handle.keys())
    assert keys == {
        "embeddings.word_embeddings.weight",
        "emb_ln.weight",
        "encoder.layers.0.attn.Wqkv.weight",
        "encoder.layers.1.mlp.fc2.weight",
    }


def test_normalize_nomic_checkpoint_is_noop_when_already_canonical(tmp_path: Path) -> None:
    pytest.importorskip("safetensors")
    from helix.rag.trainer.train import _normalize_nomic_checkpoint

    _write_safetensors(
        tmp_path / "model.safetensors",
        ["encoder.layers.0.attn.Wqkv.weight", "emb_ln.bias"],
    )
    # Already-correct checkpoints (or a future fixed library) are left untouched.
    assert _normalize_nomic_checkpoint(str(tmp_path)) == 0


# ---------------------------------------------------------------------------
# embedding_jobs persistence
# ---------------------------------------------------------------------------


async def test_embedding_job_lifecycle(tmp_path: Path) -> None:
    async with SqliteStore(tmp_path / "helix.db") as store:
        job = await store.create_embedding_job(
            DEFAULT_BASE_MODEL, TrainConfig().to_dict(), job_id="job-1"
        )
        assert job.status == "queued"
        assert job.promoted_at is None

        await store.update_embedding_job("job-1", status="training", triplets_count=42)
        mid = await store.get_embedding_job("job-1")
        assert mid is not None
        assert mid.status == "training"
        assert mid.triplets_count == 42

        metrics = {"before": {"recall@10": 0.66}, "after": {"recall@10": 0.71}}
        await store.update_embedding_job(
            "job-1", status="promoted", metrics=metrics, artifact_uri="data/models/job-1"
        )
        done = await store.get_embedding_job("job-1")
        assert done is not None
        assert done.status == "promoted"
        assert done.metrics == metrics
        assert done.artifact_uri == "data/models/job-1"
        assert done.promoted_at is not None  # auto-set on promotion


async def test_get_embedding_job_missing_returns_none(tmp_path: Path) -> None:
    async with SqliteStore(tmp_path / "helix.db") as store:
        assert await store.get_embedding_job("nope") is None


def test_stop_training_callback_sets_should_training_stop_when_signalled() -> None:
    import threading

    from transformers import TrainerControl, TrainerState, TrainingArguments

    from helix.rag.trainer.train import _StopTrainingCallback

    stop_event = threading.Event()
    cb = _StopTrainingCallback(stop_event)
    args = TrainingArguments(output_dir="unused")
    state = TrainerState()
    control = TrainerControl()

    cb.on_step_end(args, state, control)
    assert control.should_training_stop is False

    stop_event.set()
    cb.on_step_end(args, state, control)
    assert control.should_training_stop is True

    control2 = TrainerControl()
    cb.on_step_begin(args, state, control2)
    assert control2.should_training_stop is True


def test_train_embedding_respects_pre_set_stop_event(tmp_path: Path) -> None:
    import threading
    from unittest.mock import MagicMock, patch

    triplets = build_triplets([_case()], _CORPUS)
    stop_event = threading.Event()
    stop_event.set()
    model = MagicMock(max_seq_length=512)
    trainer = MagicMock()

    with (
        patch("helix.rag.trainer.train.load_model", return_value=model),
        patch(
            "sentence_transformers.sentence_transformer.trainer.SentenceTransformerTrainer",
            return_value=trainer,
        ),
    ):
        train_embedding(triplets, tmp_path / "out", stop_event=stop_event)

    trainer.train.assert_not_called()
    model.save.assert_not_called()
