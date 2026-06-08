# mcp/

MCP (Model Context Protocol) configuration.
`mcp-config.json` here is the **local dev** config — it spawns MCP servers as child
processes via `npx`/`uvx`. The production enterprise config is at
`k8s/configmaps/mcp-endpoints.yaml` — it uses HTTP transport to GKE ClusterIP pods.

---

## Local Dev vs Enterprise Architecture

```
LOCAL DEV (mcp-config.json)                ENTERPRISE (k8s/configmaps/mcp-endpoints.yaml)
─────────────────────────────────────────  ─────────────────────────────────────────────

Agent process (your laptop)                oomkilled-rca-agent pod (GKE)
        │                                          │
        │ stdio transport                          │ HTTP transport
        │                                          │
   npx @mcp/server-kubernetes                  kubernetes-mcp-server.aiops.svc.cluster.local:8080
   (spawned child process)                     (ClusterIP service → Deployment → 2 pods)
        │                                          │
   uses ~/.kube/config                         uses in-cluster SA token (Workload Identity)
   uses ~/.config/gcloud/...                   uses GKE metadata server (no key files)
   uses $PAGERDUTY_API_KEY env var             uses K8s Secret from GCP Secret Manager (ESO)


Transport layer:

  stdio:   agent ──stdin/stdout──► child process
  HTTP:    agent ──POST /mcp──────► ClusterIP service ──► pod

MCP message format (same in both):
  Request:  { "tool": "get_pod_status", "input": { "namespace": "webapp" } }
  Response: { "result": { "pods": [...] } }
```

---

## MCP Server Map

```
Server name               Dev (npx/uvx)                     Prod (HTTP)
──────────────────────────────────────────────────────────────────────────────
kubernetes                @modelcontextprotocol/server-kubernetes   k8s pod
google-cloud-monitoring   gcp-mcp-server --service monitoring       k8s pod
google-cloud-trace        gcp-mcp-server --service trace            k8s pod
google-cloud-logging      gcp-mcp-server --service logging          k8s pod
pagerduty                 @pagerduty/mcp-server                     k8s pod
github                    HTTP (api.githubcopilot.com)               same URL
```
