"""Credential-free smoke test of the installed Tropos local deployment."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

OPENER = build_opener(ProxyHandler({}))
DOCUMENT = b"# Deployment smoke\n\nRotate the synthetic edge certificate before restarting."
INGEST = "/api/ingest?filename=deployment-smoke.md&tenant=local"


def request(base, route, *, data=None, token=None):
    headers = {}
    if data is not None:
        headers["Content-Type"] = "text/markdown"
    if token is not None:
        headers["X-Tropos-Session-Token"] = token
    req = Request(base + route, data=data, headers=headers)
    try:
        with OPENER.open(req, timeout=5) as response:
            return response.status, response.read().decode()
    except HTTPError as exc:
        return exc.code, exc.read().decode()


def json_request(base, route, *, data=None, token=None, expected=200):
    status, body = request(base, route, data=data, token=token)
    assert status == expected, f"{route}: expected {expected}, got {status}"
    return json.loads(body)


@contextmanager
def running_server(root):
    # The smoke test neither reads local credentials nor exports telemetry.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("TROPOS_", "OTEL_"))
        and key.upper() != "PYTHONPATH"
    }
    log_path = root / "server.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable, "-m", "tropos.cli", "web",
                "--host", "127.0.0.1", "--port", "0",
                "--database", str(root / "tropos.db"),
                "--trace-file", str(root / "traces.jsonl"),
            ],
            cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                output = log_path.read_text(encoding="utf-8")
                match = re.search(r"Tropos web UI: (http://127\.0\.0\.1:\d+)", output)
                if match:
                    yield match.group(1)
                    return
                if process.poll() is not None:
                    raise RuntimeError(f"Server exited during startup ({process.returncode}):\n{output}")
                time.sleep(0.1)
            raise RuntimeError("Server did not bind within 30 seconds")
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    process.terminate()
                else:
                    process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def check_runtime(base):
    health = json_request(base, "/api/health")
    ready = json_request(base, "/api/ready")
    assert health["status"] == "alive"
    assert ready["status"] == "ready"
    assert all(ready["checks"].values())
    assert ready["provider_connectivity"] == "not_checked"
    status, html = request(base, "/")
    assert status == 200 and "Sources & Ingestion" in html
    match = re.search(r"const sessionToken='([^']+)';", html)
    assert match and match.group(1) != "__TROPOS_SESSION_TOKEN__"
    return match.group(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-wheel", action="store_true")
    args = parser.parse_args()
    if args.require_wheel:
        spec = importlib.util.find_spec("tropos")
        assert spec and spec.origin
        assert Path(spec.origin).resolve().is_relative_to(Path(sys.prefix).resolve()), (
            "Tropos must be installed in the smoke-test environment, not imported from source"
        )
        # The clean runtime must not need the development-only pytest package.
        assert importlib.util.find_spec("pytest") is None

    with TemporaryDirectory(prefix="tropos deployment ") as temporary:
        root = Path(temporary)
        with running_server(root) as base:
            token = check_runtime(base)
            json_request(base, INGEST, data=DOCUMENT, expected=403)
            first = json_request(base, INGEST, data=DOCUMENT, token=token)
            assert first["outcome"] == "VERSION_CREATED" and first["chunks_written"] > 0
            assert first["replayed"] is False
            assert (root / "traces.jsonl").is_file()
        print("PASS: startup, liveness, readiness, UI, token enforcement, ingestion")

        with running_server(root) as base:
            new_token = check_runtime(base)
            assert new_token != token
            json_request(base, INGEST, data=DOCUMENT, token=token, expected=403)
            replay = json_request(base, INGEST, data=DOCUMENT, token=new_token)
            assert replay["replayed"] is True and replay["run_id"] == first["run_id"]
            assert replay["knowledge_id"] == first["knowledge_id"]
            from tropos.core.adapters.retrieval.sqlite_fts import SQLiteFtsKnowledgeRetriever
            from tropos.core.application.retrieval.models import (
                KnowledgeSearchRequest,
                RetrievalAccessContext,
            )

            retriever = SQLiteFtsKnowledgeRetriever(root / "tropos.db")
            results = retriever.search(KnowledgeSearchRequest(
                query="edge certificate", access=RetrievalAccessContext(tenant_id="local"),
            ))
            assert results and results[0].chunk.source_record_id == "deployment-smoke.md"
            denied = retriever.search(KnowledgeSearchRequest(
                query="edge certificate", access=RetrievalAccessContext(tenant_id="other"),
            ))
            assert not denied
        print("PASS: restart, session rotation, idempotent replay, persisted BM25, tenant isolation")
    print("Local deployment smoke passed (external model connectivity not tested).")


if __name__ == "__main__":
    main()
