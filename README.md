# ai_ops_workflows

Enterprise AIOps platform for automated root cause analysis of Kubernetes incidents.
Triggered by PagerDuty, powered by Claude (LangGraph), grounded by RAG (Pinecone + Cohere),
protected by Guardrails AI + NeMo, deployed as GKE pods with Workload Identity auth.

---

## Full System Architecture

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           TRIGGER LAYER                                         │
│                                                                                 │
│   Cloud Monitoring Alert                    PagerDuty Webhook                   │
│   (OOMKilled / CrashLoopBackOff)  ───────►  POST /webhook                      │
│   container_oom_events_total > 0            oomkilled-rca-agent svc             │
└─────────────────────────────────────────────┬───────────────────────────────────┘
                                              │
                                              ▼
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           GUARDRAILS — INPUT LAYER                              │
│                                                                                 │
│   ┌─────────────────────────┐    ┌────────────────────────────────────────┐    │
│   │   Guardrails AI         │    │   NeMo Guardrails (nemo_rails.yaml)    │    │
│   │   InputGuard            │    │   ConversationGuard                    │    │
│   │                         │    │                                        │    │
│   │  • Pydantic schema      │    │  • Jailbreak detection                 │    │
│   │  • Namespace allowlist  │    │  • Topic boundary rails                │    │
│   │  • Exit code = 137      │    │  • Destructive action blocking         │    │
│   │  • PII detection        │    │  • Read-only enforcement               │    │
│   └────────────┬────────────┘    └──────────────┬─────────────────────────┘    │
│                │  PASS                           │  PASS                        │
│                └───────────────┬─────────────────┘                             │
│                                │  FAIL → Escalate L2                           │
└────────────────────────────────┼────────────────────────────────────────────────┘
                                 │
                                 ▼
┌─────────────────────────────────────────────────────────────────────────────────┐
│                        LANGGRAPH STATE MACHINE                                  │
│                                                                                 │
│   RCAState { messages, incident_id, alert, rca_result }                        │
│   MemorySaver checkpointer (thread_id = incident_id)                           │
│                                                                                 │
│   START                                                                         │
│     │                                                                           │
│     ▼                                                                           │
│   ┌──────────────────────────────────────────────────────┐                     │
│   │  AGENT NODE                                          │                     │
│   │  ChatAnthropic (claude-sonnet-4-6).bind_tools()      │                     │
│   │  Reads: MessagesState + SystemPrompt (skills YAML)   │◄──────┐            │
│   │  Outputs: AIMessage with tool_calls OR final answer  │       │            │
│   └──────────────────────┬───────────────────────────────┘       │            │
│                           │                                       │            │
│              tools_condition edge                                 │            │
│                    ┌──────┴──────┐                                │            │
│              tool_calls?    no tool_calls                         │            │
│                    │              │                               │            │
│                    ▼              ▼                               │            │
│   ┌────────────────────────┐    END                              │            │
│   │  TOOLS NODE (ToolNode) │                                     │            │
│   │                        │─────────────────────────────────────┘            │
│   │  16 tools across       │  (results appended to MessagesState)             │
│   │  5 MCP servers + RAG   │                                                  │
│   └────────────────────────┘                                                  │
└─────────────────────────────────────────────────────────────────────────────────┘
                                 │
                    ┌────────────┴─────────────┐
                    │       16 TOOLS           │
                    └────────────┬─────────────┘
                                 │
        ┌──────────────┬─────────┴──────────┬──────────────┬───────────────┐
        ▼              ▼                    ▼              ▼               ▼
