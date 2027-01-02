"""Embedding fine-tune loop — InfoNCE over mined contrastive triplets.

Fine-tunes the base embedding model (Nomic Embed v1.5) with
CachedMultipleNegativesRankingLoss (the sentence-transformers InfoNCE objective) on
``(query, gold_passage, hard_negatives)`` triplets, and saves the candidate
checkpoint to ``output_dir``.

The heavy training backend is injectable (``train_fn``), mirroring how
``Embedder`` injects ``encode_fn``: unit tests pass a stub that writes a sentinel
checkpoint, so the loop's orchestration is tested without loading the 0.5 GB
model or running gradient descent. The default backend lazily imports
sentence-transformers and runs the real fit.

Determinism: the trainer seeds torch/numpy/python RNGs from ``config.seed`` so
two runs over the same triplets produce the same checkpoint (the research thesis
needs reproducible candidates).
"""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from itertools import zip_longest
from os import PathLike
from pathlib import Path
from typing import Any

from helix.rag.trainer.triplets import Triplet
from helix.tools.model_policy import load_model

DEFAULT_BASE_MODEL = "nomic-ai/nomic-embed-text-v1.5"

# Corpus passages are indexed at <=512 tokens (the chunker's max_tokens), so
# training never needs the model's 8192-token default. Capping here bounds the
# activation memory on the CPU box. Gradient caching replays at most four texts
# at a time with gradients, even when the contrastive batch has more candidates.
# Tokenized inputs, cached embeddings and their gradients, and similarity scores
# still grow with the candidate pool.
_MAX_TRAIN_SEQ_LEN = 512
_MAX_TRAIN_MINI_BATCH_SIZE = 4


@dataclass(frozen=True)
class TrainConfig:
    """Fine-tune hyperparameters (mirrors data-model.md embedding_jobs.config)."""

    lr: float = 2e-5
    # This is the contrastive batch size. Encoder activations are bounded by the
    # smaller of this and _MAX_TRAIN_MINI_BATCH_SIZE.
    batch_size: int = 4
    epochs: int = 3
    loss: str = "info_nce"
    negatives_per_query: int = 4
    warmup_ratio: float = 0.1
    seed: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# Shared by the CLI (`helix finetune`) and the production finetune worker.
DEFAULT_TRAIN_CONFIG = TrainConfig()


@dataclass
class TrainResult:
    base_model: str
    output_dir: str
    triplets_count: int
    config: TrainConfig = field(default_factory=TrainConfig)


# train_fn(base_model, triplets, output_dir, config) -> None  (saves to output_dir)
TrainFn = Callable[[str, list[Triplet], str, TrainConfig], None]


def _seed_everything(seed: int) -> None:
    import random

    random.seed(seed)
    try:
        import numpy as np

        np.random.seed(seed)
    except ImportError:  # pragma: no cover - numpy ships with torch
        pass
    try:
        import torch

        torch.manual_seed(seed)
    except ImportError:  # pragma: no cover - torch ships with sentence-transformers
        pass


# The Nomic Embed v1.5 remote modeling code round-trips its transformer weights
# under a doubled key prefix: ``save_pretrained`` writes ``encoder.encoder.layers.*``
# but the model structure expects ``encoder.layers.*``, so a reload silently drops
# every fine-tuned transformer-layer tensor (only the 4 embedding/layernorm keys
# bind) and falls back to base weights. The candidate then *looks* trained but
# embeds like the base model — a silent no-op that poisons every canary. We strip
# the erroneous doubling from the saved checkpoint so it round-trips.
_DOUBLED_PREFIX = "encoder.encoder."
_CANONICAL_PREFIX = "encoder."


def _normalize_nomic_checkpoint(output_dir: str) -> int:
    """Rewrite saved ``*.safetensors`` to de-double the ``encoder.encoder.`` prefix.

    Idempotent and self-limiting: it only touches keys that carry the doubled
    prefix, so a checkpoint saved by a future (fixed) library version is left
    untouched. Returns the number of keys rewritten across all shards.
    """
    from safetensors import safe_open
    from safetensors.torch import save_file

    rewritten = 0
    for shard in Path(output_dir).glob("*.safetensors"):
        with safe_open(shard, framework="pt") as handle:
            metadata = handle.metadata() or {"format": "pt"}
            tensors = {key: handle.get_tensor(key) for key in handle.keys()}
        if not any(key.startswith(_DOUBLED_PREFIX) for key in tensors):
            continue
        fixed = {
            (_CANONICAL_PREFIX + key[len(_DOUBLED_PREFIX) :])
            if key.startswith(_DOUBLED_PREFIX)
            else key: value
            for key, value in tensors.items()
        }
        rewritten += sum(1 for key in tensors if key.startswith(_DOUBLED_PREFIX))
        save_file(fixed, shard, metadata=metadata)
    return rewritten


