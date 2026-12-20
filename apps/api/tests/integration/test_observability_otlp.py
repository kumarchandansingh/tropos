"""Real OTLP/HTTP wire acceptance. No external model or collector required."""

from __future__ import annotations

import json
import os
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any, cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from pydantic import BaseModel

from tropos.core.application.embeddings.models import EmbeddingVector, SimilarityMetric
from tropos.core.application.ports.llm import (
    LLMInvocationMetadata,
    StructuredCompletionRequest,
    StructuredCompletionResult,
    TextCompletionRequest,
    TextCompletionResult,
)
from tropos.web import build_server


class SyntheticEmbedding:
    strategy_version = "synthetic-embedding-v1"
    model_identifier = "synthetic"
    dimensions = 2
    similarity_metric = SimilarityMetric.COSINE

    def embed_documents(self, texts: tuple[str, ...]) -> tuple[EmbeddingVector, ...]:
        return tuple(EmbeddingVector((1.0, 0.0)) for _ in texts)

    def embed_query(self, text: str) -> EmbeddingVector:
        return EmbeddingVector((1.0, 0.0))


class SyntheticModel:
    """Provider-port test double; actual retrieval, judge and citation code still run."""

    def __init__(self) -> None:
        self.fail = False

    def complete_text(self, request: TextCompletionRequest) -> TextCompletionResult:
        raise AssertionError("unexpected unstructured call")

    def complete_structured[T: BaseModel](
        self, request: StructuredCompletionRequest[T]
    ) -> StructuredCompletionResult[T]:
        data: dict[str, object]
        if request.schema_name == "tropos_evidence_sufficiency":
            data = {
                "label": "SUFFICIENT",
                "failure_type": "NONE",
                "required_facts": ["rotate certificate"],
                "supported_facts": ["rotate certificate"],
                "missing_facts": [],
                "contradictions": [],
                "rationale": "synthetic support",
            }
        else:
            if self.fail:
                raise RuntimeError("PRIVATE_PROVIDER_EXCEPTION")
            data = {"answer": "Rotate the certificate.", "citations": ["E1"]}
        return StructuredCompletionResult(
            value=request.response_model.model_validate(data),
            metadata=LLMInvocationMetadata(
                provider_id="fake",
                connection_id="fake",
                deployment_id="fake",
                model_identifier="fake-model",
                prompt_version=request.prompt_version,
                latency_ms=2.0,
                input_tokens=10,
                output_tokens=4,
            ),
        )


