"""One data root (``HELIX_DATA_DIR``) for the worker's BM25 index, corpus, splits and models.

Split names arrive from REST, so they are names, never paths: they resolve to
``<root>/datasets/<name>.jsonl``. The orchestrator enforces the same rule (400).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

# The repo's data/ (gitignored). A non-editable install must set HELIX_DATA_DIR.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[3] / "data"

_SPLIT_NAME = re.compile(r"[a-z0-9_]+")
_log = logging.getLogger("helix.worker")


def split_name(name: str) -> str:
    """Return ``name`` if it is a valid split name; holdout is refused even when unlocked."""
    if not _SPLIT_NAME.fullmatch(name) or "holdout" in name:
        raise ValueError(
            f"invalid split {name!r}: use a dataset name matching ^[a-z0-9_]+$ "
            "(holdout splits are only read by `make eval-final`)"
        )
    return name


def require_file(path: Path, what: str, where: str) -> Path:
    """Fail readably when a data file is missing; ``where`` names the setting, not the path.

    The message becomes the task error shown by the runs API, so the host path is only logged.
    """
    if not path.is_file():
        _log.error("%s not found at %s", what, path)
        raise FileNotFoundError(f"{what} not found (expected at {where})")
    return path


@dataclass(frozen=True)
class DataPaths:
    root: Path
    bm25: Path
    corpus: Path
    models: Path

    @classmethod
    def resolve(
        cls,
        root: str | Path = DEFAULT_DATA_DIR,
        *,
        bm25: str | None = None,
        corpus: str | None = None,
        models: str | None = None,
    ) -> DataPaths:
        """Absolute paths under ``root``; an explicit path (its existing env var) wins."""
        base = Path(root).resolve()
        return cls(
            root=base,
            bm25=Path(bm25 or base / "bright_bm25_index.pkl").resolve(),
            corpus=Path(corpus or base / "corpus.jsonl").resolve(),
            models=Path(models or base / "models").resolve(),
        )

    def split(self, name: str) -> Path:
        """Validated, existing ``<root>/datasets/<name>.jsonl``."""
        path = self.root / "datasets" / f"{split_name(name)}.jsonl"
        require_file(path, f"dataset split {name!r}", f"HELIX_DATA_DIR/datasets/{name}.jsonl")
        # The name check cannot see a symlink, and load_dataset only checks the link's path.
        if "holdout" in path.resolve().name:
            raise ValueError(f"invalid split {name!r}: it links to a holdout file")
        return path