class _StopTrainingCallback:
    """Checks *stop_event* on trainer step boundaries without eager transformers import."""

    def __init__(self, stop_event: threading.Event) -> None:
        self._stop_event = stop_event

    def on_epoch_begin(self, args: object, state: object, control: Any, **_: object) -> None:
        if self._stop_event.is_set():
            control.should_training_stop = True

    def on_step_begin(self, args: object, state: object, control: Any, **_: object) -> None:
        if self._stop_event.is_set():
            control.should_training_stop = True

    def on_step_end(self, args: object, state: object, control: Any, **_: object) -> None:
        if self._stop_event.is_set():
            control.should_training_stop = True

    def as_trainer_callback(self) -> Any:
        from transformers import TrainerCallback

        hook = self

        class _Hook(TrainerCallback):
            def on_epoch_begin(
                self, args: object, state: object, control: Any, **kwargs: object
            ) -> None:
                hook.on_epoch_begin(args, state, control, **kwargs)

            def on_step_begin(
                self, args: object, state: object, control: Any, **kwargs: object
            ) -> None:
                hook.on_step_begin(args, state, control, **kwargs)

            def on_step_end(
                self, args: object, state: object, control: Any, **kwargs: object
            ) -> None:
                hook.on_step_end(args, state, control, **kwargs)

        return _Hook()


def _default_train_fn(
    base_model: str,
    triplets: list[Triplet],
    output_dir: str,
    config: TrainConfig,
    *,
    stop_event: threading.Event | None = None,
) -> None:
    """Real backend: sentence-transformers cached InfoNCE fit + save."""
    from datasets import Dataset  # type: ignore[import-untyped]  # datasets has no py.typed
    from sentence_transformers import SentenceTransformer
    from sentence_transformers.sentence_transformer.data_collator import (
        SentenceTransformerDataCollator,
    )
    from sentence_transformers.sentence_transformer.losses import CachedMultipleNegativesRankingLoss
    from sentence_transformers.sentence_transformer.trainer import SentenceTransformerTrainer
    from sentence_transformers.sentence_transformer.training_args import (
        SentenceTransformerTrainingArguments,
    )

    if stop_event is not None and stop_event.is_set():
        return

    class TripletCollator(SentenceTransformerDataCollator):
        def __call__(self, features: list[dict[str, Any]]) -> dict[str, Any]:
            # For default query-to-document InfoNCE, the first two groups align
            # queries and positives. The remaining groups are concatenated into
            # the candidate pool and can have fewer rows than the query group.
            batch: dict[str, Any] = {}
            for rank, texts in enumerate(zip_longest(*(row["texts"] for row in features))):
                column = f"sentence_{rank}"
                batch.update(
                    super().__call__([{column: text} for text in texts if text is not None])
                )
            return batch

    class TripletTrainer(SentenceTransformerTrainer):
        # Let the library construct the collator so it still validates Router mappings.
        data_collator_class = TripletCollator

    _seed_everything(config.seed)

    model = load_model(
        base_model,
        "embedder",
        constructor=SentenceTransformer,
        host_kwargs={"trust_remote_code": True},
    )
    # Nomic defaults to 8192 tokens. Cap at the corpus chunk size so a stray long
    # passage cannot balloon activation memory.
    model.max_seq_length = min(model.max_seq_length or _MAX_TRAIN_SEQ_LEN, _MAX_TRAIN_SEQ_LEN)
    dataset = Dataset.from_dict({"texts": [triplet.to_texts() for triplet in triplets]})
    loss = CachedMultipleNegativesRankingLoss(
        model, mini_batch_size=min(config.batch_size, _MAX_TRAIN_MINI_BATCH_SIZE)
    )
    steps_per_epoch = math.ceil(len(triplets) / config.batch_size)
    warmup_steps = int(steps_per_epoch * config.epochs * config.warmup_ratio)
    args = SentenceTransformerTrainingArguments(
        output_dir=output_dir,
        num_train_epochs=config.epochs,
        per_device_train_batch_size=config.batch_size,
        learning_rate=config.lr,
        warmup_steps=warmup_steps,
        weight_decay=0.01,
        max_grad_norm=1.0,
        seed=config.seed,
        save_strategy="no",
        eval_strategy="no",
        disable_tqdm=True,
        report_to="none",
    )
    callbacks = [_StopTrainingCallback(stop_event).as_trainer_callback()] if stop_event else None
    trainer = TripletTrainer(
        model=model,
        args=args,
        train_dataset=dataset,
        loss=loss,
        callbacks=callbacks,
    )
    if stop_event is not None and stop_event.is_set():
        return
    trainer.train()
    if stop_event is not None and stop_event.is_set():
        return
    # create_model_card=False: we never consume the HF model card for an internal
    # checkpoint, so skip its "Computing widget examples" inference pass.
    # The earlier OOM happened during the fit itself (see ISSUES.md).
    model.save(output_dir, create_model_card=False)
    _normalize_nomic_checkpoint(output_dir)


def train_embedding(
    triplets: list[Triplet],
    output_dir: str | PathLike[str],
    *,
    base_model: str = DEFAULT_BASE_MODEL,
    config: TrainConfig | None = None,
    train_fn: TrainFn | None = None,
    stop_event: threading.Event | None = None,
) -> TrainResult:
    """Fine-tune ``base_model`` on ``triplets`` and save to ``output_dir``.

    Raises ``ValueError`` when ``triplets`` is empty — there is nothing to train
    on, and a no-op checkpoint would silently masquerade as a fine-tune.
    """
    if not triplets:
        raise ValueError("train_embedding requires at least one triplet")

    cfg = config or TrainConfig()
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    if train_fn is not None:
        train_fn(base_model, triplets, str(out), cfg)
    else:
        _default_train_fn(base_model, triplets, str(out), cfg, stop_event=stop_event)

    return TrainResult(
        base_model=base_model,
        output_dir=str(out),
        triplets_count=len(triplets),
        config=cfg,
    )
