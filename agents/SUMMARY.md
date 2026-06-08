# Agent Flow

```
PagerDuty Webhook POST /webhook
          ↓
  InputGuard + NeMo rails check
          ↓ PASS
  build_graph() — LangGraph StateGraph compiled with MemorySaver
          ↓
  graph.stream(initial HumanMessage, thread_id=incident_id)
          ↓
  AGENT NODE — Claude reads state messages + system prompt
          ↓ outputs AIMessage with tool_calls
  TOOLS NODE — ToolNode executes all tool calls in parallel
          ↓ appends ToolMessages to state
  AGENT NODE — Claude reads new tool results
          ↓ calls more tools OR outputs final RCA text
  (loops until no tool_calls in AIMessage)
          ↓
  OutputGuard validates RCA JSON
          ↓ PASS
  PagerDuty note posted / GitHub issue created
```

## How this file connects to everything else

| Connects to | Via |
|---|---|
| `skills/oomkilled_rca_skills.yaml` | Loaded at startup — tool descriptions become Claude's tool schemas, system_prompt becomes SystemMessage |
| `rag/retrieval/retriever.py` | `build_retriever_tool()` called inside `build_tools()` — adds `search_past_incidents` to tool list |
| `rag/guardrails/guardrails_config.py` | `InputGuard`, `OutputGuard`, `ConversationGuard` instantiated at module level |
| `k8s/configmaps/mcp-endpoints.yaml` | Loaded by `MCPDispatcher` — maps tool names to in-cluster HTTP URLs |
