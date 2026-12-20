# OBS-103B — local operational monitoring

## Scope and decision

OBS-103A instruments the running application. OBS-103B adds an optional, queryable, persistent single-host monitoring profile without changing the application domain or requiring workstation acceptance. The profile is implemented on the stacked delivery branch; successful CI, merge and physical workstation acceptance are distinct gates. This is not a hosted production monitoring service.

| Option | Benefit | Trade-off |
| --- | --- | --- |
| Collector debug exporter only | Minimal, verifies receipt | No historical queries, dashboards, storage or SLO rules |
| Local Prometheus + Tempo + Loki + Grafana (selected) | Separate fit-for-purpose stores, open query interfaces, reproducible profile | Five long-lived services; host RAM/disk requirements and maintenance |
| Hosted managed backend or Splunk | Centralized operations and possible enterprise notification/access integrations | Account, network, billing and security decisions not yet made |

The optional local profile is reversible: OTLP remains the portable interface. Revisit storage, sizing, retention, security, notification routing and backend selection once representative workloads and workstation capacity are measured. No paid service or production vendor is selected.

## End-to-end architecture

```mermaid
flowchart LR
  UI[UI / CLI] --> R[Resolve orchestration]
  R --> Q[Retrieval / embedding]
  R --> M[Sufficiency / generation providers]
  R --> C[Citation validation]
  R --> A[Local JSONL decision record]
  Q --> T[RuntimeTelemetry]
  M --> T
  C --> T
  R --> T
  A --> T
  T -->|OTLP HTTP traces metrics logs| O[OTel Collector]
  O -->|normalized cumulative metrics| P[Prometheus TSDB]
  O -->|spans| E[Tempo WAL and trace blocks]
  O -->|structured operational logs| L[Loki WAL and TSDB]
  P --> G[Grafana dashboard and Explore]
  E --> G
  L --> G
  P --> S[Recording and alert rules]
  S --> G
```

The decision record is authored in the application, not reconstructed from telemetry. Only bounded operational events are forwarded when the primary trace sink writes successfully. The full local decision record, raw prompts, evidence, answers, tenant identifiers, credentials and exception contents are not exported. An example of cross-signal correlation: the generated Tropos audit trace ID is attached to an active OpenTelemetry root span and outcome log; the native OTel trace ID links Loki to Tempo. Neither ID is a metric label.

## Code walkthrough — follow one question

A walkthrough is reading a real execution path in order, following inputs, dependencies, outputs, exceptional paths and tests. It differs from a code review (judging correctness and maintainability) and debugging (investigating a specific defect).

| Link | Implementation and responsibility |
| --- | --- |
| 1. Composition | [web.py](../../apps/api/src/tropos/web.py), `build_server`: owns the telemetry lifecycle and wires the instrumented ports. CLI uses the same telemetry boundary. |
| 2. Orchestration | [resolve_question.py](../../apps/api/src/tropos/capabilities/resolve/application/resolve_question.py), `execute`, `_operation`, `_execute_with_trace`: wraps completed request and stages in nested operation contexts, records outcome or failure. |
| 3. Provider boundaries | [providers.py](../../apps/api/src/tropos/core/adapters/observability/providers.py), `ObservedLLM`, `ObservedEmbeddingProvider`: times actual calls and records reported input/output tokens. Missing usage is unknown, not zero. |
| 4. Telemetry adapter | [runtime.py](../../apps/api/src/tropos/core/adapters/observability/runtime.py), `RuntimeTelemetry.span`: measures monotonic elapsed milliseconds in a finally block, adds bounded status and operation labels; on exception emits a fixed error event and re-raises. `record_usage` updates coverage and known-token counters. `OperationalTraceSink.write` writes the original trace before emitting the outcome event. |
| 5. Delivery | [collector.yaml](../../infra/monitoring/collector.yaml): receives OTLP HTTP on 4318, applies memory limiter, filters non-Tropos services, normalizes metric names only on the metric pipeline, batches and routes signals to their respective stores. |
| 6. Storage | [compose.yaml](../../infra/monitoring/compose.yaml), [prometheus.yml](../../infra/monitoring/prometheus/prometheus.yml), [tempo.yaml](../../infra/monitoring/tempo.yaml), [loki.yaml](../../infra/monitoring/loki.yaml): stores data on named volumes independently of container lifetime. |
| 7. Operations | [rules.yml](../../infra/monitoring/prometheus/rules.yml), [dashboard JSON](../../infra/monitoring/grafana/dashboards/tropos-operations.json) and [datasources](../../infra/monitoring/grafana/provisioning/datasources/datasources.yml): real PromQL and LogQL, registered trace exploration and log-to-trace linkage. |
| 8. Acceptance | [rules.test.yml](../../infra/monitoring/prometheus/rules.test.yml), [smoke_monitoring.py](../../scripts/smoke_monitoring.py), [CI](../../.github/workflows/ci.yml): exercise deterministic SLO fixtures, actual synthetic OTLP transport, backend queries, dashboard provisioning and volume persistence after container recreation. |

