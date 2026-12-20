# Runtime observability: OpenTelemetry bridge (OBS-101A)

## Scope and intent

Tropos retains the application-owned `RuntimeTrace` and its stages as the canonical
record of Resolve decisions. `JsonlTraceSink` remains the default local sink.
`CompositeTraceSink` can route the same record to multiple consumers, including
`OpenTelemetryTraceSink` in the infrastructure adapters layer.

```text
ResolveQuestion -> RuntimeTrace -> TraceSink
                                     |-- JsonlTraceSink
                                     \-- OpenTelemetryTraceSink -> OTel SDK/backend
```

The OpenTelemetry adapter does not need to be imported into domain or Resolve
application code. Composition roots choose the sinks. OBS-101A introduces the
adapter and its mapping tests but **does not enable OTel export by default**.
The local web UI and CLI continue to use JSONL.

## Retrospective-span limitation

OBS-101A maps a completed `RuntimeTrace` into a root
`tropos.resolve` span and children corresponding to recorded Resolve stages.
The root carries `tropos.mapping_mode=retrospective`, the original
`tropos.trace_id`, and `tropos.outcome`.

An OTel span emitted this way measures export time, **not** the original
retrieval/generation duration. The existing `latency_ms` attributes preserve
the runtime's measured per-stage elapsed time. Original OTel timing, nesting
during execution, and context propagation are deferred to OBS-101B.

## Data governance

The adapter uses an explicit operational-attribute allowlist. Unknown
attributes are omitted rather than automatically forwarded. Exported
attributes can include retrieval strategy, result count, model identifier,
prompt version, token counts, failure classifications and measured latency.

Raw query, evidence body, generated answer, tenant identifiers, request IDs,
evidence-set IDs and chunk IDs are **not** exported by this adapter.
OTel `tropos.trace_id` is a generated correlation identifier, not a tenant
or user-provided value. New attributes require explicit review before
expanding the allowlist.

## Acceptance criteria

1. Parent and child span names preserve Tropos runtime stage semantics.
2. Operational attributes preserve their typed values.
3. Error status is mapped to OTel ERROR, without emitting raw exception messages.
4. Governed identifiers and content are excluded by default.
5. JSONL behavior remains unchanged.
6. Application/domain code has no OTel SDK dependency.
7. Tests run using an in-memory OTel exporter, without an external service.

## Follow-up work

OBS-101B will instrument operations while they execute and capture real span
timing and parent/child context. Collector, OTLP backend configuration,
production sampling/retention, dashboards and LangSmith integrations are out
of scope for OBS-101A.


## OBS-101B: live request instrumentation

The `LiveSpanRecorder` application port exposes a context manager for measured
execution operations. Resolve creates `resolve.request` as the parent operation
and live child spans for `resolve.retrieval`, `resolve.sufficiency`, and
`resolve.generation` when those operations run. In an early-abstention path
there are no sufficiency or generation spans. The previous `RuntimeTrace`
and local JSONL sink remain unchanged.

The `OpenTelemetryLiveSpanRecorder` infrastructure adapter creates nested
OTel spans using `start_as_current_span`; span duration represents actual
wall-clock execution. Its attribute policy deliberately exports only
`tropos.mapping_mode=live` and the exception type for error cases. It does
not record exception messages, queries, evidence, answers, or customer IDs.

For a local opt-in console demonstration, set `TROPOS_OTEL_CONSOLE=1` before
starting `tropos web` or `tropos ask`. The default is off, with no external
export configured. OBS-101A's retrospective sink is still available as a
separate adapter but is not enabled alongside live instrumentation, to avoid
duplicating the same Resolve request as two trace trees.

Future work includes instrumenting evidence/citation sub-stages and attaching
governed safe attributes to live spans, followed by an OTLP exporter/backend.

The console exporter is intended only for local development and should remain opt-in.


## OBS-103A: process-owned operational signals

This slice builds on OBS-101A/B and the OBS-102A OTLP trace exporter.
It requires the PLAT-100 locked-package baseline, not acceptance of a physical
workstation. It does not replace the canonical local JSONL decision audit.

```mermaid
flowchart TD
    W[Web server or CLI invocation] --> R[RuntimeTelemetry — one owned SDK set]
    W --> A[Resolve / ingest / materialize]
    A --> S[Live operation contexts]
    A --> P[Observed LLM and embedding ports]
    A --> T[RuntimeTrace]
    T --> J[JSONL trace sink]
    J --> O[Outcome event]
    S --> R
    P --> R
    O --> R
    R --> M[In-memory SDK metric reader]
    M --> API[GET /api/metrics — local operational UI]
    R --> E[Opt-in OTLP HTTP exporters]
    E --> C[Loopback Collector: traces, metrics, logs]
    C --> D[Debug exporter — delivery smoke]
```

The HTTP server constructs a single provider set, shared by concurrent requests;
CLI commands own a set for their invocation. Shutdown closes providers and drains
batch processors. The ordinary local runtime works without network export. The
exporter is a locked runtime dependency, not an optional manual pip install.
There is no global provider registration or automatic application-content
instrumentation. Resource labels are explicitly limited to service name and an
ephemeral instance ID. The local profile records all spans; production sampling
is a separate decision. Console export is opt-in and writes to stderr.

