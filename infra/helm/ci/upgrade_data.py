"""Seed datastores before the kind upgrade test (kind-upgrade.sh) and check them after it.

``seed`` runs against the pre-hardening chart (no auth on NATS, MinIO root credentials).
``check`` reads the MinIO object back with the credentials in S3_ACCESS_KEY/S3_SECRET_KEY and
the Qdrant point. Postgres and the NATS stream are checked in the shell script.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from typing import Any

import boto3
import nats
from botocore.config import Config

QDRANT = "http://127.0.0.1:6333/collections/upgrade_marker"
BUCKET, KEY, BODY = "helix-blobs", "upgrade/marker", b"written before the upgrade"


def qdrant(method: str, path: str = "", body: dict[str, Any] | None = None) -> Any:
    request = urllib.request.Request(
        QDRANT + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["result"]


def s3(access_key: str, secret_key: str) -> Any:
    return boto3.client(
        "s3",
        endpoint_url="http://127.0.0.1:9100",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}),
    )


async def seed_nats() -> None:
    nc = await nats.connect("nats://127.0.0.1:4222")
    js = nc.jetstream()
    await js.add_stream(name="HELIX_TASKS", subjects=["helix.tasks.dispatch.*"])
    await js.publish("helix.tasks.dispatch.deep_research", b"queued before the upgrade")
    await nc.close()


def main(mode: str) -> None:
    if mode == "seed":
        asyncio.run(seed_nats())
        client = s3("helix", "helixhelix")
        client.create_bucket(Bucket=BUCKET)
        client.put_object(Bucket=BUCKET, Key=KEY, Body=BODY)
        qdrant("PUT", body={"vectors": {"size": 4, "distance": "Dot"}})
        qdrant("PUT", "/points?wait=true", {"points": [{"id": 1, "vector": [1, 0, 0, 0]}]})
        print("seeded nats, minio and qdrant")
        return

    client = s3(os.environ["S3_ACCESS_KEY"], os.environ["S3_SECRET_KEY"])
    assert client.get_object(Bucket=BUCKET, Key=KEY)["Body"].read() == BODY
    print("PASS minio object survived (read with the Secret's S3 credentials)")
    client.put_object(Bucket=BUCKET, Key="upgrade/after", Body=b"written after the upgrade")
    print("PASS minio accepts writes after the upgrade")
    assert qdrant("GET", "/points/1")["id"] == 1
    qdrant("PUT", "/points?wait=true", {"points": [{"id": 2, "vector": [0, 1, 0, 0]}]})
    print("PASS qdrant point survived and qdrant accepts writes")


if __name__ == "__main__":
    main(sys.argv[1])
