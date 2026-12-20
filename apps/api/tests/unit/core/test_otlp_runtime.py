from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import pytest

from tropos.core.adapters.observability.runtime import RuntimeTelemetry
from tropos.core.application.observability.trace import InMemoryTraceSink, RuntimeTrace, TraceSpan


def test_default_is_network_off_and_local_metrics_work() -> None:
    with RuntimeTelemetry(environ={}) as telemetry:
        assert telemetry.snapshot()["export_mode"] == "off"
        assert telemetry.snapshot()["series"] == []
        with telemetry.span("resolve.request"), telemetry.span("resolve.retrieval"):
            pass
        assert telemetry.snapshot()["series"]


@pytest.mark.parametrize(
    "endpoint", ["file:///tmp/spans", "https://user:secret@example.test", "http://"]
)
def test_invalid_endpoint_rejected(endpoint: str) -> None:
    with pytest.raises(ValueError, match="HTTP"):
        RuntimeTelemetry(environ={"TROPOS_OTEL_OTLP_BASE_URL": endpoint})


def test_conflicting_export_configuration_rejected() -> None:
    with pytest.raises(ValueError, match="either"):
        RuntimeTelemetry(
            environ={
                "TROPOS_OTEL_OTLP_BASE_URL": "http://127.0.0.1:4318",
                "TROPOS_OTEL_OTLP_ENDPOINT": "http://127.0.0.1:4318/v1/traces",
            }
        )


def test_concurrent_metric_updates_and_restart_reset() -> None:
    def work(telemetry: RuntimeTelemetry) -> None:
        with telemetry.span("resolve.request"):
            pass

    with RuntimeTelemetry(environ={}) as telemetry:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(work, [telemetry] * 64))
        series = cast(list[dict[str, object]], telemetry.snapshot()["series"])
        count = next(item for item in series if item["name"] == "tropos.operation.count")
        duration = next(item for item in series if item["name"] == "tropos.operation.duration")
        assert count["value"] == duration["count"] == 64
        assert sum(cast(list[int], duration["buckets"])) == 64
        assert cast(float, duration["min"]) >= 0
    telemetry.close()  # idempotent
    with RuntimeTelemetry(environ={}) as next_process:
        assert next_process.snapshot()["series"] == []


def test_trace_sink_outcomes_and_no_tenant_metric_labels() -> None:
    with RuntimeTelemetry(environ={}) as telemetry:
        primary = InMemoryTraceSink()
        sink = telemetry.trace_sink(primary)
        trace = RuntimeTrace(
            "trace_demo",
            "private-request",
            "RETRIEVAL_ABSTAINED",
            (TraceSpan("resolve.request", "OK", {"tenant_id": "private-tenant"}),),
        )
        sink.write(trace)
        assert primary.traces == [trace]
        serialized = str(telemetry.snapshot())
        assert "private-" not in serialized
        assert "RETRIEVAL_ABSTAINED" in serialized


def test_shared_local_trace_sink_preserves_concurrent_records(tmp_path: Path) -> None:
    from tropos.core.application.observability.trace import JsonlTraceSink

    path = tmp_path / "traces.jsonl"
    sink = JsonlTraceSink(path)

    def write(index: int) -> None:
        sink.write(
            RuntimeTrace(
                f"trace_{index}",
                f"request_{index}",
                "ANSWERED",
                (TraceSpan("resolve.request", "OK", {"payload": ("x" * 8000,)}),),
            )
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(64)))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(rows) == 64
    assert {row["trace_id"] for row in rows} == {f"trace_{i}" for i in range(64)}
