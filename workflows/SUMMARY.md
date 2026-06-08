# Workflow Flow

```
PagerDuty Alert fires (OOMKilled / CrashLoopBackOff)
          ↓
Phase 1 — Triage (parallel, 30s)
  get_pod_status + get_incident_details + get_recent_incidents
          ↓
Phase 2 — Deep Diagnosis (sequential, 60s)
  describe_pod → get_pod_logs → get_deployment_history
  → get_memory_timeseries → get_node_pressure → get_oom_event_history
          ↓ if memory spike
Phase 3 — Trace Correlation (parallel, 45s)
  get_traces_at_oom_time + get_structured_logs + get_jvm_heap_metrics
          ↓
Phase 4 — RCA Synthesis (Claude reasoning, no tools)
  decision tree → root_cause + confidence + immediate_fix + permanent_fix
          ↓
Phase 5 — Incident Close
  post_rca_to_incident → PagerDuty note
  create_runbook_issue → GitHub (if novel pattern)
  resolve (confidence > 0.8) OR escalate L2
```

## How this file connects to everything else

| Connects to | Via |
|---|---|
| `agents/oomkilled_rca_agent.py` | This is the declarative reference — the agent implements the same phases via LangGraph tool ordering |
| `skills/oomkilled_rca_skills.yaml` | Every tool called in phases 1-3 maps to a skill defined in the YAML |
| `rag/evaluation/eval_dataset.yaml` | The phase 4 decision tree matches the ground truth logic in the golden eval cases |
