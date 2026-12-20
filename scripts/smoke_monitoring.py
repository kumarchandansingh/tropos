"""Synthetic end-to-end acceptance: query actual backends before/after recreation.

No model calls, personal data or production credentials. Never delete storage here.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

OPENER = build_opener(ProxyHandler({}))


def query(port: int, path: str, params=None, *, auth=False):
    url = f"http://127.0.0.1:{port}{path}"
    if params:
        url += "?" + urlencode(params)
    headers = {"Accept": "application/json"}
    if auth:
        password = os.environ["TROPOS_GRAFANA_ADMIN_PASSWORD"]
        headers["Authorization"] = "Basic " + base64.b64encode(
            f"admin:{password}".encode()
        ).decode()
    with OPENER.open(Request(url, headers=headers), timeout=8) as response:
        body = response.read()
        if "json" in response.headers.get("Content-Type", ""):
            return json.loads(body)
        return body.decode()


def retry(label, operation, seconds=150):
    deadline = time.monotonic() + seconds
    while True:
        try:
            result = operation()
            print(f"PASS: {label}", flush=True)
            return result
        except (OSError, ValueError, KeyError, AssertionError) as exc:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{label}: {type(exc).__name__}: {exc}") from None
            time.sleep(2)


def ready():
    for port, path in (
        (9090, "/-/ready"), (3100, "/ready"), (3200, "/ready"), (3000, "/api/health")
    ):
        retry(f"ready: {port}", lambda: query(port, path))
    def collector_ready():
        with socket.create_connection(("127.0.0.1", 4318), timeout=2):
            pass
    retry("collector ready", collector_ready)


def emit(marker: Path):
    from opentelemetry.trace import get_current_span
    from tropos.core.adapters.observability.runtime import RuntimeTelemetry
    from tropos.core.application.observability.trace import InMemoryTraceSink, RuntimeTrace, TraceSpan
    from tropos.core.application.ports.llm import LLMInvocationMetadata

    class SyntheticFailure(Exception):
        pass

    ready()
    start = time.time() - 2
    ids = {}
    with RuntimeTelemetry(environ={"TROPOS_OTEL_OTLP_BASE_URL": "http://127.0.0.1:4318"}) as telemetry:
        sink = telemetry.trace_sink(InMemoryTraceSink())
        for index in range(3):
            audit_id = "trace_" + uuid4().hex
            failed = index == 2
            try:
                with telemetry.span("resolve.request"):
                    otel_id = f"{get_current_span().get_span_context().trace_id:032x}"
                    if index == 0:
                        ids = {"trace_id": otel_id, "audit_id": audit_id}
                    try:
                        with telemetry.span("model.generation"):
                            if failed:
                                telemetry.record_usage("generation", None)
                                raise SyntheticFailure()
                            telemetry.record_usage("generation", LLMInvocationMetadata(
                                provider_id="synthetic", connection_id="synthetic", deployment_id="synthetic",
                                model_identifier="synthetic", prompt_version="synthetic", latency_ms=1.0,
                                input_tokens=10, output_tokens=4,
                            ))
                    finally:
                        sink.write(RuntimeTrace(
                            trace_id=audit_id, request_id="synthetic",
                            outcome="RUNTIME_FAILED" if failed else "ANSWERED",
                            spans=(TraceSpan("resolve.request", "ERROR" if failed else "OK", {}),),
                        ))
            except SyntheticFailure:
                if not failed:
                    raise
            assert telemetry.flush(), "SDK flush failed"
            time.sleep(3)
    marker.write_text(json.dumps({"start": start, "end": time.time(), **ids}), encoding="utf-8")
    print("Emitted two successful and one failed synthetic Resolve operation", flush=True)


def verify(marker: Path):
    data = json.loads(marker.read_text(encoding="utf-8"))
    ready()
    checks = {
        'sum(tropos_operation_total{operation="resolve.request",status="ok"})': 2,
        'sum(tropos_operation_total{operation="resolve.request",status="error"})': 1,
        'sum(tropos_operation_duration_milliseconds_count{operation="resolve.request"})': 3,
        r'sum(tropos_operation_duration_milliseconds_bucket{operation="resolve.request",le=~"5000(\\.0)?"})': 3,
        'sum(tropos_resolve_outcomes_total{outcome="ANSWERED"})': 2,
        'sum(tropos_resolve_outcomes_total{outcome="RUNTIME_FAILED"})': 1,
        'sum(tropos_model_tokens_total)': 28,
        'sum(tropos_model_usage_reports_total{availability="known"})': 4,
        'sum(tropos_model_usage_reports_total{availability="unknown"})': 2,
    }
    def metrics():
        for expression, expected in checks.items():
            result = query(9090, "/api/v1/query", {"query": expression, "time": data["end"]})
            rows = result["data"]["result"]
            assert len(rows) == 1 and float(rows[0]["value"][1]) == expected, f"{expression}: {rows}"
        result = query(9090, "/api/v1/query_range", {
            "query": 'tropos_operation_total{operation="resolve.request",status="ok"}',
            "start": data["start"], "end": data["end"], "step": 1,
        })
        values = {float(pair[1]) for series in result["data"]["result"] for pair in series["values"]}
        assert {1.0, 2.0}.issubset(values), f"historical sample values: {values}"
    retry("Prometheus exact counts, histogram, token coverage and history", metrics)

    def trace():
        response = json.dumps(query(3200, "/api/traces/" + data["trace_id"]))
        assert all(value in response for value in ("resolve.request", "model.generation", data["audit_id"])), "trace not yet queryable"
    retry("Tempo trace and parent/child span evidence", trace)

    def logs():
        expression = (
            '{service_name="tropos-api"} |= "tropos.resolve.completed"'
            f' | tropos_trace_id="{data["audit_id"]}" | trace_id="{data["trace_id"]}"'
        )
        result = query(3100, "/loki/api/v1/query_range", {
            "query": expression, "start": int(data["start"] * 1e9),
            "end": int(data["end"] * 1e9), "limit": 100,
        })
        assert any(stream["values"] for stream in result["data"]["result"]), "correlated log not yet queryable"
    retry("Loki correlated outcome log", logs)

    def dashboard():
        result = query(3000, "/api/dashboards/uid/tropos-operations", auth=True)
        assert len(result["dashboard"]["panels"]) >= 10
        for uid in ("tropos-prometheus", "tropos-tempo", "tropos-loki"):
            assert query(3000, f"/api/datasources/uid/{uid}", auth=True)["uid"] == uid
        result = query(3000, "/api/datasources/proxy/uid/tropos-prometheus/api/v1/query", {
            "query": 'sum(tropos_operation_total{operation="resolve.request"})', "time": data["end"],
        }, auth=True)
        assert float(result["data"]["result"][0]["value"][1]) == 3
    retry("Grafana provisioned dashboard, sources and live data proxy", dashboard)

    def rules():
        result = query(9090, "/api/v1/rules", {"type": "alert"})
        names = {rule["name"] for group in result["data"]["groups"] for rule in group["rules"]}
        assert {"TroposResolveSuccessBelowTarget", "TroposResolveLatencyAboveTarget",
                "TroposMonitoringComponentDown"}.issubset(names)
    retry("Prometheus alert rules loaded", rules)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("emit", "verify"))
    parser.add_argument("marker", type=Path)
    args = parser.parse_args()
    (emit if args.mode == "emit" else verify)(args.marker)
