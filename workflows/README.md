# workflows/

Declarative workflow definition for the OOMKilled RCA agent.
This is a reference document — the LangGraph agent in `agents/` is the runtime.
Use this for onboarding, runbook reviews, and incident post-mortems.

---

## 5-Phase Workflow Architecture

```
TRIGGER
  PagerDuty webhook: title matches /OOMKilled|CrashLoopBackOff|exit code 137/
  Services in scope: cart, product, checkout, inventory, search
        │
        ▼
┌───────────────────────────────────────────────────────────────┐
│  PHASE 1 — TRIAGE  (parallel, max 30s)                        │
│                                                               │
│  ┌────────────────────┐  ┌────────────────────────────────┐  │
│  │ get_pod_status     │  │ get_incident_details            │  │
│  │ → identify which   │  │ → read existing PD notes        │  │
│  │   pods are OOM     │  │   (don't re-investigate)        │  │
│  └────────────────────┘  └────────────────────────────────┘  │
│  ┌────────────────────────────────────────────────────────┐   │
│  │ get_recent_incidents                                    │   │
│  │ → > 3 OOMs in 30 days = systemic, not one-off          │   │
│  └────────────────────────────────────────────────────────┘   │
└───────────────────────────────┬───────────────────────────────┘
                                │
                                ▼
┌───────────────────────────────────────────────────────────────┐
│  PHASE 2 — DEEP DIAGNOSIS  (sequential, max 60s)              │
│                                                               │
│  describe_pod ──────────► exit code 137 confirmed?            │
│  get_pod_logs ──────────► OOMError / GC overhead in logs?     │
│  get_deployment_history ► deploy < 2h ago? → is_regression    │
│  get_memory_timeseries ─► gradual climb (leak) vs spike?      │
│  get_node_pressure ─────► node MemoryPressure = True?         │
│  get_oom_event_history ─► restart count trend (7d)            │
└───────────────────────────────┬───────────────────────────────┘
                                │
                                ▼ (if memory spike detected)
┌───────────────────────────────────────────────────────────────┐
│  PHASE 3 — TRACE CORRELATION  (parallel, max 45s)             │
│                                                               │
│  ┌──────────────────────┐  ┌──────────────────────────────┐  │
│  │ get_traces_at_oom    │  │ get_structured_logs           │  │
│  │ → which request      │  │ → trace_id links log → trace  │  │
│  │   caused the spike?  │  │ → OOMError stack traces       │  │
│  └──────────────────────┘  └──────────────────────────────┘  │
│  ┌──────────────────────────────────────────────────────────┐ │
│  │ get_jvm_heap_metrics (Java only)                          │ │
│  │ → heap / metaspace / off-heap breakdown                   │ │
│  └──────────────────────────────────────────────────────────┘ │
└───────────────────────────────┬───────────────────────────────┘
                                │
                                ▼
┌───────────────────────────────────────────────────────────────┐
│  PHASE 4 — RCA SYNTHESIS  (Claude reasoning, no tools)        │
│                                                               │
│  Decision tree:                                               │
│  deploy < 2h?     YES → regression, recommend rollback        │
│  node pressure?   YES → node saturation, cordon + drain       │
│  gradual climb?   YES → memory leak, heap dump + patch        │
│  spike near limit?YES → limit too low, increase + VPA         │
│  trace anomaly?   YES → specific request pattern, optimise    │
│  metaspace?       YES → classloader leak, MaxMetaspaceSize    │
│                                                               │
│  Output JSON: root_cause, confidence, evidence[],             │
│               immediate_fix, permanent_fix,                   │
│               is_recurring, is_regression                     │
└───────────────────────────────┬───────────────────────────────┘
                                │
                                ▼
┌───────────────────────────────────────────────────────────────┐
│  PHASE 5 — INCIDENT CLOSE                                     │
│                                                               │
│  post_rca_to_incident ─────────────────────────► PagerDuty   │
│  create_runbook_issue (if novel, confidence > 0.8) ► GitHub  │
│  resolve_or_escalate:                                         │
│    confidence > 0.8 → resolve                                 │
│    confidence ≤ 0.8 → escalate L2                             │
└───────────────────────────────────────────────────────────────┘
```
