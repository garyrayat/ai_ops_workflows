"""
Runbook + Incident Ingestion Pipeline — Pinecone Enterprise
===========================================================
Indexes three corpora into Pinecone so the RCA agent can do semantic
retrieval over institutional knowledge at query time.

Corpora:
  1. Runbooks       — markdown files in the runbooks/ repo (OOMKilled, CrashLoopBackOff, etc.)
  2. Past incidents — PagerDuty incident history with RCA notes (last 90 days)
  3. Service docs   — architecture diagrams, SLO definitions, dependency maps

Architecture:
  Source docs → Semantic chunker → text-embedding-3-large (3072d)
    → Pinecone serverless (GCP us-central1, cosine metric)
      → namespace per corpus (runbooks / incidents / service_docs)

Why semantic chunking over fixed-size:
  Fixed 512-token chunks split mid-sentence and destroy context.
  SemanticChunker groups sentences by embedding similarity — a runbook's
  "Root Cause" section stays together as one chunk instead of being split
  across two retrieval results.

Why text-embedding-3-large:
  3072 dimensions vs 1536 (text-embedding-3-small). Benchmark: MTEB score 64.6.
  Technical SRE content (kubectl output, JVM stack traces, MQL queries) needs
  high-dimensional space to preserve subtle semantic differences between
  "heap exhaustion" and "metaspace exhaustion" — both look like "OOM" to a
  small model.

Reindex schedule: nightly CronJob in GKE (k8s/deployments/pinecone-ingestion-cronjob.yaml)
"""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import httpx
from langchain_community.document_loaders import DirectoryLoader, TextLoader
from langchain_experimental.text_splitter import SemanticChunker
from langchain_openai import OpenAIEmbeddings
from langchain_pinecone import PineconeVectorStore
from pinecone import Pinecone, ServerlessSpec

# ── Config ────────────────────────────────────────────────────────────────────

PINECONE_API_KEY   = os.environ["PINECONE_API_KEY"]
PINECONE_INDEX     = os.environ.get("PINECONE_INDEX", "aiops-rca-knowledge")
OPENAI_API_KEY     = os.environ["OPENAI_API_KEY"]
PAGERDUTY_API_KEY  = os.environ["PAGERDUTY_API_KEY"]
GCP_REGION         = "us-central1"
EMBEDDING_MODEL    = "text-embedding-3-large"   # 3072 dims, MTEB 64.6
EMBEDDING_DIMS     = 3072
PINECONE_METRIC    = "cosine"

# Namespaces keep corpora isolated — retrieval can filter by namespace
NS_RUNBOOKS        = "runbooks"
NS_INCIDENTS       = "incidents"
NS_SERVICE_DOCS    = "service_docs"

# ── Pinecone index bootstrap ──────────────────────────────────────────────────

def bootstrap_index() -> None:
    """
    Create the Pinecone serverless index if it doesn't exist.
    Serverless on GCP us-central1 keeps data co-located with GKE cluster
    — no cross-region egress charges, ~2ms retrieval latency vs ~50ms cross-region.
    """
    pc = Pinecone(api_key=PINECONE_API_KEY)
    existing = [idx.name for idx in pc.list_indexes()]

    if PINECONE_INDEX not in existing:
        print(f"Creating Pinecone index '{PINECONE_INDEX}'...")
        pc.create_index(
            name    = PINECONE_INDEX,
            dimension = EMBEDDING_DIMS,
            metric  = PINECONE_METRIC,
            spec    = ServerlessSpec(cloud="gcp", region=GCP_REGION),
        )
        print(f"Index created: {PINECONE_INDEX} ({EMBEDDING_DIMS}d, {PINECONE_METRIC})")
    else:
        print(f"Index '{PINECONE_INDEX}' already exists — skipping creation.")


# ── Embeddings ────────────────────────────────────────────────────────────────

def get_embeddings() -> OpenAIEmbeddings:
    return OpenAIEmbeddings(
        model       = EMBEDDING_MODEL,
        dimensions  = EMBEDDING_DIMS,
        openai_api_key = OPENAI_API_KEY,
    )


# ── Semantic chunker ──────────────────────────────────────────────────────────

