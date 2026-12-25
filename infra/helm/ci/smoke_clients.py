"""Client-side checks for the helm-kind CI job (S4.2/S4.3/S4.5b).

Runs on the CI runner against port-forwarded datastores of a kind install, using the
worker's own client code (``get_redis``, ``BlobStore.from_env``, and the consumer setup of
``RemoteEngine``, followed by the pull and ack its ``run`` loop makes). Every check that a credential is *refused* is paired with one that
the right credential *works*, so a dead server cannot pass.

Environment (set by kind-smoke.sh from the release Secret):
  NATS_URL, KIND_NATS_ANON_URL    worker role URL; the same server without credentials
  REDIS_URL, KIND_REDIS_ANON_URL, KIND_REDIS_WRONG_URL
  S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY   the scoped app user, as the pods get them
  KIND_MINIO_ROOT_USER            to check that clients were not handed root
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Awaitable, Callable

import nats
import nats.js.errors
from botocore.exceptions import ClientError
from redis.exceptions import AuthenticationError, ResponseError

from helix.runtime.remote_engine import RemoteEngine
from helix.tools.blob import BlobStore
from helix.tools.redis_conn import get_redis

failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("PASS " if ok else "FAIL ") + what, flush=True)
    if not ok:
        failures.append(what)


def http_get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


async def connect_nats(url: str, error_cb: Callable[[Exception], Awaitable[None]]) -> nats.NATS:
    """Connect, riding out a port-forward restart (kind-smoke.sh): raise at once when the
    server refuses the credentials, retry any other failure for 30s."""
    deadline = time.monotonic() + 30
    while True:
        try:
            # nats-py keeps retrying a closed port despite allow_reconnect=False: bound it.
            return await asyncio.wait_for(
                nats.connect(url, error_cb=error_cb, allow_reconnect=False, connect_timeout=5), 10
            )
        except Exception as e:
            if "authorization" in str(e).lower() or time.monotonic() > deadline:
                raise
        await asyncio.sleep(1)


async def nats_checks() -> None:
    url = os.environ["NATS_URL"]
    errors: list[Exception] = []

    async def on_error(e: Exception) -> None:
        errors.append(e)

    nc = await connect_nats(url, on_error)
    js = nc.jetstream()
    # An older worker's push consumer, so the run also covers its removal on upgrade.
    legacy = await js.subscribe("helix.tasks.dispatch.deep_research", durable="worker-deep_research")
    await legacy.unsubscribe()

    for pool in ("deep_research", "finetune_job"):
        engine = RemoteEngine(orchestrator_url="unused:50051", nats_url=url, pool=pool)
        engine._js = js  # noqa: SLF001 - skips the gRPC connect, which this job does not run
        errors.clear()
        durable = await engine._ensure_consumer()  # noqa: SLF001
        sub = await js.pull_subscribe_bind(durable=durable, stream="HELIX_TASKS")
        if pool == "deep_research":
            # The orchestrator smoke test published one envelope to this pool.
            (msg,) = await sub.fetch(batch=1, timeout=10)
            check(b"kind-smoke" in msg.data, "worker pulls the orchestrator's dispatch (deep_research)")
            await msg.in_progress()
            await msg.ack()
            await asyncio.sleep(1)
            info = await js.consumer_info("HELIX_TASKS", durable)
            check(info.num_ack_pending == 0, "worker ack is accepted (no ack pending)")
        else:
            try:
                await sub.fetch(batch=1, timeout=2)
            except TimeoutError:
                pass  # nothing is queued; a refused pull also times out, hence the next check
        await asyncio.sleep(1)
        refused = [str(e) for e in errors if "permissions violation" in str(e).lower()]
        check(not refused, f"worker may create and pull {durable} {refused}")

    try:
        await js.consumer_info("HELIX_TASKS", "worker-deep_research")
    except nats.js.errors.NotFoundError:
        check(True, "worker removes the old push consumer")
    else:
        check(False, "worker removes the old push consumer")

    errors.clear()
    await nc.subscribe("helix.tasks.dispatch.deep_research")
    await nc.publish("helix.tasks.dispatch.deep_research", b"forged")
    await nc.flush()
    await asyncio.sleep(1)
    violations = [e for e in errors if "permissions violation" in str(e).lower()]
    check(len(violations) >= 2, "worker core subscribe and publish on dispatch are refused")
    await nc.close()

    try:
        anon = await connect_nats(os.environ["KIND_NATS_ANON_URL"], on_error)
    except Exception as e:  # nats-py raises the server's -ERR as a generic error
        refused = "authorization" in str(e).lower()
        check(refused, f"anonymous NATS connection refused ({type(e).__name__}: {e})")
    else:
        await anon.close()
        check(False, "anonymous NATS connection refused")


async def redis_checks() -> None:
    good = get_redis(os.environ["REDIS_URL"])
    assert good is not None
    check(await good.ping() is True, "redis PING with the chart's REDIS_URL")
    await good.set(b"helix:kind-smoke", b"1", ex=60)
    check(await good.get(b"helix:kind-smoke") == b"1", "redis SET/GET with the chart's REDIS_URL")
    await good.aclose()
    for name in ("KIND_REDIS_ANON_URL", "KIND_REDIS_WRONG_URL"):
        bad = get_redis(os.environ[name])
        assert bad is not None
        try:
            await bad.ping()
        except AuthenticationError as e:
            check(True, f"redis refuses {name} ({type(e).__name__}: {e})")
        except ResponseError as e:
            check("auth" in str(e).lower(), f"redis refuses {name} ({type(e).__name__}: {e})")
        else:
            check(False, f"redis refuses {name}")
        finally:
            await bad.aclose()


async def minio_checks() -> None:
    check(
        os.environ["S3_ACCESS_KEY"] != os.environ["KIND_MINIO_ROOT_USER"],
        "clients get the scoped MinIO user, not root",
    )
    store = BlobStore.from_env()
    assert store is not None
    await store.ensure_buckets()  # the worker's startup call: list only, buckets pre-created
    check(True, "scoped user passes the worker's ensure_buckets()")
    uri = await store.put(b"kind-smoke", f"kind-{uuid.uuid4()}")
    key = uri.removeprefix("s3://helix-blobs/")
    url = store.presign_get(uri)
    status, body = await asyncio.to_thread(http_get, url)
    check(status == 200 and body == b"kind-smoke", "scoped user put + presigned GET round trip")

    client = store._client  # noqa: SLF001 - the smoke test probes the same boto3 client
    for op, call in (
        ("create a bucket", lambda: client.create_bucket(Bucket=f"kind-{uuid.uuid4().hex[:8]}")),
        ("delete an object", lambda: client.delete_object(Bucket="helix-blobs", Key=key)),
    ):
        try:
            call()
        except ClientError as e:
            code = e.response["Error"]["Code"]
            check(code == "AccessDenied", f"scoped user cannot {op} ({code})")
        else:
            check(False, f"scoped user cannot {op}")

    anon_url = f"{os.environ['S3_ENDPOINT']}/helix-blobs/{key}"
    status, _ = await asyncio.to_thread(http_get, anon_url)
    check(status == 403, f"anonymous GET refused (HTTP {status})")


async def main() -> int:
    for name, fn in (("nats", nats_checks), ("redis", redis_checks), ("minio", minio_checks)):
        print(f"--- {name}", flush=True)
        try:
            await asyncio.wait_for(fn(), timeout=90)
        except Exception as e:  # report and keep going so one run shows every red
            check(False, f"{name} checks raised {type(e).__name__}: {e}")
    print(f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