For a slow question, first observe request latency and volume on the dashboard. Compare stage distributions (retrieval, embedding, sufficiency, generation, citation validation) and outcomes, then inspect a specific request in Tempo and correlated events in Loki. Nested timings overlap; summing all span durations overstates end-to-end latency. Logs show bounded events rather than the contents of the question.

## Metrics and operational definitions

The application exposes cumulative process metrics at `/api/metrics`; this resets with the process. The collector maps SDK instrument names to stable Prometheus names. Prometheus retains time series per service instance, so rate/increase can operate on each counter before summing; application restarts cannot be mistaken for a single continuous process. First increments before a second sample may not appear in rate calculations. Alert evidence requires observable counter history.

| Instrument | Meaning |
| --- | --- |
| `tropos_operation_total` | Completed operations by bounded operation/status |
| `tropos_operation_duration_milliseconds_bucket/count/sum` | Cumulative per-stage latency distribution |
| `tropos_resolve_outcomes_total` | Persisted decision outcome counts |
| `tropos_model_tokens_total` | Provider-reported known tokens, by role and direction |
| `tropos_model_usage_reports_total` | Known vs unknown usage report coverage |

Service-level indicator (SLI) is the measured behavior. Service-level objective (SLO) is a chosen goal; service-level agreement (SLA) is a commitment, generally contractual. The following thresholds are **provisional engineering hypotheses**, not measured production baselines or commitments.

| SLI | Provisional SLO | Alert eligibility |
| --- | --- | --- |
| Successful completed Resolve operations / all completed Resolve operations | 99% over rolling 5 minutes | At least 20 observed completions and below threshold for 2 minutes |
| Completed Resolve operations within 5,000 ms / all histogram observations | 95% over rolling 5 minutes | At least 20 observed completions and below threshold for 2 minutes |
| Monitoring component scrape availability | Up | Failed scrape for 1 minute |

Prometheus recording rules compute the ratios from counter increases and exact histogram bucket counts, not averages of percentiles. No data or zero completions yields no ratio, never a false 100%. Low-volume traffic suppresses request alerts. A safe retrieval/evidence abstention is a technical success if the operation completed normally, not proof of answer quality. Bootstrap and pre-orchestration HTTP failures are outside this SLI. An independent application heartbeat/synthetic availability check and output-quality evaluation remain separate work. Rules are visible in Prometheus and dashboard; external paging/notification delivery is not implemented.

## Durability, security and acceptance bounds

- Prometheus: 7-day time retention and 512 MB TSDB retention setting (not an absolute disk quota). Tempo and Loki: 168-hour configured retention; actual deletion happens through compaction and is not proven by short-running CI. Check disk space; no guaranteed disk cap for trace/log volumes.
- Named volumes keep acknowledged backend data after graceful Compose down/up, provided volumes are not removed. Trace/log stores configure WAL and graceful shutdown. Collector queues are memory-only; abrupt process/host failure and network failures can lose in-flight telemetry. This is not an exactly-once or HA system.
- Local-only published ports, admin password required, anonymous Grafana disabled. Direct backend APIs are unauthenticated on loopback. No internet exposure, TLS, multi-tenancy or production retention compliance promised. The service-name filter is not authentication or a generic redaction mechanism; Tropos emits an allowlisted payload.
- CI smoke exercises the real images, sends three synthetic requests (two successful, one failed), verifies exact counts, known/unknown token reports, historical samples, trace spans, correlated logs, registered dashboard and rule loading, then recreates containers and queries the **same** data without sending another request. The alert rules have fixtures for healthy, failure, low-traffic, idle, monitoring failure. Real-provider, browser UX, resource sizing, alert delivery and seven-day age-out are not covered by this test.
- The profile is optional; PLAT-100 physical workstation acceptance remains a dependency for real workstation use, not for independent code/CI validation.

See [local runbook](../delivery/LOCAL_DEPLOYMENT.md) for commands.
