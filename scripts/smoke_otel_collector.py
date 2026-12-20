"""Emit synthetic three-signal telemetry to the loopback Collector.

The companion CI job verifies receipt in Collector logs; SDK flush alone is
not proof of delivery. No model calls or application data are used.
"""

from __future__ import annotations

import socket
import time

from tropos.core.adapters.observability.runtime import RuntimeTelemetry
from tropos.core.application.observability.trace import InMemoryTraceSink, RuntimeTrace, TraceSpan
from tropos.core.application.ports.llm import LLMInvocationMetadata


def main() -> None:
    deadline = time.monotonic() + 30
    while True:
        try:
            with socket.create_connection(("127.0.0.1", 4318), timeout=1):
                break
        except OSError:
            if time.monotonic() >= deadline:
                raise RuntimeError("Loopback Collector did not start within 30 seconds") from None
            time.sleep(0.25)

    with RuntimeTelemetry(environ={"TROPOS_OTEL_OTLP_BASE_URL": "http://127.0.0.1:4318"}) as telemetry:
        with telemetry.span("resolve.request"):
            with telemetry.span("model.generation"):
                telemetry.record_usage("generation", LLMInvocationMetadata(
                    provider_id="synthetic", connection_id="synthetic", deployment_id="synthetic",
                    model_identifier="synthetic", prompt_version="synthetic", latency_ms=1.0,
                    input_tokens=10, output_tokens=4,
                ))
            telemetry.trace_sink(InMemoryTraceSink()).write(RuntimeTrace(
                trace_id="trace_0123456789abcdef0123456789abcdef", request_id="synthetic",
                outcome="ANSWERED", spans=(TraceSpan("resolve.request", "OK", {}),),
            ))
        if not telemetry.flush():
            raise RuntimeError("SDK flush did not complete")
    print("Synthetic telemetry emitted; confirm receipt in Collector logs.")


if __name__ == "__main__":
    main()
