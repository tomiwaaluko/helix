"""gRPC bearer-token and TLS channel construction for the remote worker."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import grpc
import pytest

from helix.runtime.remote_engine import _build_channel
from helix.v1 import orchestrator_pb2, orchestrator_pb2_grpc


class _Recorder(orchestrator_pb2_grpc.OrchestratorServicer):
    def __init__(self) -> None:
        self.authorization: dict[str, list[str]] = {}

    def _record(self, method: str, context: Any) -> None:
        self.authorization[method] = [
            value for key, value in context.invocation_metadata() if key == "authorization"
        ]

    async def RegisterWorker(self, request: Any, context: Any) -> Any:  # noqa: N802
        self._record("unary", context)
        return orchestrator_pb2.RegisterWorkerResponse(worker_id="w-1")

    async def Heartbeat(self, request_iterator: Any, context: Any) -> AsyncIterator[Any]:  # noqa: N802
        self._record("stream", context)
        async for _ in request_iterator:
            yield orchestrator_pb2.HeartbeatResponse()


async def _requests() -> AsyncIterator[Any]:
    yield orchestrator_pb2.HeartbeatRequest(worker_id="w-1")


@pytest.mark.parametrize(("token", "expected"), [("tok", ["Bearer tok"]), (None, []), ("", [])])
async def test_token_is_sent_on_unary_and_stream_calls(
    token: str | None, expected: list[str]
) -> None:
    servicer = _Recorder()
    server = grpc.aio.server()
    orchestrator_pb2_grpc.add_OrchestratorServicer_to_server(servicer, server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with _build_channel(f"grpc://127.0.0.1:{port}", token, None) as channel:
            stub = orchestrator_pb2_grpc.OrchestratorStub(channel)
            response = await stub.RegisterWorker(orchestrator_pb2.RegisterWorkerRequest())
            beats = [beat async for beat in stub.Heartbeat(_requests(), timeout=10)]
    finally:
        await server.stop(None)

    assert response.worker_id == "w-1"
    assert len(beats) == 1
    assert servicer.authorization == {"unary": expected, "stream": expected}


@pytest.mark.parametrize("url", ["grpc://localhost:50051", "localhost:50051", "grpc://[::1]:50051"])
async def test_loopback_needs_no_token(url: str) -> None:
    await _build_channel(url, None, None).close()


@pytest.mark.parametrize(
    "url", ["grpc://orchestrator:50051", "grpcs://10.0.0.5:50051", "grpc://localhost.evil:50051"]
)
def test_non_loopback_requires_token(url: str) -> None:
    with pytest.raises(ValueError, match="HELIX_GRPC_TOKEN is required"):
        _build_channel(url, None, None)


def test_ca_file_requires_grpcs() -> None:
    with pytest.raises(ValueError, match="requires a grpcs://"):
        _build_channel("grpc://localhost:50051", "tok", "ca.pem")


async def test_grpcs_with_ca_file_builds_secure_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(b"ca-bytes")
    seen: dict[str, object] = {}
    real = grpc.ssl_channel_credentials

    def credentials(root_certificates: bytes | None = None) -> grpc.ChannelCredentials:
        seen["roots"] = root_certificates
        return real(root_certificates=root_certificates)

    monkeypatch.setattr(grpc, "ssl_channel_credentials", credentials)

    await _build_channel("grpcs://orchestrator:50051", "tok", str(ca_file)).close()

    assert seen == {"roots": b"ca-bytes"}
