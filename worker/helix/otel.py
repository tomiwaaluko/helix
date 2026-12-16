"""OTel span export integration for the Helix worker.

When configure_otel() is called with a non-empty endpoint, spans emitted via
OtelSpanExporter are forwarded to cmd/collector via OTLP/gRPC in addition to
the existing JSONL path.  When configure_otel() receives None or an empty
string, the module is a no-op: all classes and functions are importable but
produce no output.

Usage::

    # at worker startup (RemoteEngine.__init__ or __main__):
    from helix.otel import configure_otel
    configure_otel(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))

    # around a unit of work; spans opened inside nest under it:
    from helix.otel import OtelSpanExporter
    with OtelSpanExporter("deep_research", {"run_id": run_id}, trace_id=envelope.trace_id):
        result = await workflow(...)
"""

from __future__ import annotations

__all__ = ["OtelSpanExporter", "configure_otel"]

import atexit
import logging
import random
import re
import threading
from types import TracebackType
from typing import Any

_log = logging.getLogger(__name__)

_TRACE_ID_RE = re.compile(r"[0-9a-f]{32}")
# Exit waits this long for the last span batch (the SDK hook retries a down collector ~30 s).
_EXIT_FLUSH_SECONDS = 3.0

# Set to True once configure_otel() wires up a real provider.
_configured: bool = False


def is_configured() -> bool:
    """Return True after configure_otel() has been called with a live endpoint."""
    return _configured


def configure_otel(endpoint: str | None) -> None:
    """Wire up the global OTel TracerProvider.

    No-op when *endpoint* is falsy or when already configured.
    Catches ImportError gracefully so the worker starts even when the
    optional opentelemetry packages are not installed.
    """
    global _configured

    if not endpoint or _configured:
        return

    try:
        from opentelemetry import trace as otel_trace  # type: ignore[import-untyped]
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (  # type: ignore[import-untyped]
            OTLPSpanExporter,
        )
        from opentelemetry.sdk.resources import Resource  # type: ignore[import-untyped]
        from opentelemetry.sdk.trace import TracerProvider  # type: ignore[import-untyped]
        from opentelemetry.sdk.trace.export import (
            BatchSpanProcessor,  # type: ignore[import-untyped]
        )

        resource = Resource.create({"service.name": "helix-worker"})
        exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
        provider = TracerProvider(resource=resource, shutdown_on_exit=False)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        otel_trace.set_tracer_provider(provider)
        atexit.register(_shutdown_bounded, provider)
        _configured = True
        _log.info("OTel configured endpoint=%s", endpoint)
    except ImportError:
        _log.warning(
            "opentelemetry packages not installed — OTel export disabled. "
            "Install opentelemetry-sdk and opentelemetry-exporter-otlp-proto-grpc."
        )


def _shutdown_bounded(provider: Any, timeout_s: float = _EXIT_FLUSH_SECONDS) -> None:
    """Flush pending spans at exit, giving up after *timeout_s* (the thread is a daemon)."""
    flusher = threading.Thread(target=provider.shutdown, name="otel-exit-flush", daemon=True)
    flusher.start()
    flusher.join(timeout_s)


def _remote_parent(trace_id: str) -> Any:
    """An OTel context whose remote parent carries *trace_id*, or None unless it is W3C hex.

    The orchestrator mints the run's trace_id; a parent span id is invented because
    no upstream span exists, so the dashboard shows the workflow span as the root.
    """
    if not _TRACE_ID_RE.fullmatch(trace_id) or int(trace_id, 16) == 0:
        if trace_id:  # the trace endpoint will not find this task's spans
            _log.warning("trace_id %r is not W3C hex; task spans start a new trace", trace_id)
        return None
    from opentelemetry import trace as otel_trace  # type: ignore[import-untyped]

    parent = otel_trace.SpanContext(
        trace_id=int(trace_id, 16),
        span_id=random.getrandbits(64) or 1,
        is_remote=True,
        trace_flags=otel_trace.TraceFlags(otel_trace.TraceFlags.SAMPLED),
    )
    return otel_trace.set_span_in_context(otel_trace.NonRecordingSpan(parent))


class OtelSpanExporter:
    """Context manager that records one span via the OTel SDK when configured.

    The span is the current span while the block runs, so spans opened inside it
    (including in ``asyncio.gather`` children, which copy the context) become its
    children. With a 32-hex *trace_id* the span joins that trace as its root.

    When the module has not been configured (configure_otel() was not called
    with an endpoint), this class is a silent no-op: entering and exiting the
    context manager do nothing.
    """

    def __init__(
        self,
        name: str,
        attributes: dict[str, str] | None = None,
        *,
        trace_id: str = "",
    ) -> None:
        self._name = name
        self._attributes: dict[str, str] = attributes or {}
        self._trace_id = trace_id
        self._span: Any = None
        self._token: Any = None

    @property
    def span_id(self) -> str:
        """The recorded span's 16-hex id, or "" when nothing is recorded."""
        return (
            format(self._span.get_span_context().span_id, "016x") if self._span is not None else ""
        )

    def __enter__(self) -> OtelSpanExporter:
        if not _configured:
            return self
        try:
            from opentelemetry import context as otel_context  # type: ignore[import-untyped]
            from opentelemetry import trace as otel_trace  # type: ignore[import-untyped]

            tracer = otel_trace.get_tracer("helix.worker")
            self._span = tracer.start_span(
                self._name, context=_remote_parent(self._trace_id), attributes=self._attributes
            )
            self._token = otel_context.attach(otel_trace.set_span_in_context(self._span))
        except Exception:
            self._span = None
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._span is None:
            return
        try:
            from opentelemetry import context as otel_context  # type: ignore[import-untyped]
            from opentelemetry import trace as otel_trace  # type: ignore[import-untyped]

            if self._token is not None:
                otel_context.detach(self._token)
            if exc_type is not None:
                self._span.set_status(otel_trace.Status(otel_trace.StatusCode.ERROR, str(exc_val)))
            else:
                self._span.set_status(otel_trace.Status(otel_trace.StatusCode.OK))
            self._span.end()
        except Exception:
            pass
