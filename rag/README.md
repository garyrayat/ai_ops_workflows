# rag/

Enterprise RAG stack: ingestion, hybrid retrieval, evaluation, and guardrails.
Gives the agent institutional memory — instead of investigating every OOMKilled
from scratch, it first checks if this pattern was seen before and what fixed it.

---

## Full RAG Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│  INGESTION  (rag/ingestion/ingest_runbooks.py)                          │
│  CronJob: nightly 02:00 UTC                                             │
│                                                                         │
│  Source A: runbooks/*.md          Source B: PagerDuty (90d resolved)   │
│       │                                  │                              │
│       └─────────────┬────────────────────┘                             │
│                     ▼                                                   │
│         SemanticChunker (percentile=95)                                 │
│         splits on embedding distance — preserves H2 sections           │
│                     │                                                   │
│                     ▼                                                   │
│         text-embedding-3-large (3072d, MTEB 64.6)                      │
│                     │                                                   │
│          ┌──────────▼──────────────────────────┐                       │
│          │  Pinecone Serverless                 │                       │
│          │  GCP us-central1 / cosine / 3072d    │                       │
│          │                                      │                       │
│          │  ns: runbooks  ns: incidents         │                       │
│          └──────────────────────────────────────┘                       │
└─────────────────────────────────────────────────────────────────────────┘
                              │ (at query time)
                              ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  RETRIEVAL  (rag/retrieval/retriever.py)                                │
│  Called by: search_past_incidents tool                                  │
│                                                                         │
│  Query + metadata filter (service_name, namespace)                      │
│                     │                                                   │
│         ┌───────────┴──────────────┐                                   │
│         ▼                          ▼                                   │
│    Dense search              Sparse BM25                               │
│    (semantic meaning)        (exact terms)                             │
│         └───────────┬──────────────┘                                   │
│              RRF alpha=0.7/0.3                                          │
│              top-20 candidates                                          │
│                     │                                                   │
│                     ▼                                                   │
│         Cohere rerank-english-v3.0                                      │
│         cross-encoder (query+doc jointly)                               │
│         top-20 → top-5                                                  │
│                     │                                                   │
│         5 ranked chunks → Claude context                                │
└─────────────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  EVALUATION  (rag/evaluation/ragas_eval.py)                             │
│  CronJob: nightly 03:00 UTC (after ingestion)                          │
│                                                                         │
│  5 golden cases (eval_dataset.yaml)                                     │
│         │                                                               │
│         ▼                                                               │
│  retrieve + generate with Claude                                        │
│         │                                                               │
│         ▼                                                               │
│  RAGAS metrics (Claude-as-judge)                                        │
│  faithfulness / answer_relevancy / context_precision                    │
│  context_recall / answer_correctness                                    │
│         │                                                               │
│  compare vs baseline_scores.json                                        │
│  drop > 10% → exit(1) → Cloud Monitoring alert → block prod deploy     │
└─────────────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────────────┐
│  GUARDRAILS  (rag/guardrails/)                                          │
│                                                                         │
│  INPUT (before graph invocation)                                        │
│    Guardrails AI InputGuard  — schema, PII, namespace allowlist        │
│    NeMo ConversationGuard    — jailbreak, topic boundary               │
│                                                                         │
│  OUTPUT (before PagerDuty post)                                         │
│    Guardrails AI OutputGuard — RCAOutputSchema, confidence ≥ 0.5,     │
│                                no kubectl delete/exec, JSON required   │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Why Each Component Exists

| Component | Without it | With it |
|---|---|---|
| SemanticChunker | Fixed chunks split mid-sentence, runbook sections broken apart | Section boundaries preserved — "Root Cause" chunk stays complete |
| text-embedding-3-large | 1536d model confuses "heap exhaustion" vs "metaspace exhaustion" | 3072d distinguishes JVM OOM subtypes correctly |
| Hybrid search | Pure semantic misses "cart-service" exact match; pure BM25 misses paraphrases | Both covered |
| Cohere rerank | Top-20 bi-encoder results are noisy | Cross-encoder re-scores with full context, top-5 precision ↑ |
| RAGAS eval | Retrieval quality degrades silently after re-ingestion | Regression caught nightly before reaching prod |
| Guardrails AI | Malformed RCA posted to PagerDuty | Schema enforced, bad output escalated instead |
| NeMo rails | Prompt injection via crafted PagerDuty alert title | Blocked before agent invocation |
