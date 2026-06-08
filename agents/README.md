# agents/

LangGraph StateGraph that orchestrates the full OOMKilled RCA investigation.
Claude is the reasoning engine — it decides which tools to call, in what order,
and when it has enough evidence to write the RCA.

---

## Agent Architecture

```
handle_pagerduty_webhook()
        │
        ├── InputGuard.validate(alert)          ← schema + PII check
        ├── ConversationGuard.check_input(title) ← NeMo jailbreak check
        │
        ▼
  build_graph(checkpointer=MemorySaver)
        │
  ┌─────▼──────────────────────────────────────────────────────────────┐
  │  StateGraph(RCAState)                                              │
  │                                                                    │
  │  RCAState:                                                         │
  │    messages:    Annotated[list, add_messages]  ← append-only      │
  │    incident_id: str                                                │
  │    alert:       dict                                               │
  │    rca_result:  dict                                               │
  │                                                                    │
  │   START                                                            │
  │     │                                                              │
  │     ▼                                                              │
  │  ┌──────────────────────────────────────────────────┐             │
  │  │  AGENT NODE  (agent_node)                        │◄──────┐    │
  │  │                                                  │        │    │
  │  │  ChatAnthropic(claude-sonnet-4-6).bind_tools(16) │        │    │
  │  │  Input:  all messages in state + SystemMessage   │        │    │
  │  │  Output: AIMessage                               │        │    │
  │  │    • with tool_calls  → tools node               │        │    │
  │  │    • without          → END                      │        │    │
  │  └──────────────────────┬───────────────────────────┘        │    │
  │                         │  tools_condition (built-in edge)   │    │
  │               ┌─────────┴──────────┐                        │    │
  │          tool_calls            no tool_calls                │    │
  │               │                    │                        │    │
  │               ▼                    ▼                        │    │
  │  ┌─────────────────────┐         END                        │    │
  │  │  TOOLS NODE         │                                    │    │
  │  │  (ToolNode)         │────────────────────────────────────┘    │
  │  │                     │  appends ToolMessage to state           │
  │  │  Executes all tool  │                                         │
  │  │  calls in parallel  │                                         │
  │  └─────────────────────┘                                         │
  └────────────────────────────────────────────────────────────────────┘
        │
        ▼
  OutputGuard.validate(rca_text)   ← schema + confidence + no destructive cmds
        │
  PASS ─────► pagerduty post_rca_to_incident
  FAIL ─────► L2 Escalation
```

---

## Tool Inventory (16 tools)

```
Category          Tool                          MCP Server
─────────────────────────────────────────────────────────────────
RAG               search_past_incidents          Pinecone + Cohere

Kubernetes        get_pod_status                 kubernetes-mcp-server
                  describe_pod                   kubernetes-mcp-server
                  get_pod_logs                   kubernetes-mcp-server
                  get_deployment_history         kubernetes-mcp-server
                  get_resource_limits            kubernetes-mcp-server
                  get_node_pressure              kubernetes-mcp-server

Cloud Monitoring  get_memory_usage_timeseries    gcp-monitoring-mcp-server
                  get_oom_event_history          gcp-monitoring-mcp-server
                  get_node_memory_saturation     gcp-monitoring-mcp-server
                  get_jvm_heap_metrics           gcp-monitoring-mcp-server

Cloud Trace       get_traces_at_oom_time         gcp-trace-mcp-server
                  get_trace_detail               gcp-trace-mcp-server

Cloud Logging     get_structured_logs            gcp-logging-mcp-server
                  get_gc_logs                    gcp-logging-mcp-server

PagerDuty         get_incident_details           pagerduty-mcp-server
                  get_recent_incidents           pagerduty-mcp-server
                  post_rca_to_incident           pagerduty-mcp-server
                  resolve_or_escalate_incident   pagerduty-mcp-server

GitHub            create_runbook_issue           github-mcp-server
```

---

## State Management

```
MemorySaver checkpointer — keyed by thread_id = incident_id
  • Each PagerDuty incident gets isolated state
  • Parallel incidents never share message history
  • If Cloud Run times out mid-investigation, resume from last checkpoint

Production upgrade path:
  MemorySaver (in-process)  ──►  PostgresSaver (Cloud SQL)
  Single pod                      Multi-pod, cross-restart persistence
```

---

## Files

| File | Purpose |
|---|---|
| `oomkilled_rca_agent.py` | LangGraph graph definition, tool loading, webhook handler, guardrail integration |
