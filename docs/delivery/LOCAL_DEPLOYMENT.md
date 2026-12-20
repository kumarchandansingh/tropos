# Reproducible local deployment

This runbook implements the local environment in the [environment strategy](ENVIRONMENT_STRATEGY.md). It uses the locked Python package, a foreground loopback HTTP server, SQLite (canonical data and derived indexes), and a JSONL trace sink. No hosted database, container runtime, external model credential, or telemetry collector is required for the local ingestion/retrieval baseline.

## Start on Windows

Prerequisites: a checkout of the intended commit, PowerShell, and uv. Run from the repository root:

```powershell
cd apps/api
uv python install 3.14.7
cd ../..
.\scripts\start-local.ps1
```

Open http://127.0.0.1:8000. The launcher resolves paths relative to the checkout and installs the locked runtime without dev dependencies. It preserves data in `apps/api/.tropos/tropos.db` and `apps/api/.tropos/traces.jsonl`, including on subsequent starts. To isolate a test or avoid an occupied port:

```powershell
.\scripts\start-local.ps1 -Port 8001 -DataDirectory "$HOME/tropos-test"
```

If script execution is restricted, use the direct commands below rather than weakening the machine policy.

## Direct commands (Windows or Linux)

From the repository root:

```bash
cd apps/api
uv python install 3.14.7
uv run --locked --no-dev --no-editable tropos web --host 127.0.0.1 --port 8000 --database .tropos/tropos.db --trace-file .tropos/traces.jsonl
```

When using a root `.env` file, insert `--env-file ../../.env` before `tropos` in the command. The launcher does this automatically if the file exists. Do not commit secrets. The service binds only to loopback and rejects unexpected Host, Origin, and mutation session headers; it is not an authenticated multi-user service.

## Optional model configuration

The local server, ingestion, and BM25 do not require a model connection. To enable the existing model-dependent UI operations:

1. In the repository root, copy `.env.example` to `.env` if one does not already exist. Preserve any existing configuration.
2. For semantic retrieval, install/start Ollama and run `ollama pull nomic-embed-text`. The example selects this embedding provider, model, and 768 dimensions. Keep the local Ollama server running. A different embedding identity requires regenerating its derived index.
3. For Resolve generation through the supported Groq runtime, supply a valid local `TROPOS_GROQ_API_KEY` in `.env`; do not print or commit it.
4. From `apps/api`, run `uv run --locked --no-dev --env-file ../../.env tropos models test` to test the configured Groq LLM connection. This makes a synthetic provider call. Use only synthetic test data. Upload a synthetic Markdown document in the UI, build the semantic index, and exercise Resolve using lexical, dense or hybrid retrieval as appropriate.

Configuration flags are not proof that a model is reachable. Model connectivity, model availability, and quality remain separate checks.

