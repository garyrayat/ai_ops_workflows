# k8s/

Kubernetes manifests for the full aiops platform running on GKE.
Every component is a separate Deployment with its own ServiceAccount,
ClusterIP Service, and Workload Identity binding.

---

## Cluster Layout

```
┌──────────────────────────────────────── namespace: aiops ──────────────────────────────────────┐
│                                                                                                  │
│  ┌────────────────────────────────────────────────────────────────────────────────────────┐    │
│  │  Deployments (2 replicas each for HA)                                                  │    │
│  │                                                                                         │    │
│  │  oomkilled-rca-agent          SA: oomkilled-rca-agent  WI → thd-aiops-rca-agent@      │    │
│  │  ├── port 8080 (webhook)      Secrets: anthropic, langsmith                            │    │
│  │  └── port 9090 (metrics)                                                               │    │
│  │                                                                                         │    │
│  │  kubernetes-mcp-server        SA: kubernetes-mcp-server  ClusterRole read-only         │    │
│  │  gcp-monitoring-mcp-server    SA: gcp-monitoring-mcp-server  WI → thd-aiops-k8s-mcp@  │    │
│  │  gcp-trace-mcp-server         SA: gcp-trace-mcp-server      WI → thd-aiops-k8s-mcp@  │    │
│  │  gcp-logging-mcp-server       SA: gcp-logging-mcp-server    WI → thd-aiops-k8s-mcp@  │    │
│  │  pagerduty-mcp-server         SA: pagerduty-mcp-server      Secret: pagerduty-api-key │    │
│  └─────────────────────────────────────────────────────────────────────────────────────────┘    │
│                                                                                                  │
│  ┌────────────────────────────────────────────────────────────────────────────────────────┐    │
│  │  CronJobs                                                                              │    │
│  │  pinecone-ingestion   02:00 UTC  re-indexes runbooks + PagerDuty history              │    │
│  │  ragas-evaluation     03:00 UTC  RAGAS metrics, exits 1 on regression                 │    │
│  └─────────────────────────────────────────────────────────────────────────────────────────┘    │
│                                                                                                  │
│  ┌────────────────────────────────────────────────────────────────────────────────────────┐    │
│  │  ClusterIP Services (:8080) — in-cluster DNS                                          │    │
│  │                                                                                         │    │
│  │  kubernetes-mcp-server.aiops.svc.cluster.local:8080                                   │    │
│  │  gcp-monitoring-mcp-server.aiops.svc.cluster.local:8080                               │    │
│  │  gcp-trace-mcp-server.aiops.svc.cluster.local:8080                                   │    │
│  │  gcp-logging-mcp-server.aiops.svc.cluster.local:8080                                 │    │
│  │  pagerduty-mcp-server.aiops.svc.cluster.local:8080                                   │    │
│  │  oomkilled-rca-agent.aiops.svc.cluster.local:8080  ◄── PagerDuty webhook target      │    │
│  └─────────────────────────────────────────────────────────────────────────────────────────┘    │
│                                                                                                  │
│  ┌────────────────────────────────────────────────────────────────────────────────────────┐    │
│  │  Secrets (populated by External Secrets Operator from GCP Secret Manager)             │    │
│  │                                                                                         │    │
│  │  anthropic-api-key    openai-api-key    pinecone-api-key                              │    │
│  │  cohere-api-key       pagerduty-api-key langsmith-api-key  github-token              │    │
│  └─────────────────────────────────────────────────────────────────────────────────────────┘    │
│                                                                                                  │
│  ConfigMap: mcp-endpoints  →  HTTP URLs for all MCP servers (loaded by agent at startup)       │
└──────────────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## Auth Architecture

```
┌──────────────────── Workload Identity Flow ─────────────────────────────┐
│                                                                          │
│  K8s ServiceAccount                     GCP Service Account             │
│  (in namespace: aiops)                  (in project: thd-platform-prod) │
│                                                                          │
│  gcp-monitoring-mcp-server ─────────►  thd-aiops-k8s-mcp@...           │
│  gcp-trace-mcp-server       annotated   roles/cloudtrace.user           │
│  gcp-logging-mcp-server     with GCP    roles/monitoring.viewer         │
│                             SA email    roles/logging.viewer            │
│                                                                          │
│  oomkilled-rca-agent ───────────────►  thd-aiops-rca-agent@...          │
│                                         roles/secretmanager.accessor    │
│                                                                          │
│  GKE Metadata Server exchanges K8s bearer token → short-lived GCP token │
│  No key files. No static credentials. Rotated automatically.            │
└──────────────────────────────────────────────────────────────────────────┘

┌──────────────────── External Secrets Flow ──────────────────────────────┐
│                                                                          │
│  GCP Secret Manager                                                      │
│  aiops/pinecone-api-key  ──► ESO SecretStore ──► K8s Secret             │
│  aiops/anthropic-api-key     (refreshInterval      (mounted as          │
│  aiops/pagerduty-api-key      1h for PD/Pinecone)   env var in pod)     │
│  aiops/cohere-api-key         24h for others                            │
│                                                                          │
│  Rotation in GCP Secret Manager propagates to pod within 1h             │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## RBAC

```
kubernetes-mcp-server ServiceAccount
        │
        ▼ ClusterRoleBinding
ClusterRole: aiops-kubernetes-mcp-reader
  • pods, namespaces, nodes, events, limitranges, resourcequotas → get/list/watch
  • pods/log → get
  • deployments, replicasets, daemonsets, statefulsets → get/list/watch
  • horizontalpodautoscalers → get/list/watch
  • metrics.k8s.io/pods, nodes → get/list
```

---

## Files

| Path | Purpose |
|---|---|
| `namespace/namespace.yaml` | aiops namespace with Workload Identity pool label |
| `rbac/serviceaccounts.yaml` | Per-server SAs + ClusterRole + ClusterRoleBinding |
| `deployments/*.yaml` | One Deployment per MCP server + agent + 2 CronJobs |
| `services/services.yaml` | ClusterIP services for all servers |
| `secrets/external-secrets.yaml` | ESO ExternalSecrets for PD/GitHub/Anthropic keys |
| `secrets/pinecone-secrets.yaml` | ESO ExternalSecrets for Pinecone/OpenAI/Cohere/LangSmith |
| `configmaps/mcp-endpoints.yaml` | HTTP endpoint map loaded by agent at startup |