### Operation coverage and metric contracts

| Signal | Instrument | Semantics |
| --- | --- | --- |
| Counter | `tropos.operation.count` | Completed operation attempts, split by fixed operation and ok/error |
| Histogram | `tropos.operation.duration` | Wall duration in milliseconds for the same attempts, cumulative explicit buckets, count/sum/min/max |
| Counter | `tropos.resolve.outcomes` | Persisted Resolve decisions; answered, abstained or runtime-failed are distinct |
| Counter | `tropos.model.tokens` | Provider-returned known input/output tokens, by model role and direction |
| Counter | `tropos.model.usage_reports` | One availability observation per direction per attempted model call, including unknown when provider raises |
| Log | `tropos.resolve.completed` | One structured event after the local decision record is written, correlated with live root span |
| Log | `tropos.operation.failed` | Fixed message and bounded operation name; error severity, trace context |

Resolve covers request, retrieval, gate, evidence assembly, sufficiency,
generation and citation validation; web bootstrap is separately measured.
The model wrappers measure port calls for sufficiency, generation and CLI
connectivity, including failed calls, before downstream validation. The
embedding wrapper measures document batches and query calls (not token usage).
Web and CLI ingestion/materialization are measured. Nested durations overlap;
do not sum them for total latency. `resolve.request` measures Resolve execution,
not browser round-trip latency or pre-execution dependency bootstrap. No
self-reported model latency is substituted for measured stage duration.

The SDK local metric reader exposes cumulative series for the current server
process through `/api/metrics`. The existing Observability page displays operation
counts/failures, average/max duration, and token coverage. Historical JSONL
summaries separately cover the latest 200 traces. Metrics reset on restart;
the endpoint is not a historical or production SLO store. Histogram buckets
support backend percentile approximation; no exact p95 is implied by the UI.

Known token counts are never invented for failed/unreported calls; they may be
partial. The local trace's provider metadata is preserved, but operational
metrics capture usage at the provider port, including a successful completion
whose citation is subsequently rejected. Per-call provider metadata is not a
billing ledger; model-side retries, embedding tokens, cached-token prices and
configured rate cards require separate evidence. Cost is explicitly
`not_configured`, not zero.

### Security and failure semantics

Live spans carry fixed operation names, outcome, numeric token metadata,
availability flags, a generated audit trace ID and exception type only. Metrics
use bounded operation/status/role/direction/outcome labels, never request IDs,
tenants, document names or model-controlled text. Structured events carry
only bounded outcome/operation data and generated correlation IDs. Provider
exception messages are not included in span status descriptions or events.
The local JSONL audit remains more detailed; do not export the local file as logs.
Exporter failures are operational errors, not proof that a Resolve answer is
wrong. A configured endpoint is not a delivery-health assertion.

### Run and verify

With a locked checkout, start the Collector:

```shell
docker compose -f infra/observability/compose.yaml up -d
cd apps/api
uv run --locked --no-dev python ../../scripts/smoke_otel_collector.py
cd ../..
docker compose -f infra/observability/compose.yaml logs collector
```

The configured receiver listens on loopback port 4318 at the host. The smoke
emits only synthetic data. Verify the log has the span `resolve.request`,
metric `tropos.operation.count`, and event `tropos.resolve.completed`. Stop with
`docker compose -f infra/observability/compose.yaml down`.

For real local operations set `TROPOS_OTEL_OTLP_BASE_URL=http://127.0.0.1:4318`
in the ignored local environment configuration before starting the app. The
legacy `TROPOS_OTEL_OTLP_ENDPOINT` full traces URL remains supported for
trace-only export. Do not configure both. Without either, no network exporter
is created. Use TLS and protected credentials for any non-local backend.

### Acceptance and follow-up

- Local and CI tests exercise actual wire-format OTLP requests with a local
  in-process HTTP receiver and decode trace, metric and log protobufs.
- Synthetic ingestion, hybrid retrieval and model-port calls exercise the
  real application flow, with success, abstention and provider failure.
- Tests assert usage coverage, bounded labels, privacy markers absent,
  correlation, nested spans, cumulative counters and reset on restart.
- Ubuntu CI additionally launches the pinned Collector and requires all
  three signals in its logs. This is independent of workstation acceptance.

The Collector debug pipeline is a verified-receipt development path, not a
durable telemetry backend. A chosen long-term backend, Grafana/Splunk dashboards,
retention, alert policies, production SLOs, cost attribution and LangSmith
quality experiments are separate follow-up builds. Do not claim those or
workstation/provider acceptance from the synthetic tests.

## OBS-103B — persistent local backend

The optional monitoring profile adds Prometheus metrics, Tempo traces, Loki logs, Grafana provisioning, named-volume storage and provisional SLO/persistence acceptance. See [monitoring architecture and code walkthrough](OBSERVABILITY_MONITORING.md). This does not change the authoritative JSONL decision record or enable hosted monitoring, external notifications or cost calculation.
