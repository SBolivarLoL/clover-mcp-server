"""Audit logging + optional OpenTelemetry tracing / latency.

Cross-cutting observability, kept deliberately dependency-light:

- **Audit** — every mutating (write) HTTP call emits one structured JSON line to
  stderr: method, path, status, merchant. Never bodies or secrets. On by default;
  disable with ``CLOVER_AUDIT_LOG=false``.
- **Tracing** — ``traced()`` wraps an operation. If OpenTelemetry is installed
  AND an exporter is configured (the operator ran under `opentelemetry-instrument`
  or set a provider), it creates a real span; otherwise it's a no-op. Either way,
  with ``CLOVER_LATENCY_LOG=true`` it emits a structured latency line.

Everything goes to **stderr** — the stdio MCP transport owns stdout.
ponytail: no hard OTel dependency; spans only when the operator opts in.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

# HTTPX's INFO request messages include the full URL. Clover customer searches
# put email addresses and phone numbers in query strings. Suppress those messages
# only within our request context, preserving unrelated HTTPX callers' logs.
_clover_request = ContextVar("clover_request", default=False)


def _outside_clover_request(_record: logging.LogRecord) -> bool:
    return not _clover_request.get()


logging.getLogger("httpx").addFilter(_outside_clover_request)


def _import_otel_trace() -> Any:
    """Return the opentelemetry trace API if installed, else None."""
    try:
        from opentelemetry import trace
    except Exception:  # pragma: no cover - OTel not installed
        return None
    return trace


# Resolved once at import. If absent, get_tracer() below is never called and
# tracing degrades to (optional) latency lines only.
_OTEL_TRACE: Any = _import_otel_trace()


def _truthy(name: str, default: str) -> bool:
    value = os.getenv(name, default).strip().lower()
    if value in ("0", "false", "no", "off"):
        return False
    return value in ("1", "true", "yes", "on") or default == "true"


def audit_enabled() -> bool:
    return _truthy("CLOVER_AUDIT_LOG", "true")


def latency_enabled() -> bool:
    return _truthy("CLOVER_LATENCY_LOG", "false")


def _emit(record: dict[str, Any]) -> None:
    """Write one structured JSON line to stderr, stamped with UTC wall-clock time.

    `ts` leads every record so an audit trail answers "when" without depending on
    the log collector's ingest time (which can lag or reorder).
    """
    line = {"ts": datetime.now(UTC).isoformat(), **record}
    print(json.dumps(line, default=str, separators=(",", ":")), file=sys.stderr)


def audit(event: str, **fields: Any) -> None:
    """Emit a structured audit record (stderr). Pass only non-sensitive fields —
    never tokens, request bodies, PII, or card data."""
    if audit_enabled():
        _emit({"audit": event, **fields})


def note(event: str, **fields: Any) -> None:
    """Emit a structured operational note to stderr (unconditional).

    For events an operator should always see regardless of audit/latency toggles —
    e.g. a pagination safety cap firing. Same rules: non-sensitive fields only."""
    with suppress(Exception):
        _emit({"note": event, **fields})


def _tracer() -> Any:
    if _OTEL_TRACE is None:
        return None
    return _OTEL_TRACE.get_tracer("clover-mcp")


@asynccontextmanager
async def traced(name: str, **attrs: Any) -> AsyncIterator[Any]:
    """Time an operation, optionally as an OTel span.

    Always measures wall-clock; emits a latency line when CLOVER_LATENCY_LOG is
    on; creates a real span when OTel is configured (no-op otherwise). Records the
    exception type on the latency line if the body raises, then re-raises.
    """
    start = time.perf_counter()
    cleanup = ExitStack()
    span = None
    error: str | None = None
    with suppress(Exception):
        tracer = _tracer()
        if tracer is not None:
            span = cleanup.enter_context(tracer.start_as_current_span(name))
            for key, value in attrs.items():
                span.set_attribute(str(key), value)

    marker = _clover_request.set(True)
    try:
        yield span
    except BaseException as exc:
        error = type(exc).__name__
        raise
    finally:
        _clover_request.reset(marker)
        # Exporter failures and a closed stderr stream cannot change whether a
        # mutation succeeded. Do not pass the request exception to external code.
        with suppress(Exception):
            cleanup.close()
        with suppress(Exception):
            if latency_enabled():
                duration_ms = round((time.perf_counter() - start) * 1000, 2)
                line: dict[str, Any] = {"latency_ms": duration_ms, "op": name, **attrs}
                if error:
                    line["error"] = error
                _emit(line)
