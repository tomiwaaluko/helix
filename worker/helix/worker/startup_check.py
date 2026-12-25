"""Offline startup check for the worker image: ``python -m helix.worker.startup_check``.

Exits non-zero unless, with every network connection and name lookup refused in-process:

* the strict model policy is active (valid root-owned marker, non-root worker, offline env);
* every baked model file still has the SHA-256 recorded at build time (``--verify-bytes``);
* the baked embedder and reranker load through the normal hooks and produce finite output.

The audit hook turns any attempted egress into a failure, so the check proves the models load
without the network even where the container has one.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sys
from collections.abc import Sequence
from pathlib import Path

import click

from helix.tools import model_policy

logger = logging.getLogger("helix.startup_check")

_NETWORK_EVENTS = frozenset({"socket.connect", "socket.getaddrinfo", "socket.gethostbyname"})
_MANIFEST = Path("/opt/helix/models/MANIFEST.json")


class EgressAttempted(RuntimeError):
    pass


def forbid_network() -> None:
    """Refuse every outbound connection and name lookup for the rest of the process."""

    def hook(event: str, args: tuple[object, ...]) -> None:
        if event in _NETWORK_EVENTS:
            raise EgressAttempted(f"network access attempted: {event} {args!r}")

    sys.addaudithook(hook)


def verify_baked_bytes(manifest_path: Path = _MANIFEST) -> int:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    root = manifest_path.parent
    checked = 0
    for baked, files in manifest["baked"].items():
        present = {
            p.relative_to(root / baked).as_posix() for p in (root / baked).rglob("*") if p.is_file()
        }
        if present != set(files):
            raise RuntimeError(f"{baked}: files differ from the manifest")
        for rel, expected in files.items():
            digest = hashlib.sha256()
            with (root / baked / rel).open("rb") as handle:
                while chunk := handle.read(1 << 20):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                raise RuntimeError(f"{baked}/{rel}: SHA-256 differs from the manifest")
            checked += 1
    return checked


def _finite(values: Sequence[float]) -> bool:
    return bool(values) and all(math.isfinite(v) for v in values)


def run(*, verify_bytes: bool) -> None:
    from helix.tools.embedder import Embedder
    from helix.tools.reranker import Reranker

    policy = model_policy.current_policy()
    if policy is None:
        raise RuntimeError("the strict model policy is not active (no image marker)")
    if verify_bytes:
        logger.info("verified %d baked files", verify_baked_bytes())
    vector = Embedder().embed_queries(["startup check"])[0]
    if len(vector) != 768 or not _finite(vector):
        raise RuntimeError(f"embedder returned an unexpected vector (dim {len(vector)})")
    ranked = Reranker().rerank("startup check", ["a passage", "another passage"], top_k=2)
    if len(ranked) != 2 or not _finite([r.score for r in ranked]):
        raise RuntimeError("reranker returned unexpected scores")
    logger.info("startup check passed: strict policy, offline loads, dim %d", len(vector))


@click.command()
@click.option("--verify-bytes", is_flag=True, help="Re-hash every baked model file.")
def main(verify_bytes: bool) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    forbid_network()
    run(verify_bytes=verify_bytes)


if __name__ == "__main__":
    main()