def test_web_exports_three_real_otlp_signals_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, list[bytes]] = defaultdict(list)
    lock = Lock()
    responses = {
        "/v1/traces": ExportTraceServiceResponse().SerializeToString(),
        "/v1/metrics": ExportMetricsServiceResponse().SerializeToString(),
        "/v1/logs": ExportLogsServiceResponse().SerializeToString(),
    }

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            assert self.headers["Content-Type"] == "application/x-protobuf"
            with lock:
                captured[self.path].append(payload)
            response = responses[self.path]
            self.send_response(200)
            self.send_header("Content-Type", "application/x-protobuf")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
    receiver_thread = Thread(target=receiver.serve_forever, daemon=True)
    receiver_thread.start()
    monkeypatch.setenv("TROPOS_OTEL_OTLP_BASE_URL", f"http://127.0.0.1:{receiver.server_port}")
    monkeypatch.delenv("TROPOS_OTEL_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("TROPOS_OTEL_CONSOLE", raising=False)
    for key in tuple(os.environ):
        if key.startswith("OTEL_EXPORTER_OTLP_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_COMPRESSION", "none")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    # This environment attribute must not enter exported resource metadata.
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "tenant.id=PRIVATE_RESOURCE_ATTRIBUTE")
    monkeypatch.setattr(
        "tropos.core.retrieval_runtime._embedding_provider", lambda settings: SyntheticEmbedding()
    )
    fake = SyntheticModel()
    monkeypatch.setattr("tropos.web.build_default_groq_llm", lambda settings: fake)
    server = build_server(
        port=0, database_path=tmp_path / "db.sqlite", trace_path=tmp_path / "trace.jsonl"
    )
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def post(route: str, body: bytes, content: str) -> dict[str, Any]:
        req = Request(
            base + route,
            data=body,
            headers={
                "Content-Type": content,
                "X-Tropos-Session-Token": server.tropos_session_token,
            },
        )
        with urlopen(req, timeout=5) as response:
            return cast(dict[str, Any], json.loads(response.read()))

    def ask(tenant: str, strategy: str = "bm25") -> dict[str, Any]:
        return post(
            "/api/resolve",
            json.dumps(
                {
                    "query": "rotate certificate PRIVATE_QUERY",
                    "tenant_id": tenant,
                    "retrieval_strategy": strategy,
                }
            ).encode(),
            "application/json",
        )

    try:
        post(
            "/api/ingest?filename=secret.md&tenant=PRIVATE_TENANT",
            b"# Rotation\nRotate certificate PRIVATE_EVIDENCE PRIVATE_QUERY",
            "text/markdown",
        )
        materialized = post("/api/embeddings/materialize", b"{}", "application/json")
        assert materialized["embedded_count"] > 0
        answer = ask("PRIVATE_TENANT", "hybrid_rrf")
        assert answer["outcome"] == "ANSWERED"
        assert ask("another-tenant")["outcome"] == "RETRIEVAL_ABSTAINED"
        fake.fail = True
        with pytest.raises(HTTPError) as error:
            ask("PRIVATE_TENANT")
        assert error.value.code == 502
        with urlopen(base + "/api/metrics", timeout=5) as response:
            metrics = json.load(response)
        assert metrics["scope"] == "current_process"
        assert metrics["export_mode"] == "all_signals"
        series = metrics["series"]
        assert {
            item["labels"]["outcome"]: item["value"]
            for item in series
            if item["name"] == "tropos.resolve.outcomes"
        } == {
            "ANSWERED": 1,
            "RETRIEVAL_ABSTAINED": 1,
            "RUNTIME_FAILED": 1,
        }
        assert sum(item["value"] for item in series if item["name"] == "tropos.model.tokens") == 42
        assert (
            sum(
                item["value"]
                for item in series
                if item["name"] == "tropos.model.usage_reports"
                and item["labels"]["availability"] == "unknown"
            )
            == 2
        )
        request_counts = {
            item["labels"]["status"]: item["value"]
            for item in series
            if item["name"] == "tropos.operation.count"
            and item["labels"]["operation"] == "resolve.request"
        }
        assert request_counts == {"ok": 2, "error": 1}
        assert metrics["cost"]["status"] == "not_configured"
        assert server.telemetry.flush()
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()
        receiver.shutdown()
        receiver_thread.join(timeout=5)
        receiver.server_close()

    traces = [ExportTraceServiceRequest.FromString(payload) for payload in captured["/v1/traces"]]
    logs = [ExportLogsServiceRequest.FromString(payload) for payload in captured["/v1/logs"]]
    metric_exports = [
        ExportMetricsServiceRequest.FromString(payload) for payload in captured["/v1/metrics"]
    ]
    assert traces and logs and metric_exports
    spans = [
        span
        for batch in traces
        for resource in batch.resource_spans
        for scope in resource.scope_spans
        for span in scope.spans
    ]
    records = [
        record
        for batch in logs
        for resource in batch.resource_logs
        for scope in resource.scope_logs
        for record in scope.log_records
    ]
    metric_names = {
        metric.name
        for batch in metric_exports
        for resource in batch.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    assert {
        "tropos.operation.count",
        "tropos.operation.duration",
        "tropos.resolve.outcomes",
        "tropos.model.tokens",
        "tropos.model.usage_reports",
    } <= metric_names
    completed = [
        record for record in records if record.body.string_value == "tropos.resolve.completed"
    ]
    assert len(completed) == 3
    roots = {span.trace_id: span for span in spans if span.name == "resolve.request"}
    assert len(roots) == 3
    assert all(record.trace_id in roots for record in completed)
    assert any(record.body.string_value == "tropos.operation.failed" for record in records)
    assert any(span.name == "resolve.citation_validation" for span in spans)
    assert any(span.name == "embedding.documents" for span in spans)
    assert any(span.name == "embedding.query" for span in spans)
    assert any(
        attr.key == "tropos.usage.input_tokens" and attr.value.int_value == 10
        for span in spans
        for attr in span.attributes
    )
    assert any(span.name == "model.generation" and span.parent_span_id for span in spans)
    assert all(span.end_time_unix_nano >= span.start_time_unix_nano for span in spans)
    # Audit trace identity and OTLP trace are linked, but no customer identifiers/content escape.
    assert any(
        any(
            attr.key == "tropos.trace_id" and attr.value.string_value == answer["trace_id"]
            for attr in span.attributes
        )
        for span in roots.values()
    )
    exported = b"".join(payload for payloads in captured.values() for payload in payloads)
    for marker in (
        b"PRIVATE_QUERY",
        b"PRIVATE_EVIDENCE",
        b"PRIVATE_TENANT",
        b"PRIVATE_PROVIDER_EXCEPTION",
        b"PRIVATE_RESOURCE_ATTRIBUTE",
        b"secret.md",
    ):
        assert marker not in exported
