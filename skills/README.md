# skills/

YAML skill definitions that tell Claude what tools it has and when to use them.
The description field in each skill is what Claude reads to decide whether to call
that tool — it is the most important field in the entire file.

---

## Skill → MCP Server → GKE Pod Architecture

```
oomkilled_rca_skills.yaml
        │
        ├── system_prompt ──────────────────────────────────► Claude SystemMessage
        │                                                      (prepended to every invocation)
        │
        └── skills[]
              │
              ├── name: get_pod_status
              │   server: kubernetes                ──────────► kubernetes-mcp-server pod
              │   input_schema: { namespace, ... }              :8080/mcp
              │
              ├── name: get_memory_usage_timeseries
              │   server: google-cloud-monitoring  ──────────► gcp-monitoring-mcp-server pod
              │   mql_template: |                               :8080/mcp
              │     fetch k8s_container ...
              │
              ├── name: get_traces_at_oom_time
              │   server: google-cloud-trace       ──────────► gcp-trace-mcp-server pod
              │                                                 :8080/mcp
              │
              ├── name: get_structured_logs
              │   server: google-cloud-logging     ──────────► gcp-logging-mcp-server pod
              │                                                 :8080/mcp
              │
              ├── name: post_rca_to_incident
              │   server: pagerduty               ──────────► pagerduty-mcp-server pod
              │                                                :8080/mcp
              │
              └── (loaded by build_tools() in oomkilled_rca_agent.py)
                  each skill → StructuredTool with Pydantic args_schema
```

---

## Skill Categories and Decision Logic

```
When Claude receives an OOMKilled alert, it reads all 16 skill descriptions
and builds an investigation plan. Typical call sequence:

1. search_past_incidents    ← Always first. Check if pattern is known.
        │
        ├── [known pattern] → cite past fix, post RCA, skip live investigation
        └── [novel pattern] → proceed to live investigation
                │
2. get_pod_status + get_incident_details   ← Triage (parallel)
3. describe_pod                             ← Confirm OOMKilled, get exit code 137
4. get_pod_logs (previous=true)             ← Log evidence before crash
5. get_deployment_history                   ← Was there a recent deploy?
        │
        ├── [deploy < 2h ago] → is_regression=true, recommend rollback
        └── [no recent deploy] → proceed to memory analysis
                │
6. get_memory_usage_timeseries              ← Quantify memory vs limit
7. get_node_pressure                        ← Node saturation vs container limit?
8. get_oom_event_history                    ← Recurring (>3/week) vs isolated?
9. get_traces_at_oom_time                   ← Which request caused the spike?
10. get_structured_logs                     ← Correlated logs via trace_id
11. get_jvm_heap_metrics  (Java only)       ← Heap vs metaspace vs off-heap?
        │
        └── post_rca_to_incident + resolve_or_escalate_incident
```