## Acceptance and troubleshooting

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
Invoke-RestMethod http://127.0.0.1:8000/api/ready
Invoke-RestMethod http://127.0.0.1:8000/api/runtime-diagnostics
```

| Check | Expected |
| --- | --- |
| Liveness: `GET /api/health` | HTTP 200, `alive`; the process is responding |
| Readiness: `GET /api/ready` | HTTP 200, `ready`; canonical store, FTS5 query, trace path and supported config pass local checks |
| Missing/unreadable local dependency | Startup fails or readiness returns HTTP 503 |
| Provider connectivity | `not_checked` in health/readiness; separately run model test |
| UI / security | UI loads on loopback; requests with missing or stale mutation tokens fail |
| Persistence | Stop and restart, re-upload the same synthetic document; the existing knowledge/run is replayed |

Readiness probes check local read access and filesystem writability indicators, not a write transaction or an external provider call. If the port is occupied, choose another port rather than terminating an unknown process. If startup fails, inspect the terminal, configuration and configured data directory; do not delete the database as a troubleshooting step.

Stop with Ctrl+C. Wait for the server to exit before backing up the data directory (copy the entire directory, including any SQLite journal/WAL files). Keep configuration/secrets in a separate protected backup. Restore a backup only while the service is stopped. For rollback, check out the previous known-good commit and its lockfile; preserve the data backup and confirm schema compatibility before reopening it. This baseline adds no new application data migration.

## Automated acceptance

The `local-deployment-smoke` CI matrix builds the wheel and installs it with locked runtime dependencies only, on Windows and Ubuntu. The smoke script starts it in an isolated temporary directory on an ephemeral port, verifies HTTP liveness/readiness and local request security, ingests a synthetic source, stops and starts the server using the same database, verifies replay and token rotation, and checks tenant-scoped persisted BM25 retrieval. It never uses a real personal corpus or sends a model request.

For a dev checkout (not an installed-wheel test):

```bash
cd apps/api
uv run --locked python ../../scripts/smoke_local_deployment.py
```

A passing smoke establishes the local runtime and its persistence boundary, not hosted deployment, model output quality, enterprise authentication, or end-to-end observability. Workstation acceptance additionally requires the operator to run the launcher and any relevant optional provider checks on their own machine.

## Operational telemetry acceptance (OBS-103A)

The optional three-signal OpenTelemetry runtime is independently tested without
workstation access. The default deployment still starts without a Collector:
the current process metrics are available through `GET /api/metrics` and the
Observability UI; historical decision traces remain in the local JSONL file.

When Docker is available, the existing loopback Collector can receive all three
signals. The [runtime observability runbook](../architecture/RUNTIME_OBSERVABILITY.md)
describes `TROPOS_OTEL_OTLP_BASE_URL`, signal contracts and local verification
commands. Network export is off unless explicitly configured.

The CI acceptance chain now also requires:

- the real OTLP wire integration test within the API-quality job;
- both installed-wheel deployment smoke jobs with the locked OTLP dependency;
- the separate `otlp-collector-smoke` Ubuntu job, starting the pinned Collector,
  emitting synthetic signals, verifying trace/metric/log receipt, and stopping
  the container even if the gate fails.

No actual laptop, model API credential, personal corpus, hosted observability
backend or cloud infrastructure is required for these checks. They do not close
PLAT-100 workstation acceptance or validate live provider connectivity.

## Optional durable operations monitoring (OBS-103B)

Requires Docker Compose; independent of the application DB and real model credentials. Stop the earlier debug-only Collector if running (same port 4318):

```powershell
docker compose -f infra/observability/compose.yaml down
# PowerShell 7: choose a strong local-only password, never commit it.
$env:TROPOS_GRAFANA_ADMIN_PASSWORD = Read-Host -MaskInput "Grafana admin password"
docker compose -f infra/monitoring/compose.yaml up -d
docker compose -f infra/monitoring/compose.yaml ps
```

On Bash set the variable privately using `read -rsp "Grafana password: " TROPOS_GRAFANA_ADMIN_PASSWORD; export TROPOS_GRAFANA_ADMIN_PASSWORD`. Grafana initializes the admin password on first startup; subsequent Compose launches do not reset an existing Grafana database password.

Configure `TROPOS_OTEL_OTLP_BASE_URL=http://127.0.0.1:4318` in the Tropos local environment and restart the app. Do not set the legacy traces-only endpoint simultaneously. Open http://127.0.0.1:3000, sign in as admin, then open Tropos / Runtime operations. Prometheus at http://127.0.0.1:9090/alerts exposes alert state. Explore traces and correlated logs via Grafana. No live request means no live request metrics; allow multiple export intervals before interpreting rolling rate data.

```powershell
docker compose -f infra/monitoring/compose.yaml down
```

This preserves named volumes; **do not add -v unless you intentionally want to delete all monitoring data**. The new CI job `monitoring-backend-smoke` validates real synthetic transport, SLO rule fixtures and re-querying preserved signals after container recreation. Physical workstation acceptance and representative load/resource sizing remain pending; the application can run with monitoring disabled. See [monitoring architecture and code walkthrough](../architecture/OBSERVABILITY_MONITORING.md).
