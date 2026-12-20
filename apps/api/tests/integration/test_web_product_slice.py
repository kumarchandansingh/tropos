from __future__ import annotations

import json
from pathlib import Path
from threading import Thread
from typing import cast
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tropos.core.adapters.retrieval.sqlite_fts import SQLiteFtsKnowledgeRetriever
from tropos.core.application.retrieval.models import (
    KnowledgeSearchRequest,
    RetrievalAccessContext,
)
from tropos.web import TroposThreadingHTTPServer, build_server


def _start_server(tmp_path: Path) -> tuple[TroposThreadingHTTPServer, str, Thread]:
    server = build_server(
        host="127.0.0.1",
        port=0,
        database_path=tmp_path / "tropos.db",
        trace_path=tmp_path / "traces.jsonl",
    )
    host, port = cast(tuple[str, int], server.server_address)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{host}:{port}", thread


def _security_headers(
    server: TroposThreadingHTTPServer,
    *,
    content_type: str,
    origin: str | None = None,
) -> dict[str, str]:
    token = server.tropos_session_token
    headers = {
        "Content-Type": content_type,
        "X-Tropos-Session-Token": token,
    }
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _read_json(request: Request) -> tuple[int, dict[str, object]]:
    with urlopen(request, timeout=3) as response:
        parsed = json.loads(response.read())
        assert isinstance(parsed, dict)
        return response.status, cast(dict[str, object], parsed)