┌──────────────┐ ┌──────────────┐ ┌──────────────┐ ┌──────────┐ ┌─────────────┐
│  RAG         │ │  Kubernetes  │ │  GCP         │ │ PagerDuty│ │  GitHub     │
│  Retriever   │ │  MCP Server  │ │  MCP Servers │ │ MCP Srv  │ │  MCP Server │
│              │ │              │ │              │ │          │ │             │
│ Pinecone     │ │ get_pod_     │ │ get_memory_  │ │ get_     │ │ create_     │
│ hybrid search│ │ status       │ │ timeseries   │ │ incident │ │ runbook_    │
│ (dense+BM25) │ │ describe_pod │ │ get_oom_     │ │ post_rca │ │ issue       │
│      +       │ │ get_pod_logs │ │ events       │ │ resolve/ │ │             │
│ Cohere rerank│ │ get_deploy_  │ │ get_traces_  │ │ escalate │ │             │
│ (top20→top5) │ │ history      │ │ at_oom_time  │ │          │ │             │
│              │ │ get_resource_│ │ get_struct_  │ │          │ │             │
│ Namespaces:  │ │ limits       │ │ logs         │ │          │ │             │
│  runbooks    │ │ get_node_    │ │ get_jvm_heap │ │          │ │             │
│  incidents   │ │ pressure     │ │ get_gc_logs  │ │          │ │             │
└──────┬───────┘ └──────┬───────┘ └──────┬───────┘ └────┬─────┘ └──────┬──────┘
       │                │                │               │              │
       │         GKE ClusterIP Services (aiops namespace)               │
       │         kubernetes-mcp-server.aiops.svc.cluster.local:8080     │
       │         gcp-{monitoring,trace,logging}-mcp-server.aiops...     │
       │         pagerduty-mcp-server.aiops.svc.cluster.local:8080      │
       └────────────────┴────────────────┘               └──────────────┘
```

---

## RAG Architecture

```
┌─────────────────────────── INGESTION (nightly CronJob 02:00 UTC) ────────────────┐
│                                                                                   │
│  ┌──────────────┐    ┌────────────────────────┐    ┌────────────────────────┐   │
│  │  Runbooks    │    │  PagerDuty Incidents    │    │  Service Docs          │   │
│  │  (markdown)  │    │  (90 days resolved)     │    │  (arch, SLOs, deps)    │   │
│  └──────┬───────┘    └──────────┬─────────────┘    └──────────┬─────────────┘   │
│         │                       │                              │                  │
│         └───────────────────────┴──────────────────────────────┘                 │
│                                 │                                                 │
│                                 ▼                                                 │
│                    SemanticChunker (percentile=95)                                │
│                    Groups sentences by embedding similarity                       │
│                    Preserves section boundaries (Symptoms / RCA / Fix)            │
│                                 │                                                 │
│                                 ▼                                                 │
│                    text-embedding-3-large (OpenAI)                                │
│                    3072 dimensions — MTEB 64.6                                    │
│                                 │                                                 │
│                                 ▼                                                 │
│  ┌──────────────────────────────────────────────────────────────────────────┐    │
│  │  Pinecone Serverless (GCP us-central1, cosine metric, 3072d)             │    │
│  │                                                                          │    │
│  │  namespace: runbooks    namespace: incidents    namespace: service_docs  │    │
│  │  ┌──────────────────┐  ┌──────────────────┐   ┌────────────────────┐   │    │
│  │  │ Runbook chunks   │  │ Incident chunks  │   │ Doc chunks         │   │    │
│  │  │ metadata:        │  │ metadata:        │   │ metadata:          │   │    │
│  │  │  source          │  │  incident_id     │   │  service_name      │   │    │
│  │  │  section (H2)    │  │  service_name    │   │  doc_type          │   │    │
│  │  │  incident_type   │  │  root_cause_type │   │  last_updated      │   │    │
│  │  │  last_updated    │  │  namespace       │   │                    │   │    │
│  │  └──────────────────┘  │  resolved_at     │   └────────────────────┘   │    │
│  │                        │  fix_applied     │                             │    │
│  │                        └──────────────────┘                             │    │
│  └──────────────────────────────────────────────────────────────────────────┘    │
└───────────────────────────────────────────────────────────────────────────────────┘

