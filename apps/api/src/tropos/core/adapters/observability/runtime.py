"""Process-owned OpenTelemetry traces, metrics and structured events.

Network export is explicit; the local metric reader works without a collector.
Never send raw queries, evidence, answers, customer identifiers or exceptions.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from threading import Lock
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

from opentelemetry._logs import SeverityNumber
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    ConsoleLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    Histogram,
    InMemoryMetricReader,
    PeriodicExportingMetricReader,
    Sum,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import get_current_span

from tropos.core.adapters.observability.live_opentelemetry import OpenTelemetryLiveSpanRecorder
from tropos.core.application.observability.trace import RuntimeTrace, TraceSink
from tropos.core.application.ports.llm import LLMInvocationMetadata

_OPERATIONS = frozenset(
    {
        "resolve.request",
        "resolve.retrieval",
        "resolve.retrieval_gate",
        "resolve.evidence_set",
        "resolve.citation_validation",
        "cli.ingest",
        "cli.materialize",
        "resolve.sufficiency",
        "resolve.generation",
        "resolve.bootstrap",
        "model.sufficiency",
        "model.generation",
        "model.connectivity",
        "embedding.query",
        "embedding.documents",
        "web.ingest",
        "web.materialize",
    }
)
_OUTCOMES = frozenset(
    {"ANSWERED", "RETRIEVAL_ABSTAINED", "EVIDENCE_INSUFFICIENT", "RUNTIME_FAILED"}
)
_ROLES = frozenset({"sufficiency", "generation", "connectivity"})


def _endpoint(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "OTLP endpoint must be an HTTP(S) URL without credentials, query or fragment"
        )
    return value


class RuntimeTelemetry:
    """One owned SDK provider set per server/CLI process, never global registration."""

    def __init__(self, *, environ: Mapping[str, str] | None = None) -> None:
        env = os.environ if environ is None else environ
        base = env.get("TROPOS_OTEL_OTLP_BASE_URL", "").strip().rstrip("/")
        legacy = env.get("TROPOS_OTEL_OTLP_ENDPOINT", "").strip()
        console = env.get("TROPOS_OTEL_CONSOLE") == "1"
        if base and legacy:
            raise ValueError(
                "Set either TROPOS_OTEL_OTLP_BASE_URL or TROPOS_OTEL_OTLP_ENDPOINT, not both"
            )
        if base:
            _endpoint(base)
        if legacy:
            _endpoint(legacy)
        self.export_mode = "all_signals" if base else "traces_only" if legacy else "off"
        # Avoid automatically attaching arbitrary ambient resource attributes.
        resource = Resource({"service.name": "tropos-api", "service.instance.id": uuid4().hex})
        self._tracer_provider = TracerProvider(
            resource=resource, sampler=ALWAYS_ON, shutdown_on_exit=False
        )
        self._metric_reader = InMemoryMetricReader()
        readers: list[InMemoryMetricReader | PeriodicExportingMetricReader] = [self._metric_reader]
        self._logger_provider = LoggerProvider(resource=resource, shutdown_on_exit=False)
        endpoint = base + "/v1/traces" if base else legacy
        if endpoint:
            self._tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
            )
        if base:
            readers.append(
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=base + "/v1/metrics"),
                    export_interval_millis=10000,
                )
            )
            self._logger_provider.add_log_record_processor(
                BatchLogRecordProcessor(OTLPLogExporter(endpoint=base + "/v1/logs"))
            )
        if console:
            self._tracer_provider.add_span_processor(
                SimpleSpanProcessor(ConsoleSpanExporter(out=sys.stderr))
            )
            self._logger_provider.add_log_record_processor(
                SimpleLogRecordProcessor(ConsoleLogRecordExporter(out=sys.stderr))
            )
        self._meter_provider = MeterProvider(
            resource=resource, metric_readers=readers, shutdown_on_exit=False
        )
        meter = self._meter_provider.get_meter("tropos.runtime")
        self._operation_count = meter.create_counter("tropos.operation.count", unit="{operation}")
        self._operation_duration = meter.create_histogram("tropos.operation.duration", unit="ms")
        self._resolve_count = meter.create_counter("tropos.resolve.outcomes", unit="{request}")
        self._tokens = meter.create_counter("tropos.model.tokens", unit="{token}")
        self._usage = meter.create_counter("tropos.model.usage_reports", unit="{call}")
        self._logger = self._logger_provider.get_logger("tropos.runtime")
        self._spans = OpenTelemetryLiveSpanRecorder(
            self._tracer_provider.get_tracer("tropos.runtime")
        )
        self._close_lock = Lock()
        self._closed = False

    @contextmanager
    def span(self, name: str) -> Iterator[None]:
        if name not in _OPERATIONS:
            raise ValueError("Unknown telemetry operation")
        started = perf_counter()
        status = "ok"
        with self._spans.span(name):
            try:
                yield
            except Exception:
                status = "error"
                # Fixed text and bounded label only; trace context correlates the log.
                self._logger.emit(
                    severity_number=SeverityNumber.ERROR,
                    severity_text="ERROR",
                    body="tropos.operation.failed",
                    attributes={"operation": name},
                )
                raise
            finally:
                attributes = {"operation": name, "status": status}
                self._operation_count.add(1, attributes)
                self._operation_duration.record((perf_counter() - started) * 1000, attributes)

    def record_trace(self, trace: RuntimeTrace) -> None:
        outcome = trace.outcome if trace.outcome in _OUTCOMES else "UNKNOWN"
        self._resolve_count.add(1, {"outcome": outcome})
        # Generated trace ID is available locally; never export user-supplied request IDs.
        span = get_current_span()
        span.set_attribute("tropos.outcome", outcome)
        attributes = {"outcome": outcome}
        if re.fullmatch(r"trace_[0-9a-f]{32}", trace.trace_id):
            span.set_attribute("tropos.trace_id", trace.trace_id)
            attributes["tropos.trace_id"] = trace.trace_id
        self._logger.emit(
            severity_number=SeverityNumber.ERROR
            if outcome == "RUNTIME_FAILED"
            else SeverityNumber.INFO,
            severity_text="ERROR" if outcome == "RUNTIME_FAILED" else "INFO",
            body="tropos.resolve.completed",
            attributes=attributes,
        )

    def record_usage(self, role: str, metadata: LLMInvocationMetadata | None) -> None:
        if role not in _ROLES:
            raise ValueError("Unknown model role")
        span = get_current_span()
        span.set_attribute("tropos.model.role", role)
        for direction, count in (
            ("input", metadata.input_tokens if metadata else None),
            ("output", metadata.output_tokens if metadata else None),
        ):
            self._usage.add(
                1,
                {
                    "role": role,
                    "direction": direction,
                    "availability": "known" if count is not None else "unknown",
                },
            )
            span.set_attribute(f"tropos.usage.{direction}_known", count is not None)
            if count is not None:
                span.set_attribute(f"tropos.usage.{direction}_tokens", count)
                self._tokens.add(count, {"role": role, "direction": direction})

    def trace_sink(self, primary: TraceSink) -> TraceSink:
        return OperationalTraceSink(primary, self)

    def snapshot(self) -> dict[str, object]:
        """Cumulative process-only series, directly from the SDK metric reader."""
        data = self._metric_reader.get_metrics_data()
        series: list[dict[str, object]] = []
        if data is not None:
            for resource in data.resource_metrics:
                for scope in resource.scope_metrics:
                    for metric in scope.metrics:
                        if isinstance(metric.data, Sum):
                            for sum_point in metric.data.data_points:
                                series.append(
                                    {
                                        "name": metric.name,
                                        "unit": metric.unit,
                                        "labels": dict(sum_point.attributes or {}),
                                        "value": sum_point.value,
                                    }
                                )
                        elif isinstance(metric.data, Histogram):
                            for hist_point in metric.data.data_points:
                                series.append(
                                    {
                                        "name": metric.name,
                                        "unit": metric.unit,
                                        "labels": dict(hist_point.attributes or {}),
                                        "count": hist_point.count,
                                        "sum": hist_point.sum,
                                        "min": hist_point.min,
                                        "max": hist_point.max,
                                        "bounds": list(hist_point.explicit_bounds),
                                        "buckets": list(hist_point.bucket_counts),
                                    }
                                )
        return {
            "scope": "current_process",
            "temporality": "cumulative",
            "export_mode": self.export_mode,
            "series": series,
            "cost": {"status": "not_configured", "currency": None},
        }

    def flush(self) -> bool:
        # Flush all signals even if one reports failure.
        results = [
            self._tracer_provider.force_flush(),
            self._meter_provider.force_flush(),
            self._logger_provider.force_flush(),
        ]
        return all(results)

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._tracer_provider.shutdown()
            finally:
                try:
                    self._meter_provider.shutdown()
                finally:
                    self._logger_provider.shutdown()

    def __enter__(self) -> RuntimeTelemetry:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class OperationalTraceSink:
    """Keep the local decision record authoritative; observe only a persisted trace."""

    def __init__(self, primary: TraceSink, telemetry: RuntimeTelemetry) -> None:
        self._primary = primary
        self._telemetry = telemetry

    def write(self, trace: RuntimeTrace) -> None:
        self._primary.write(trace)
        self._telemetry.record_trace(trace)
