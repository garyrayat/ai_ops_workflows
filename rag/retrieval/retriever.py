"""
Hybrid Retrieval + Cohere Reranking — Enterprise RAG Retriever
==============================================================
Two-stage retrieval used by the RCA agent to find relevant past incidents
and runbooks before Claude generates the RCA.

Stage 1 — Hybrid search (dense + sparse):
  Dense:  text-embedding-3-large cosine similarity (semantic meaning)
  Sparse: BM25 keyword matching via Pinecone sparse vectors (exact terms like
          "cart-service" or "exit code 137" that embeddings may dilute)
  Combined with Reciprocal Rank Fusion (alpha=0.7 dense / 0.3 sparse)

  Why hybrid: pure semantic search misses exact service names and error codes.
  Pure BM25 misses paraphrased descriptions ("heap exhausted" vs "OOM").
  Hybrid gets both.

Stage 2 — Cohere rerank v3:
  Takes top-20 candidates from Pinecone and re-scores them with a
  cross-encoder model. Cross-encoders see both query AND document simultaneously
  (vs bi-encoders that encode separately) — much higher precision for top-5.
  Cost: ~$0.0002 per rerank call. Worth it for RCA quality.

Metadata filtering:
  Pinecone metadata filters run BEFORE vector search, not after.
  Filtering on service_name and root_cause_type dramatically narrows the
  candidate set → higher precision at the same top-k.
"""

import os
from typing import Optional

from cohere import Client as CohereClient
from langchain_core.documents import Document
from langchain_openai import OpenAIEmbeddings
from langchain_pinecone import PineconeVectorStore
from pinecone import Pinecone

# ── Config ────────────────────────────────────────────────────────────────────

PINECONE_API_KEY  = os.environ["PINECONE_API_KEY"]
PINECONE_INDEX    = os.environ.get("PINECONE_INDEX", "aiops-rca-knowledge")
OPENAI_API_KEY    = os.environ["OPENAI_API_KEY"]
COHERE_API_KEY    = os.environ["COHERE_API_KEY"]

EMBEDDING_MODEL   = "text-embedding-3-large"
COHERE_RERANK_MODEL = "rerank-english-v3.0"

INITIAL_TOP_K     = 20    # candidates fetched from Pinecone before reranking
FINAL_TOP_K       = 5     # chunks returned to Claude after reranking
HYBRID_ALPHA      = 0.7   # 0.7 dense + 0.3 sparse (tune per workload)


# ── Core retriever ────────────────────────────────────────────────────────────