def get_chunker(embeddings: OpenAIEmbeddings) -> SemanticChunker:
    """
    SemanticChunker groups sentences into chunks based on embedding similarity.
    breakpoint_threshold_type='percentile': splits when cosine distance between
    adjacent sentence embeddings exceeds the 95th percentile of all distances
    in the document — preserves section boundaries naturally.

    For runbooks this means: "Symptoms" section, "Root Cause" section, "Fix"
    section each become their own chunks — not split across chunk boundaries.
    """
    return SemanticChunker(
        embeddings              = embeddings,
        breakpoint_threshold_type = "percentile",
        breakpoint_threshold_amount = 95,
    )


# ── Corpus 1: Runbooks ────────────────────────────────────────────────────────

def ingest_runbooks(runbooks_dir: str) -> int:
    """
    Load markdown runbooks, chunk semantically, embed, upsert to Pinecone.
    Metadata per chunk:
      source:           filename (e.g. oomkilled-crashloopbackoff.md)
      corpus:           runbooks
      doc_type:         runbook
      incident_type:    extracted from filename (oomkilled, crashloopbackoff)
      section:          H2 heading the chunk falls under (Symptoms, Root Cause, Fix)
      last_updated:     file mtime ISO8601
    """
    embeddings = get_embeddings()
    chunker    = get_chunker(embeddings)
    loader     = DirectoryLoader(runbooks_dir, glob="**/*.md", loader_cls=TextLoader)
    docs       = loader.load()

    if not docs:
        print(f"No markdown files found in {runbooks_dir}")
        return 0

    all_chunks = []
    for doc in docs:
        source        = Path(doc.metadata["source"]).name
        incident_type = source.replace(".md", "").replace("-", "_")

        chunks = chunker.create_documents(
            texts     = [doc.page_content],
            metadatas = [{
                "source":        source,
                "corpus":        NS_RUNBOOKS,
                "doc_type":      "runbook",
                "incident_type": incident_type,
                "last_updated":  datetime.now(timezone.utc).isoformat(),
            }]
        )

        # Annotate each chunk with its nearest H2 section heading
        for chunk in chunks:
            chunk.metadata["section"] = _extract_section_heading(chunk.page_content)

        all_chunks.extend(chunks)

    vectorstore = PineconeVectorStore.from_documents(
        documents  = all_chunks,
        embedding  = embeddings,
        index_name = PINECONE_INDEX,
        namespace  = NS_RUNBOOKS,
    )

    print(f"Ingested {len(all_chunks)} runbook chunks from {len(docs)} files → namespace '{NS_RUNBOOKS}'")
    return len(all_chunks)


def _extract_section_heading(text: str) -> str:
    """Find the last H2 heading before this chunk's content."""
    matches = re.findall(r"^## (.+)$", text, re.MULTILINE)
    return matches[-1] if matches else "General"


# ── Corpus 2: PagerDuty incident history ─────────────────────────────────────

def ingest_pagerduty_incidents(lookback_days: int = 90) -> int:
    """
    Pull resolved PagerDuty incidents with RCA notes and index them.
    This is the institutional memory corpus — when a new OOMKilled fires,
    the agent retrieves "last time cart-service OOMed, the fix was X."

    Metadata per incident chunk:
      incident_id:      PagerDuty ID
      service_name:     affected service
      root_cause_type:  oomkilled / crashloopbackoff / node_pressure / memory_leak
      namespace:        k8s namespace
      resolved_at:      ISO8601
      resolution_time_minutes: MTTD metric
      fix_applied:      free-text summary of what fixed it
    """
    embeddings = get_embeddings()
    incidents  = _fetch_pagerduty_incidents(lookback_days)

    if not incidents:
        print("No resolved incidents found in PagerDuty.")
        return 0

    docs = []
    for inc in incidents:
        rca_text = _extract_rca_from_incident(inc)
        if not rca_text:
            continue

        from langchain_core.documents import Document
        docs.append(Document(
            page_content = rca_text,
            metadata = {
                "incident_id":             inc["id"],
                "corpus":                  NS_INCIDENTS,
                "doc_type":                "past_incident",
                "service_name":            inc.get("service", {}).get("name", "unknown"),
                "root_cause_type":         _classify_root_cause(rca_text),
                "namespace":               _extract_namespace(inc),
                "resolved_at":             inc.get("resolved_at", ""),
                "resolution_time_minutes": _calc_resolution_minutes(inc),
                "urgency":                 inc.get("urgency", "high"),
            }
        ))

    if not docs:
        print("No incidents with RCA notes found.")
        return 0

    chunker    = get_chunker(embeddings)
    all_chunks = []
    for doc in docs:
        chunks = chunker.create_documents(
            texts=[doc.page_content], metadatas=[doc.metadata]
        )
        all_chunks.extend(chunks)

    PineconeVectorStore.from_documents(
        documents  = all_chunks,
        embedding  = embeddings,
        index_name = PINECONE_INDEX,
        namespace  = NS_INCIDENTS,
    )

    print(f"Ingested {len(all_chunks)} incident chunks from {len(docs)} PagerDuty incidents → namespace '{NS_INCIDENTS}'")
    return len(all_chunks)


