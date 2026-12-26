"""Describe a checkpoint directory, or the golden schema, in one comparable shape.

``describe_dir`` reads a real trainer output; ``describe_schema`` renders
``model_policy.GOLDEN_CHECKPOINT_SCHEMA``. CI requires the two to be equal, so the strict schema
is exactly what the trainer writes, and drift in either fails the build.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

_TYPE_NAMES = {
    dict: "object",
    list: "array",
    str: "string",
    int: "int",
    float: "float",
    bool: "bool",
    type(None): "null",
}


def _kind(path: Path) -> str:
    if path.suffix == ".json":
        return "json"
    if path.suffix == ".safetensors":
        return "safetensors"
    return "text"


def describe_dir(root: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for path in sorted(p for p in root.rglob("*") if not p.is_dir()):
        rel = path.relative_to(root).as_posix()
        kind = _kind(path)
        entry: dict[str, Any] = {"kind": kind}
        if kind == "json":
            doc = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(doc, dict):
                entry["keys"] = {k: _TYPE_NAMES[type(v)] for k, v in sorted(doc.items())}
            else:
                entry["top"] = _TYPE_NAMES[type(doc)]
                entry["items"] = doc
        out[rel] = entry
    return out


def sizes(root: Path) -> dict[str, Any]:
    info: dict[str, Any] = {}
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        info[rel] = {"bytes": path.stat().st_size}
        if path.suffix == ".safetensors":
            with path.open("rb") as handle:
                (n,) = struct.unpack("<Q", handle.read(8))
                header = json.loads(handle.read(n))
            meta = header.pop("__metadata__", {})
            info[rel].update(
                tensors=len(header),
                dtypes=sorted({t["dtype"] for t in header.values()}),
                metadata=meta,
                prefixes=sorted({k.split(".")[0] for k in header}),
            )
    return info


def describe_schema(schema: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for rel, spec in sorted(schema.files.items()):
        entry: dict[str, Any] = {"kind": spec.kind}
        if spec.kind == "json" and spec.equals_json is not None:
            doc = json.loads(spec.equals_json)
            if isinstance(doc, dict):
                entry["keys"] = {k: _TYPE_NAMES[type(v)] for k, v in sorted(doc.items())}
            else:
                entry["top"] = _TYPE_NAMES[type(doc)]
                entry["items"] = doc
        elif spec.kind == "json":
            keys = {**(spec.optional_keys or {}), **spec.keys}
            entry["keys"] = {k: _TYPE_NAMES[t] for k, t in sorted(keys.items())}
        out[rel] = entry
    return out
