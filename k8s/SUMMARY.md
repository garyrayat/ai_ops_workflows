# K8s Deployment Flow

```
terraform apply (modules/gke) → GKE cluster + Workload Identity IAM bindings
          ↓
kubectl apply k8s/namespace/  → aiops namespace created
kubectl apply k8s/rbac/       → ServiceAccounts + ClusterRole for kubernetes-mcp-server
          ↓
ESO installed (helm) → watches ExternalSecret resources
          ↓
kubectl apply k8s/secrets/    → ESO pulls API keys from GCP Secret Manager → K8s Secrets
          ↓
kubectl apply k8s/configmaps/ → mcp-endpoints ConfigMap (HTTP URLs for all MCP servers)
          ↓
kubectl apply k8s/deployments/ → 5 MCP server Deployments + oomkilled-rca-agent + 2 CronJobs
kubectl apply k8s/services/    → ClusterIP services bind each Deployment to in-cluster DNS
          ↓
CronJob 02:00 UTC → pinecone-ingestion pod runs rag/ingestion/ingest_runbooks.py
CronJob 03:00 UTC → ragas-evaluation pod runs rag/evaluation/ragas_eval.py
          ↓
PagerDuty sends webhook → oomkilled-rca-agent:8080 → agent invoked
          ↓
Agent resolves MCP servers by DNS (from mcp-endpoints ConfigMap)
kubernetes-mcp-server.aiops.svc.cluster.local:8080/mcp
gcp-monitoring-mcp-server.aiops.svc.cluster.local:8080/mcp
          ↓
MCP servers call GCP APIs using Workload Identity tokens (no key files)
pagerduty-mcp-server reads PAGERDUTY_API_KEY from K8s Secret (from ESO)
```

## How the pieces connect

| File | Connects to | Via |
|---|---|---|
| `namespace/namespace.yaml` | All other manifests | All resources declare `namespace: aiops` |
| `rbac/serviceaccounts.yaml` | GCP IAM (Workload Identity) | `iam.gke.io/gcp-service-account` annotation on each SA |
| `secrets/external-secrets.yaml` | GCP Secret Manager | ESO `SecretStore` + `ExternalSecret` CRDs |
| `configmaps/mcp-endpoints.yaml` | `agents/oomkilled_rca_agent.py` | Mounted at `/etc/aiops/mcp-endpoints.json`, loaded at startup |
| `deployments/*.yaml` | `secrets/` | `secretKeyRef` mounts API keys as env vars |
| `deployments/oomkilled-rca-agent.yaml` | `configmaps/mcp-endpoints.yaml` | Volume mount → `/etc/aiops/` |
| `services/services.yaml` | All deployments | Selector matches `app:` label on each Deployment |
