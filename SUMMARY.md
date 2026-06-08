# Flow Summary

```
PagerDuty Alert (OOMKilled / CrashLoopBackOff)
               ↓
     InputGuard — schema + PII + jailbreak check
               ↓ PASS
     LangGraph Agent (Claude claude-sonnet-4-6)
               ↓ first tool call
     search_past_incidents → Pinecone hybrid search → Cohere rerank → top-5 chunks
               ↓ parallel tool calls
     kubernetes-mcp-server  →  get_pod_status / describe_pod / get_pod_logs
     gcp-monitoring-mcp     →  memory timeseries / OOM event history / JVM heap
     gcp-trace-mcp          →  traces at OOM time / trace detail
     gcp-logging-mcp        →  structured logs / GC logs
               ↓ all results back to agent
     Claude synthesises RCA (root_cause, confidence, evidence, fix)
               ↓
     OutputGuard — schema + confidence ≥ 0.5 + no destructive commands
               ↓ PASS
     pagerduty-mcp-server   →  post_rca_to_incident
               ↓ if novel pattern
     github-mcp-server      →  create_runbook_issue
               ↓
     Incident Resolved (or L2 Escalation if any guard fails)
```

## How the pieces connect

| From | To | How |
|---|---|---|
| PagerDuty webhook | `oomkilled_rca_agent.py` | HTTP POST to ClusterIP service port 8080 |
| Agent | `oomkilled_rca_skills.yaml` | Skills file loaded at startup — tool descriptions + system prompt |
| Agent | `ToolNode` | LangGraph routes `tool_calls` on AIMessage → ToolNode automatically |
| `ToolNode` | MCP servers | HTTP POST to `http://<server>.aiops.svc.cluster.local:8080/mcp` (see `k8s/configmaps/mcp-endpoints.yaml`) |
| `ToolNode` | Pinecone | `rag/retrieval/retriever.py` — hybrid search then Cohere rerank |
| Pinecone index | Nightly CronJob | `rag/ingestion/ingest_runbooks.py` re-indexes runbooks + PagerDuty history |
| RAGAS eval | Baseline scores | `rag/evaluation/ragas_eval.py` compares vs `eval_dataset.yaml` — exits 1 on regression |
| All secrets | K8s Secrets | External Secrets Operator pulls from GCP Secret Manager (`k8s/secrets/`) |
| GCP auth | Workload Identity | K8s SA annotated with GCP SA email → GKE metadata server issues tokens |