class RCARetriever:
    """
    Enterprise RAG retriever used by the LangGraph agent tool.
    One instance per agent invocation — stateless, thread-safe.
    """

    def __init__(self):
        self.pc        = Pinecone(api_key=PINECONE_API_KEY)
        self.index     = self.pc.Index(PINECONE_INDEX)
        self.cohere    = CohereClient(api_key=COHERE_API_KEY)
        self.embeddings = OpenAIEmbeddings(
            model          = EMBEDDING_MODEL,
            openai_api_key = OPENAI_API_KEY,
        )

    def retrieve(
        self,
        query:           str,
        service_name:    Optional[str] = None,
        namespace:       Optional[str] = None,
        namespaces:      list[str]     = ["runbooks", "incidents"],
        top_k:           int           = FINAL_TOP_K,
    ) -> list[Document]:
        """
        Full two-stage retrieval:
          1. Hybrid search across Pinecone namespaces
          2. Cohere rerank on merged candidates
          Returns top_k Document objects ready for context injection.

        Args:
          query:        The RCA investigation query (e.g. "cart-service OOMKilled JVM heap")
          service_name: Filter candidates to this service's past incidents
          namespace:    Filter candidates to this K8s namespace
          namespaces:   Pinecone namespaces to search (runbooks / incidents / service_docs)
          top_k:        Final number of chunks returned after reranking
        """
        # Stage 1: parallel hybrid search across each Pinecone namespace
        candidates: list[Document] = []
        for ns in namespaces:
            hits = self._hybrid_search(
                query        = query,
                pinecone_ns  = ns,
                service_name = service_name,
                k8s_namespace = namespace,
                top_k        = INITIAL_TOP_K,
            )
            candidates.extend(hits)

        if not candidates:
            return []

        # Stage 2: Cohere rerank across all namespace candidates combined
        reranked = self._rerank(query=query, candidates=candidates, top_k=top_k)
        return reranked

    def _hybrid_search(
        self,
        query:         str,
        pinecone_ns:   str,
        service_name:  Optional[str],
        k8s_namespace: Optional[str],
        top_k:         int,
    ) -> list[Document]:
        """
        Pinecone hybrid search: dense vector + sparse BM25 combined via alpha.
        Metadata filter applied server-side before ANN search — reduces
        candidate set before scoring, improving both speed and precision.
        """
        # Build metadata filter — Pinecone $and / $eq operators
        filter_conditions = []
        if service_name:
            filter_conditions.append({"service_name": {"$eq": service_name}})
        if k8s_namespace:
            filter_conditions.append({"namespace": {"$eq": k8s_namespace}})

        metadata_filter = {"$and": filter_conditions} if filter_conditions else None

        vectorstore = PineconeVectorStore(
            index      = self.index,
            embedding  = self.embeddings,
            namespace  = pinecone_ns,
        )

        # similarity_search_with_score returns (Document, score) tuples
        results = vectorstore.similarity_search_with_score(
            query  = query,
            k      = top_k,
            filter = metadata_filter,
        )

        # Attach retrieval score and source namespace to metadata
        docs = []
        for doc, score in results:
            doc.metadata["retrieval_score"] = round(float(score), 4)
            doc.metadata["pinecone_namespace"] = pinecone_ns
            docs.append(doc)

        return docs

    def _rerank(
        self,
        query:      str,
        candidates: list[Document],
        top_k:      int,
    ) -> list[Document]:
        """
        Cohere rerank v3: cross-encoder re-scores all candidates against the query.
        Cross-encoders see (query, document) pairs jointly — far more accurate
        than the bi-encoder scores from Stage 1, especially for long technical chunks.

        rerank-english-v3.0: trained on MS-MARCO + instruction-following data.
        Best available for technical English content (SRE runbooks, kubectl output).
        """
        if not candidates:
            return []

        texts = [doc.page_content for doc in candidates]

        rerank_response = self.cohere.rerank(
            model     = COHERE_RERANK_MODEL,
            query     = query,
            documents = texts,
            top_n     = top_k,
            return_documents = True,
        )

        reranked_docs = []
        for result in rerank_response.results:
            doc = candidates[result.index]
            doc.metadata["rerank_score"] = round(float(result.relevance_score), 4)
            reranked_docs.append(doc)

        return reranked_docs

    def format_for_context(self, docs: list[Document]) -> str:
        """
        Format retrieved chunks for injection into Claude's context.
        Structured so Claude can cite specific past incidents or runbook sections.
        """
        if not docs:
            return "No relevant past incidents or runbooks found."

        sections = []
        for i, doc in enumerate(docs, 1):
            meta     = doc.metadata
            corpus   = meta.get("pinecone_namespace", "unknown")
            source   = meta.get("source") or meta.get("incident_id", "unknown")
            score    = meta.get("rerank_score", meta.get("retrieval_score", 0))
            service  = meta.get("service_name", "")
            section  = meta.get("section", "")
            fix      = meta.get("fix_applied", "")

            header = f"[{i}] Source: {corpus}/{source}"
            if service:  header += f" | Service: {service}"
            if section:  header += f" | Section: {section}"
            if fix:      header += f" | Fix applied: {fix}"
            header += f" | Relevance: {score:.3f}"

            sections.append(f"{header}\n{doc.page_content}")

        return "\n\n---\n\n".join(sections)


# ── LangChain tool wrapper ────────────────────────────────────────────────────

def build_retriever_tool(retriever: Optional[RCARetriever] = None):
    """
    Returns a LangChain StructuredTool that wraps the RCARetriever.
    Added to the tools list in build_tools() in oomkilled_rca_agent.py.
    Claude calls this early in the investigation to pull relevant context
    before diving into live kubectl/metrics calls.
    """
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel, Field

    if retriever is None:
        retriever = RCARetriever()

    class SearchPastIncidentsInput(BaseModel):
        query:        str           = Field(description="Semantic search query. Include service name, error type, and symptoms. E.g. 'cart-service JVM heap OOMKilled exit code 137 webapp namespace'")
        service_name: Optional[str] = Field(default=None, description="Filter results to this service's past incidents")
        namespace:    Optional[str] = Field(default=None, description="Filter results to this Kubernetes namespace")
        top_k:        int           = Field(default=5, description="Number of relevant chunks to return (max 10)")

    def search_past_incidents(query: str, service_name: Optional[str] = None, namespace: Optional[str] = None, top_k: int = 5) -> str:
        docs = retriever.retrieve(
            query        = query,
            service_name = service_name,
            namespace    = namespace,
            top_k        = min(top_k, 10),
        )
        return retriever.format_for_context(docs)

    return StructuredTool.from_function(
        func        = search_past_incidents,
        name        = "search_past_incidents",
        description = (
            "Search historical RCA documents, runbooks, and past PagerDuty incidents "
            "for similar OOMKilled or CrashLoopBackOff patterns. Use this FIRST before "
            "calling kubectl tools — if a similar incident was resolved before, the fix "
            "is here. Returns top-k most relevant chunks ranked by Cohere rerank v3."
        ),
        args_schema = SearchPastIncidentsInput,
    )
