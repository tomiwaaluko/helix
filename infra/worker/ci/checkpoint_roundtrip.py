"""CI proof, run inside the worker image with no network: trained weights survive a save and a
strict reload through the production embedder hook.

1. Train a tiny fine-tune from the baked base model with the real trainer (``train_embedding``).
   The trained in-memory tensors and probe embeddings are captured right before the trainer saves.
2. Describe the saved checkpoint and require it to equal ``GOLDEN_CHECKPOINT_SCHEMA``
   (``--capture-only`` prints the description and stops, for deriving the schema).
3. Reload it in strict mode (``load_model`` + ``apply_embedder_checkpoint``, as ``Embedder`` does)
   and require every tensor to equal the trained one, the transformer layers to differ from the
   base model, and ``Embedder`` to reproduce the trained embeddings, including for a probe longer
   than the trainer's input limit, which the reload must restore.
4. A copy with one tensor renamed must be refused.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import torch  # noqa: E402
from checkpoint_schema import describe_dir, describe_schema, sizes  # noqa: E402
from helix.rag.trainer.train import TrainConfig, train_embedding  # noqa: E402
from helix.rag.trainer.triplets import Triplet  # noqa: E402
from helix.tools import model_policy as mp  # noqa: E402
from helix.tools.embedder import QUERY_PREFIX, Embedder  # noqa: E402
from helix.worker.startup_check import forbid_network  # noqa: E402
from sentence_transformers import SentenceTransformer  # noqa: E402

# Far longer than the trainer's 512-token limit, far shorter than the base model's: it embeds
# differently unless the reload restores the trained limit.
LONG_PROBE = " ".join(
    f"observation {i}: the tide at station {i} rose after the moon passed overhead"
    for i in range(80)
)
PROBES = ["what causes ocean tides", "who wrote the origin of species", LONG_PROBE]
TRIPLETS = [
    Triplet(
        query=f"question {i} about {topic}",
        positive=f"a passage that answers question {i}: {topic} is explained here",
        negatives=(f"an unrelated passage about {other}", f"more text on {other}"),
    )
    for i, (topic, other) in enumerate(
        [
            ("tides", "baking"),
            ("evolution", "football"),
            ("volcanoes", "jazz"),
            ("photosynthesis", "taxes"),
            ("magnetism", "knitting"),
            ("glaciers", "opera"),
        ]
    )
]


def _load(name: str) -> Any:
    return mp.load_model(
        name,
        "embedder",
        constructor=SentenceTransformer,
        host_kwargs={"trust_remote_code": True},
        apply_checkpoint=mp.apply_embedder_checkpoint,
    )


def _state(model: Any) -> dict[str, torch.Tensor]:
    return {k: v.detach().clone() for k, v in mp._transformer_module(model).state_dict().items()}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--capture-only", action="store_true")
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    forbid_network()
    if mp.current_policy() is None:
        raise SystemExit("strict policy is not active")

    captured: dict[str, Any] = {}
    original_save = SentenceTransformer.save

    def capturing_save(self: Any, path: str, *a: Any, **k: Any) -> Any:
        captured["state"] = _state(self)
        captured["limit"] = self.max_seq_length
        captured["probes"] = self.encode([QUERY_PREFIX + p for p in PROBES], convert_to_tensor=True)
        return original_save(self, path, *a, **k)

    SentenceTransformer.save = capturing_save  # type: ignore[method-assign]
    out = Path(os.environ["HELIX_MODELS_DIR"]) / "ci-roundtrip"
    train_embedding(TRIPLETS, out, config=TrainConfig(epochs=1, batch_size=2, lr=1e-4, seed=0))
    SentenceTransformer.save = original_save  # type: ignore[method-assign]

    found = describe_dir(out)
    report: dict[str, Any] = {"description": found, "sizes": sizes(out)}
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.capture_only:
        return
    if mp.GOLDEN_CHECKPOINT_SCHEMA is None:
        raise SystemExit("no golden schema installed")
    golden = describe_schema(mp.GOLDEN_CHECKPOINT_SCHEMA)
    if found != golden:
        raise SystemExit(
            "trainer output drifted from GOLDEN_CHECKPOINT_SCHEMA:\n"
            + json.dumps({"found": found, "golden": golden}, indent=2, sort_keys=True)
        )

    base_model = _load(mp.BAKED_MODELS["embedder"].name)
    base = _state(base_model)
    reloaded_model = _load(str(out))
    reloaded = _state(reloaded_model)
    long_tokens = reloaded_model.tokenizer(QUERY_PREFIX + LONG_PROBE, truncation=False)
    if not captured["limit"] < len(long_tokens["input_ids"]) <= base_model.max_seq_length:
        raise SystemExit("the long probe does not fall between the trained and base input limits")
    if reloaded_model.max_seq_length != captured["limit"]:
        raise SystemExit(
            f"reloaded input limit {reloaded_model.max_seq_length} != trained {captured['limit']}"
        )
    trained = captured["state"]
    if set(reloaded) != set(trained):
        raise SystemExit("reloaded tensor names differ from the trained model")
    unequal = [k for k in trained if not torch.equal(trained[k], reloaded[k])]
    if unequal:
        raise SystemExit(
            f"{len(unequal)} reloaded tensors differ from the trained ones: {unequal[:5]}"
        )
    changed = [k for k in trained if not torch.equal(trained[k], base[k])]
    layers = [k for k in changed if ".layers." in k]
    if not layers:
        raise SystemExit("training changed no transformer-layer tensor; the proof is vacuous")
    vectors = torch.tensor(Embedder(model_name=str(out)).embed_queries(PROBES))
    base_vectors = torch.tensor(Embedder().embed_queries(PROBES))
    if not torch.allclose(vectors, captured["probes"].cpu(), atol=1e-5):
        raise SystemExit("reloaded embeddings differ from the trained model's")
    if torch.allclose(vectors, base_vectors, atol=1e-5):
        raise SystemExit("reloaded embeddings equal the base model's")
    reloaded_model.max_seq_length = base_model.max_seq_length
    uncapped = reloaded_model.encode([QUERY_PREFIX + p for p in PROBES], convert_to_tensor=True)
    if torch.allclose(uncapped[-1], captured["probes"][-1], atol=1e-5):
        raise SystemExit("the long probe cannot tell the input limits apart")

    tampered = out.with_name("ci-tampered")
    shutil.copytree(out, tampered)
    from safetensors.torch import load_file, save_file

    weights = tampered / mp.EMBEDDER_WEIGHTS
    tensors = load_file(weights)
    first = sorted(tensors)[0]
    tensors["renamed." + first] = tensors.pop(first)
    save_file(tensors, weights, metadata={"format": "pt"})
    try:
        _load(str(tampered))
    except mp.CheckpointRefused as exc:
        print(f"tampered checkpoint refused: {exc}"[:300])
    else:
        raise SystemExit("a checkpoint with a renamed tensor was accepted")

    report["proof"] = {
        "tensors": len(trained),
        "input_limit": captured["limit"],
        "long_probe_tokens": len(long_tokens["input_ids"]),
        "changed_by_training": len(changed),
        "changed_layer_tensors": len(layers),
        "max_probe_delta_vs_trained": float((vectors - captured["probes"].cpu()).abs().max()),
        "max_probe_delta_vs_base": float((vectors - base_vectors).abs().max()),
    }
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report["proof"], indent=2))
    print("round trip passed")


if __name__ == "__main__":
    main()