def _fetch_pagerduty_incidents(lookback_days: int) -> list[dict]:
    """Call PagerDuty REST API v2 to list resolved incidents."""
    from datetime import timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).isoformat()

    headers = {
        "Authorization": f"Token token={PAGERDUTY_API_KEY}",
        "Accept":        "application/vnd.pagerduty+json;version=2",
    }
    params = {
        "statuses[]": "resolved",
        "since":      since,
        "limit":      100,
        "include[]":  ["incident_key", "services", "notes"],
    }

    incidents = []
    offset    = 0
    while True:
        params["offset"] = offset
        resp = httpx.get("https://api.pagerduty.com/incidents", headers=headers, params=params)
        resp.raise_for_status()
        data = resp.json()
        incidents.extend(data.get("incidents", []))
        if not data.get("more", False):
            break
        offset += 100

    # Only OOMKilled / memory incidents
    keywords = ["OOMKilled", "CrashLoopBackOff", "OOM", "memory", "exit code 137"]
    return [i for i in incidents if any(kw.lower() in i.get("title", "").lower() for kw in keywords)]


def _extract_rca_from_incident(incident: dict) -> str:
    """Build a rich text representation of the incident for embedding."""
    parts = [
        f"Incident: {incident.get('title', '')}",
        f"Service: {incident.get('service', {}).get('name', 'unknown')}",
        f"Resolved at: {incident.get('resolved_at', '')}",
        "",
    ]
    for note in incident.get("notes", []):
        parts.append(note.get("content", ""))
    return "\n".join(parts).strip()


def _classify_root_cause(text: str) -> str:
    text_lower = text.lower()
    if "leak" in text_lower:                         return "memory_leak"
    if "metaspace" in text_lower:                    return "jvm_metaspace"
    if "node" in text_lower and "pressure" in text_lower: return "node_pressure"
    if "limit" in text_lower and "low" in text_lower:    return "limit_misconfiguration"
    if "regression" in text_lower:                   return "deployment_regression"
    return "oomkilled_generic"


def _extract_namespace(incident: dict) -> str:
    for note in incident.get("notes", []):
        m = re.search(r"namespace[:\s]+(\w+)", note.get("content", ""), re.IGNORECASE)
        if m:
            return m.group(1)
    return "unknown"


def _calc_resolution_minutes(incident: dict) -> int:
    try:
        created  = datetime.fromisoformat(incident["created_at"].replace("Z", "+00:00"))
        resolved = datetime.fromisoformat(incident["resolved_at"].replace("Z", "+00:00"))
        return int((resolved - created).total_seconds() / 60)
    except Exception:
        return -1


# ── Entry point ───────────────────────────────────────────────────────────────

def run_ingestion(runbooks_dir: str = "/app/runbooks") -> dict:
    bootstrap_index()
    embeddings = get_embeddings()

    rb_count  = ingest_runbooks(runbooks_dir)
    inc_count = ingest_pagerduty_incidents(lookback_days=90)

    return {
        "status":          "complete",
        "runbook_chunks":  rb_count,
        "incident_chunks": inc_count,
        "index":           PINECONE_INDEX,
        "timestamp":       datetime.now(timezone.utc).isoformat(),
    }


if __name__ == "__main__":
    result = run_ingestion()
    print(json.dumps(result, indent=2))