┌─────────────────────────── RETRIEVAL (per agent invocation) ──────────────────────┐
│                                                                                    │
│  Query: "cart-service OOMKilled JVM heap exit code 137 webapp"                    │
│         + metadata filter: service_name=cart-service, namespace=webapp            │
│                                │                                                  │
│                Stage 1 — Pinecone Hybrid Search                                   │
│         ┌──────────────────────┴────────────────────────┐                        │
│         ▼                                               ▼                         │
│    Dense Search                                   Sparse Search                   │
│    text-embedding-3-large                         BM25 keyword index              │
│    cosine similarity                              exact term matching             │
│    (semantic meaning)                             ("cart-service", "137")         │
│         │                                               │                         │
│         └──────────────────────┬────────────────────────┘                        │
│                     Reciprocal Rank Fusion                                        │
│                     alpha = 0.7 dense / 0.3 sparse                               │
│                     top-20 candidates                                             │
│                                │                                                  │
│                Stage 2 — Cohere Rerank v3.0                                      │
│                    cross-encoder (sees query+doc jointly)                         │
│                    top-20 → top-5                                                 │
│                                │                                                  │
│                    5 ranked chunks injected into Claude context                   │
└────────────────────────────────────────────────────────────────────────────────────┘
```

---

## Evaluation Architecture

```
┌──────── RAGAS Nightly Evaluation (CronJob 03:00 UTC) ────────────────────────────┐
│                                                                                   │
│   eval_dataset.yaml (5 golden cases)                                             │
│         │                                                                         │
│         ▼                                                                         │
│   For each case: retrieve → generate answer via Claude                           │
│         │                                                                         │
│         ▼                                                                         │
│   RAGAS Metrics (Claude-as-judge + text-embedding-3-large)                       │
│                                                                                   │
│   ┌────────────────────┬──────────────────────────────────────────────────┐     │
│   │ Metric             │ What it catches                                  │     │
│   ├────────────────────┼──────────────────────────────────────────────────┤     │
│   │ faithfulness       │ Claude hallucinating facts not in retrieved docs │     │
│   │ answer_relevancy   │ RCA is off-topic or too generic                  │     │
│   │ context_precision  │ Retriever surfacing irrelevant chunks            │     │
│   │ context_recall     │ Retriever missing important runbook sections     │     │
│   │ answer_correctness │ RCA root cause wrong vs ground truth             │     │
│   └────────────────────┴──────────────────────────────────────────────────┘     │
│         │                                                                         │
│         ▼                                                                         │
│   Compare vs baseline_scores.json                                                │
│   Drop > 10% on any metric → exit(1) → Cloud Monitoring alert                   │
│   All metrics OK → export to LangSmith → promote to prod                        │
└───────────────────────────────────────────────────────────────────────────────────┘
```

---

## Guardrails Architecture

```
                    ┌─────────────────────────────────────┐
                    │         INPUT GUARDRAILS             │
                    │                                     │
  PagerDuty    ───► │  Guardrails AI (InputGuard)         │
  Webhook           │  • IncidentInputSchema (Pydantic)   │
                    │  • Namespace allowlist              │
                    │  • Exit code validation             │
                    │  • PII detection (email/phone)      │
                    │                                     │
                    │  NeMo Guardrails (ConversationGuard)│
                    │  • Jailbreak detection              │
                    │  • Topic boundary (SRE only)        │
                    │  • Destructive command blocking     │
                    └──────────────┬──────────────────────┘
                                   │ PASS / FAIL→L2 Escalation
                                   ▼
                          LangGraph StateGraph
                                   │
                                   ▼
                    ┌─────────────────────────────────────┐
                    │         OUTPUT GUARDRAILS            │
                    │                                     │
                    │  Guardrails AI (OutputGuard)        │
                    │  • RCAOutputSchema (Pydantic)       │
                    │  • confidence ≥ 0.5                 │
                    │  • evidence[] non-empty             │
                    │  • No kubectl delete/exec           │
                    │  • JSON block required              │
                    └──────────────┬──────────────────────┘
                                   │ PASS / FAIL→L2 Escalation
                                   ▼
                          PagerDuty Note Posted
