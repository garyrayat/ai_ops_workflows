# Skills Flow

```
oomkilled_rca_skills.yaml loaded by build_tools() in agent
          ↓
system_prompt → prepended as SystemMessage to every Claude invocation
          ↓
skills[] → each skill converted to StructuredTool (Pydantic args_schema)
          ↓
tools list passed to ChatAnthropic.bind_tools()
          ↓
Claude reads description field of each tool to decide when to call it
          ↓
tool call fired → ToolNode → HTTP POST to MCP server (from mcp-endpoints.yaml)
          ↓
MCP server executes (kubectl / Cloud Monitoring / Cloud Trace / PagerDuty)
          ↓
Result returned as ToolMessage → appended to MessagesState
          ↓
Claude reads result → decides next tool or writes final RCA
```

## How this file connects to everything else

| Connects to | Via |
|---|---|
| `agents/oomkilled_rca_agent.py` | `build_tools()` opens `SKILLS_FILE`, iterates skills[], builds `StructuredTool` per skill |
| `agents/oomkilled_rca_agent.py` | `system_prompt` field becomes the `SystemMessage` prepended to Claude |
| `k8s/configmaps/mcp-endpoints.yaml` | `server:` field in each skill maps to a key in `mcpServers{}` — dispatcher resolves HTTP URL |
| `mcp/mcp-config.json` | Same `server:` field names — local dev uses this for child process mapping |
