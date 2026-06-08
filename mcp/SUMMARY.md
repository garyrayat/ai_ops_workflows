# MCP Config Flow

```
LOCAL DEV                              ENTERPRISE (GKE)
─────────────────                      ─────────────────────────────
agent reads mcp-config.json            agent reads mcp-endpoints ConfigMap
          ↓                                        ↓
"command": "npx ..."                   "url": "http://svc.cluster.local:8080/mcp"
          ↓                                        ↓
npx spawns child process               HTTP POST to ClusterIP service
          ↓                                        ↓
stdio transport                        HTTP transport
          ↓                                        ↓
local kubeconfig / gcloud ADC          Workload Identity / K8s Secrets
```

## How this file connects to everything else

| Connects to | Via |
|---|---|
| `agents/oomkilled_rca_agent.py` | `MCP_CONFIG` path constant — loaded by `MCPDispatcher` at startup |
| `skills/oomkilled_rca_skills.yaml` | `server:` field in each skill matches a key in `mcpServers{}` |
| `k8s/configmaps/mcp-endpoints.yaml` | Enterprise replacement — same JSON structure, HTTP URLs instead of commands |