```

---

## GKE Deployment Architecture

```
┌──────────────────────────── namespace: aiops ────────────────────────────────────┐
│                                                                                   │
│  ┌────────────────────────┐   ┌────────────────────────┐                        │
│  │  oomkilled-rca-agent   │   │  pinecone-ingestion     │                        │
│  │  Deployment (2 pods)   │   │  CronJob (02:00 UTC)   │                        │
│  │  SA: rca-agent (WI)    │   │  SA: rca-agent (WI)    │                        │
│  │  port: 8080 (webhook)  │   └────────────────────────┘                        │
│  │  port: 9090 (metrics)  │   ┌────────────────────────┐                        │
│  └──────────┬─────────────┘   │  ragas-evaluation      │                        │
│             │ HTTP MCP calls   │  CronJob (03:00 UTC)   │                        │
│  ┌──────────▼─────────────────────────────────────────────────────────────────┐ │
│  │  MCP Server Deployments (2 replicas each, ClusterIP :8080)                │ │
│  │                                                                             │ │
│  │  kubernetes-mcp-server       SA: kubernetes-mcp  (ClusterRole read-only)  │ │
│  │  gcp-monitoring-mcp-server   SA: gcp-monitoring  (WI → roles/monitoring.  │ │
│  │  gcp-trace-mcp-server        SA: gcp-trace       (WI → roles/cloudtrace.) │ │
│  │  gcp-logging-mcp-server      SA: gcp-logging     (WI → roles/logging.)    │ │
│  │  pagerduty-mcp-server        SA: pagerduty       (Secret: pd-api-key)     │ │
│  └─────────────────────────────────────────────────────────────────────────────┘ │
│                                                                                   │
│  ┌──────────────────────────── Secrets (ESO → GCP Secret Manager) ─────────────┐ │
│  │  anthropic-api-key   openai-api-key   pinecone-api-key                      │ │
│  │  cohere-api-key      pagerduty-api-key   langsmith-api-key                  │ │
│  └─────────────────────────────────────────────────────────────────────────────┘ │
│                                                                                   │
│  Workload Identity pool: thd-platform-prod.svc.id.goog                           │
│  GCP SA: thd-aiops-k8s-mcp@thd-platform-prod.iam.gserviceaccount.com            │
│    → roles/cloudtrace.user, roles/monitoring.viewer, roles/logging.viewer        │
└───────────────────────────────────────────────────────────────────────────────────┘
```

---

## Repository Structure

```
ai_ops_workflows/
│
├── agents/
│   └── oomkilled_rca_agent.py     LangGraph StateGraph — orchestrates all tools
│
├── skills/
│   └── oomkilled_rca_skills.yaml  15 tool definitions + system prompt for Claude
│
├── mcp/
│   └── mcp-config.json            LOCAL dev config (npx/uvx child processes)
│
├── workflows/
│   └── oomkilled_workflow.yaml    5-phase declarative workflow reference
│
├── rag/
│   ├── ingestion/
│   │   └── ingest_runbooks.py     Pinecone ingestion (runbooks + PagerDuty history)
│   ├── retrieval/
│   │   └── retriever.py           Hybrid search + Cohere rerank + StructuredTool
│   ├── evaluation/
│   │   ├── ragas_eval.py          RAGAS metrics + regression detection
│   │   └── eval_dataset.yaml      5 golden eval cases + baseline scores
│   └── guardrails/
│       ├── guardrails_config.py   InputGuard + OutputGuard (Guardrails AI)
│       └── nemo_rails.yaml        NeMo Guardrails conversation rails
│
└── k8s/
    ├── namespace/namespace.yaml
    ├── rbac/serviceaccounts.yaml
    ├── deployments/               6 Deployments + 2 CronJobs
    ├── services/services.yaml
    ├── secrets/external-secrets.yaml + pinecone-secrets.yaml
    └── configmaps/mcp-endpoints.yaml  ENTERPRISE mcp config (HTTP in-cluster DNS)
```

---

## Tech Stack

| Layer | Technology |
|---|---|
| Agent framework | LangGraph (StateGraph, ToolNode, MemorySaver) |
| LLM | Claude claude-sonnet-4-6 (Anthropic) |
| Vector store | Pinecone Serverless (GCP us-central1, cosine, 3072d) |
| Embeddings | text-embedding-3-large (OpenAI, MTEB 64.6) |
| Reranker | Cohere rerank-english-v3.0 (cross-encoder) |
| RAG evaluation | RAGAS (faithfulness, relevancy, precision, recall, correctness) |
| Input/output validation | Guardrails AI + Pydantic |
| Conversation rails | NeMo Guardrails (Colang) |
| MCP transport (prod) | HTTP in-cluster DNS (ClusterIP services) |
| MCP transport (dev) | stdio via npx/uvx (mcp-config.json) |
| Secrets | External Secrets Operator → GCP Secret Manager |
| GCP auth | Workload Identity (zero static credentials) |
| Observability | LangSmith traces + Prometheus metrics port 9090 |
| Ingestion schedule | GKE CronJob nightly 02:00 UTC |
| Eval schedule | GKE CronJob nightly 03:00 UTC |