def test_web_shell_exposes_sources_resolve_and_observability(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        with urlopen(base + "/", timeout=3) as response:
            html = response.read().decode()
        assert response.status == 200
        assert "Sources & Ingestion" in html
        assert ">Resolve<" in html
        assert ">Observability<" in html
        assert "Runtime diagnostics" in html
        assert "Build semantic index" in html
        assert 'value="dense_exact"' in html
        assert 'value="hybrid_rrf"' in html
        assert "Already ingested. Existing knowledge version retained" in html
        assert "__TROPOS_SESSION_TOKEN__" not in html
        assert server.tropos_session_token in html
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_ingest_creates_searchable_governed_knowledge(tmp_path: Path) -> None:
    database = tmp_path / "tropos.db"
    server = build_server(
        host="127.0.0.1",
        port=0,
        database_path=database,
        trace_path=tmp_path / "traces.jsonl",
    )
    host, port = cast(tuple[str, int], server.server_address)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        request = Request(
            f"http://{host}:{port}/api/ingest?filename=runbook.md&tenant=tenant-a",
            data=b"# Rotation\n\nRestart the edge service after certificate rotation.",
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )
        status, payload = _read_json(request)

        assert status == 200
        assert payload["status"] == "available"
        assert payload["outcome"] == "VERSION_CREATED"
        chunks_written = payload["chunks_written"]
        assert isinstance(chunks_written, int)
        assert chunks_written > 0

        results = SQLiteFtsKnowledgeRetriever(database).search(
            KnowledgeSearchRequest(
                query="certificate rotation",
                access=RetrievalAccessContext(tenant_id="tenant-a"),
            )
        )
        assert results
        assert results[0].chunk.source_record_id == "runbook.md"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_ingest_rejects_unsafe_or_unsupported_filename(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/ingest?filename=secret.exe",
            data=b"not allowed",
            method="POST",
            headers=_security_headers(server, content_type="application/octet-stream"),
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            assert exc.code == 422
        else:
            raise AssertionError("unsupported file must be rejected")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_trace_detail_reads_exact_trace(tmp_path: Path) -> None:
    trace_path = tmp_path / "traces.jsonl"
    trace_path.write_text(
        json.dumps(
            {
                "trace_id": "trace_demo",
                "request_id": "request_demo",
                "outcome": "ANSWERED",
                "spans": [
                    {
                        "name": "resolve.retrieval",
                        "status": "OK",
                        "attributes": {"result_count": 1},
                    }
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    server = build_server(
        host="127.0.0.1",
        port=0,
        database_path=tmp_path / "tropos.db",
        trace_path=trace_path,
    )
    host, port = cast(tuple[str, int], server.server_address)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://{host}:{port}/api/traces/trace_demo", timeout=3) as response:
            parsed = json.loads(response.read())

        assert response.status == 200
        assert isinstance(parsed, dict)
        payload = cast(dict[str, object], parsed)
        assert payload["outcome"] == "ANSWERED"
        spans = payload["spans"]
        assert isinstance(spans, list)
        assert spans
        first = spans[0]
        assert isinstance(first, dict)
        assert first["name"] == "resolve.retrieval"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_reupload_identical_content_returns_explicit_replay(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    body = b"# Rotation\n\nRestart the edge service after certificate rotation."
    try:
        first = Request(
            base + "/api/ingest?filename=runbook.md&tenant=local",
            data=body,
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )
        second = Request(
            base + "/api/ingest?filename=runbook.md&tenant=local",
            data=body,
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )

        _, first_payload = _read_json(first)
        _, second_payload = _read_json(second)

        assert first_payload["outcome"] == "VERSION_CREATED"
        assert first_payload["replayed"] is False
        assert second_payload["outcome"] == "VERSION_CREATED"
        assert second_payload["replayed"] is True
        assert second_payload["status"] == "available"
        assert second_payload["run_id"] == first_payload["run_id"]
        assert second_payload["chunks_written"] == first_payload["chunks_written"]
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_errors_have_structured_operation_envelope(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/ingest?filename=secret.exe",
            data=b"not allowed",
            method="POST",
            headers=_security_headers(server, content_type="application/octet-stream"),
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 422
            assert payload["error"]["code"] == "INGESTION_FAILED"
            assert payload["error"]["stage"] == "ingestion"
            assert payload["error"]["retryable"] is False
        else:
            raise AssertionError("unsupported file must be rejected")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_observability_lists_recent_traces_and_summary(tmp_path: Path) -> None:
    trace_path = tmp_path / "traces.jsonl"
    trace_path.write_text(
        json.dumps(
            {
                "trace_id": "trace_demo",
                "request_id": "request_demo",
                "recorded_at": "2026-10-12T03:00:00+00:00",
                "outcome": "ANSWERED",
                "spans": [
                    {
                        "name": "resolve.retrieval",
                        "status": "OK",
                        "attributes": {
                            "strategy_version": "sqlite-fts5-bm25-v1",
                            "result_count": 1,
                        },
                    },
                    {
                        "name": "resolve.retrieval_gate",
                        "status": "OK",
                        "attributes": {"reason": "passed"},
                    },
                    {
                        "name": "resolve.sufficiency",
                        "status": "OK",
                        "attributes": {
                            "label": "SUFFICIENT",
                            "validation_status": "UNVALIDATED",
                            "model": "test-model",
                            "latency_ms": 100.0,
                            "input_tokens": 20,
                            "output_tokens": 5,
                        },
                    },
                    {
                        "name": "resolve.generation",
                        "status": "OK",
                        "attributes": {
                            "model": "test-model",
                            "latency_ms": 200.0,
                            "input_tokens": 30,
                            "output_tokens": 10,
                        },
                    },
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    server = build_server(
        host="127.0.0.1",
        port=0,
        database_path=tmp_path / "tropos.db",
        trace_path=trace_path,
    )
    host, port = cast(tuple[str, int], server.server_address)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urlopen(f"http://{host}:{port}/api/observability", timeout=3) as response:
            parsed = json.loads(response.read())

        assert response.status == 200
        assert parsed["summary"]["trace_count"] == 1
        assert parsed["summary"]["answered"] == 1
        assert parsed["summary"]["input_tokens"] == 50
        assert parsed["summary"]["output_tokens"] == 15
        assert parsed["summary"]["average_model_latency_ms"] == 300.0
        assert parsed["summary"]["cost"] is None
        assert parsed["traces"][0]["retrieval_strategy"] == "sqlite-fts5-bm25-v1"
        assert parsed["traces"][0]["sufficiency"] == "SUFFICIENT"
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_runtime_diagnostics_identify_loaded_processing_and_storage(tmp_path: Path) -> None:
    database = tmp_path / "tropos.db"
    server = build_server(
        host="127.0.0.1",
        port=0,
        database_path=database,
        trace_path=tmp_path / "traces.jsonl",
    )
    host, port = cast(tuple[str, int], server.server_address)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ingest = Request(
            f"http://{host}:{port}/api/ingest?filename=runbook.md&tenant=local",
            data=b"# Rotation\n\nRestart the edge service after certificate rotation.",
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )
        _read_json(ingest)

        with urlopen(f"http://{host}:{port}/api/runtime-diagnostics", timeout=3) as response:
            parsed = json.loads(response.read())

        assert response.status == 200
        assert parsed["ingestion"]["parser_strategy"] == (
            "deterministic-parser-v2-embedded-html-data"
        )
        assert parsed["ingestion"]["processing_version"] == (
            "ingestion-pipeline-v2-embedded-html-data"
        )
        assert parsed["ingestion"]["chunking_strategy"] == "structural-character-v1"
        assert parsed["ingestion"]["chunk_max_characters"] == 1200
        assert parsed["retrieval"]["default_strategy"] == "bm25"
        assert parsed["retrieval"]["bm25_strategy"] == "sqlite-fts5-bm25-v1"
        assert parsed["retrieval"]["available_strategies"] == [
            "bm25",
            "dense_exact",
            "hybrid_rrf",
        ]
        assert parsed["retrieval"]["embedding_configured"] is False
        assert parsed["storage"]["embedding_count"] == 0
        assert parsed["storage"]["missing_embedding_count"] >= 1
        assert parsed["storage"]["name"] == database.name
        assert parsed["storage"]["knowledge_count"] == 1
        assert parsed["storage"]["current_chunk_count"] >= 1
        assert parsed["model"]["provider"]
        assert parsed["model"]["model"]
        serialized = json.dumps(parsed).casefold()
        assert "api_key" not in serialized
        assert "authorization" not in serialized
        assert str(tmp_path).casefold() not in serialized
        assert "repository_root" not in serialized
        assert "executable" not in serialized
        assert "working_directory" not in serialized
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_dense_resolve_fails_closed_when_embedding_runtime_is_unconfigured(
    tmp_path: Path,
) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        ingest = Request(
            base + "/api/ingest?filename=runbook.md&tenant=local",
            data=b"# Rotation\n\nRestart after certificate rotation.",
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )
        _read_json(ingest)

        request = Request(
            base + "/api/resolve",
            data=json.dumps(
                {
                    "query": "What should I do after rotation?",
                    "retrieval_strategy": "dense_exact",
                }
            ).encode(),
            method="POST",
            headers=_security_headers(server, content_type="application/json"),
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 502
            assert payload["error"]["code"] == "RUNTIME_DEPENDENCY_FAILED"
            assert payload["error"]["stage"] == "resolve"
            assert "TROPOS_OPENAI_API_KEY" in payload["error"]["message"]
        else:
            raise AssertionError("dense retrieval must fail closed without embedding credential")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_embedding_materialization_endpoint_fails_closed_without_secret(
    tmp_path: Path,
) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        ingest = Request(
            base + "/api/ingest?filename=runbook.md&tenant=local",
            data=b"# Rotation\n\nRestart after certificate rotation.",
            method="POST",
            headers=_security_headers(server, content_type="text/markdown"),
        )
        _read_json(ingest)

        request = Request(
            base + "/api/embeddings/materialize",
            data=b"{}",
            method="POST",
            headers=_security_headers(server, content_type="application/json"),
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 502
            assert payload["error"]["code"] == "EMBEDDING_RUNTIME_FAILED"
            assert payload["error"]["stage"] == "embeddings"
            assert "TROPOS_OPENAI_API_KEY" in payload["error"]["message"]
        else:
            raise AssertionError("embedding materialization must require a credential")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_local_web_rejects_foreign_host_before_returning_diagnostics(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/runtime-diagnostics",
            headers={"Host": "evil.example:8000"},
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 421
            assert payload["error"]["code"] == "INVALID_HOST"
        else:
            raise AssertionError("foreign Host must be rejected")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_local_web_rejects_cross_site_ingest_before_tenant_processing(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/ingest?filename=attack.md&tenant=victim&group=admins",
            data=b"# attacker controlled",
            method="POST",
            headers={
                **_security_headers(server, content_type="text/plain"),
                "Origin": "https://evil.example",
            },
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 403
            assert payload["error"]["code"] == "INVALID_ORIGIN"
        else:
            raise AssertionError("cross-site ingest must be rejected")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_local_web_rejects_post_without_session_token(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/resolve",
            data=b'{"query":"hello"}',
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 403
            assert payload["error"]["code"] == "INVALID_SESSION_TOKEN"
        else:
            raise AssertionError("POST without session token must be rejected")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_local_web_rejects_text_plain_for_json_endpoint(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        request = Request(
            base + "/api/resolve",
            data=b'{"query":"hello"}',
            method="POST",
            headers=_security_headers(server, content_type="text/plain"),
        )
        try:
            urlopen(request, timeout=3)
        except HTTPError as exc:
            payload = json.loads(exc.read())
            assert exc.code == 415
            assert payload["error"]["code"] == "INVALID_CONTENT_TYPE"
        else:
            raise AssertionError("JSON endpoint must reject text/plain")
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_local_web_rejects_non_loopback_bind(tmp_path: Path) -> None:
    try:
        build_server(
            host="0.0.0.0",
            port=0,
            database_path=tmp_path / "tropos.db",
            trace_path=tmp_path / "traces.jsonl",
        )
    except ValueError as exc:
        assert "only binds" in str(exc)
    else:
        raise AssertionError("non-loopback bind must be rejected")


def test_web_local_readiness_detects_missing_trace_without_model_calls(tmp_path: Path) -> None:
    server, base, thread = _start_server(tmp_path)
    try:
        status, health = _read_json(Request(base + "/api/health"))
        assert status == 200
        assert health["status"] == "alive"
        status, ready = _read_json(Request(base + "/api/ready"))
        assert status == 200
        assert ready["status"] == "ready"
        assert ready["provider_connectivity"] == "not_checked"
        (tmp_path / "traces.jsonl").unlink()
        try:
            urlopen(base + "/api/ready", timeout=3)
        except HTTPError as exc:
            assert exc.code == 503
            payload = json.loads(exc.read())
            assert payload["checks"]["trace_sink"] is False
        else:
            raise AssertionError("missing trace sink must report not ready")
        status, _ = _read_json(Request(base + "/api/health"))
        assert status == 200
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_web_startup_rejects_same_database_and_trace_path(tmp_path: Path) -> None:
    path = tmp_path / "tropos.db"
    try:
        build_server(port=0, database_path=path, trace_path=path)
    except ValueError as exc:
        assert "different paths" in str(exc)
    else:
        raise AssertionError("database and trace paths must not overlap")


def test_web_can_inspect_old_trace_beyond_recent_summary_limit(tmp_path: Path) -> None:
    path = tmp_path / "traces.jsonl"
    path.write_text(
        "".join(
            json.dumps({"trace_id": f"trace_{i}", "outcome": "ANSWERED", "spans": []}) + "\n"
            for i in range(205)
        ),
        encoding="utf-8",
    )
    server, base, thread = _start_server(tmp_path)
    try:
        _, data = _read_json(Request(base + "/api/traces/trace_0"))
        assert data["trace_id"] == "trace_0"
        _, recent = _read_json(Request(base + "/api/observability"))
        assert len(cast(list[object], recent["traces"])) == 200
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
