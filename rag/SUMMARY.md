# RAG Flow

```
Runbooks (markdown) + PagerDuty incidents (90d)
               ↓
     SemanticChunker — splits on embedding distance, preserves H2 sections
               ↓
     text-embedding-3-large (OpenAI, 3072d)
               ↓
     Pinecone Serverless upsert
     namespace: runbooks  |  namespace: incidents
               ↓ (nightly 02:00 UTC CronJob)

─── at query time ───────────────────────────────────────

     Agent calls search_past_incidents(query, service_name, namespace)
               ↓
     Pinecone hybrid search — dense + sparse BM25, alpha=0.7/0.3
     metadata filter: service_name + namespace BEFORE ANN search
     top-20 candidates
               ↓
     Cohere rerank-english-v3.0 — cross-encoder, top-20 → top-5
               ↓
     5 ranked chunks injected into Claude context window
               ↓
     Claude generates RCA grounded in retrieved institutional knowledge

─── nightly 03:00 UTC evaluation ────────────────────────

     5 golden eval cases → retrieve → generate
               ↓
     RAGAS: faithfulness / answer_relevancy / context_precision
            context_recall / answer_correctness
               ↓ drop > 10% vs baseline
     Exit(1) → Cloud Monitoring alert → block prod promotion
```

## How the pieces connect

| File | Connects to | Via |
|---|---|---|
| `ingestion/ingest_runbooks.py` | Pinecone index | `PineconeVectorStore.from_documents()` — upserts chunks with metadata |
| `ingestion/ingest_runbooks.py` | PagerDuty API | `httpx.get /incidents` — fetches resolved OOM incidents |
| `retrieval/retriever.py` | Pinecone + Cohere | `RCARetriever` — hybrid search then `cohere.rerank()` |
| `retrieval/retriever.py` | `agents/oomkilled_rca_agent.py` | `build_retriever_tool()` returns a `StructuredTool` added to the tools list |
| `evaluation/ragas_eval.py` | `retrieval/retriever.py` | Calls `RCARetriever.retrieve()` for each golden case |
| `evaluation/eval_dataset.yaml` | `ragas_eval.py` | Loaded as golden dataset — questions, ground truths, baseline scores |
| `guardrails/guardrails_config.py` | `agents/oomkilled_rca_agent.py` | `InputGuard`, `OutputGuard`, `ConversationGuard` imported and called |
| `guardrails/nemo_rails.yaml` | `ConversationGuard` | Loaded via `RailsConfig.from_path()` at init |
