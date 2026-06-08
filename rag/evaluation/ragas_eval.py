"""
RAG Evaluation Pipeline — RAGAS
================================
Evaluates retrieval and generation quality using RAGAS metrics.
Run after every Pinecone re-ingestion or Claude model upgrade to detect
quality regressions before they hit production.

RAGAS metrics explained:
  faithfulness        — Are all claims in the RCA grounded in the retrieved context?
                        Score < 0.8 means Claude is hallucinating facts not in the docs.
  answer_relevancy    — Does the RCA answer the actual question (what caused the OOM)?
                        Score < 0.8 means the RCA is generic or off-topic.
  context_precision   — Of the retrieved chunks, how many were actually useful?
                        Score < 0.7 means the retriever is surfacing irrelevant docs.
  context_recall      — Did the retriever surface ALL the context needed to answer?
                        Score < 0.7 means relevant runbooks are being missed.
  answer_correctness  — Does the RCA match the ground-truth root cause?
                        Requires a golden dataset (eval_dataset.yaml).

Production gate: CI/CD blocks promotion to prod if any metric drops > 10%
from the baseline recorded in eval_dataset.yaml.

Run schedule: nightly after ingestion CronJob completes.
Results exported to LangSmith + Cloud Monitoring custom metric.
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import yaml
from datasets import Dataset
from langchain_anthropic import ChatAnthropic
from langchain_openai import OpenAIEmbeddings
from ragas import evaluate
from ragas.llm import LangchainLLMWrapper
from ragas.embeddings import LangchainEmbeddingsWrapper
from ragas.metrics import (
    answer_correctness,
    answer_relevancy,
    context_precision,
    context_recall,
    faithfulness,
)

from rag.retrieval.retriever import RCARetriever

# ── Config ────────────────────────────────────────────────────────────────────

EVAL_DATASET_PATH = Path(__file__).parent / "eval_dataset.yaml"
BASELINE_PATH     = Path(__file__).parent / "baseline_scores.json"
REGRESSION_THRESHOLD = 0.10   # alert if any metric drops > 10% from baseline

# LangSmith — RAGAS uses the same tracing env vars
os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
os.environ.setdefault("LANGCHAIN_PROJECT",    "aiops-rag-evaluation")


# ── Load golden dataset ───────────────────────────────────────────────────────

def load_eval_dataset() -> list[dict]:
    """
    Golden dataset: curated (question, ground_truth, contexts) triplets.
    Built by SREs reviewing past incidents and writing canonical answers.
    See eval_dataset.yaml for the format.
    """
    with open(EVAL_DATASET_PATH) as f:
        return yaml.safe_load(f)["eval_cases"]


# ── Run retrieval for each eval case ─────────────────────────────────────────

def build_ragas_dataset(eval_cases: list[dict]) -> Dataset:
    """
    For each eval case:
      1. Run the retriever with the case's query and metadata filters
      2. Run the LLM to generate an answer from the retrieved context
      3. Bundle (question, answer, contexts, ground_truth) for RAGAS
    """
    retriever = RCARetriever()
    llm       = ChatAnthropic(model="claude-sonnet-4-6", max_tokens=2048)

    questions     = []
    answers       = []
    contexts_list = []
    ground_truths = []

    for case in eval_cases:
        query        = case["question"]
        service_name = case.get("service_name")
        namespace    = case.get("namespace")
        ground_truth = case["ground_truth"]

        # Retrieve context using the production retriever
        docs = retriever.retrieve(
            query        = query,
            service_name = service_name,
            namespace    = namespace,
            top_k        = 5,
        )
        context_texts = [doc.page_content for doc in docs]

        # Generate answer using Claude with retrieved context
        context_block = "\n\n".join(context_texts) if context_texts else "No context found."
        prompt = f"""Based on the following retrieved context, answer the question.

Context:
{context_block}

Question: {query}

Answer with specific technical details from the context."""

        response = llm.invoke(prompt)
        answer   = response.content

        questions.append(query)
        answers.append(answer)
        contexts_list.append(context_texts)
        ground_truths.append(ground_truth)

    return Dataset.from_dict({
        "question":     questions,
        "answer":       answers,
        "contexts":     contexts_list,
        "ground_truth": ground_truths,
    })


# ── Run RAGAS evaluation ──────────────────────────────────────────────────────

def run_evaluation() -> dict:
    """
    Full RAGAS evaluation run.
    Returns metric scores and regression flags vs baseline.
    """
    print("Loading eval dataset...")
    eval_cases = load_eval_dataset()
    print(f"Running evaluation on {len(eval_cases)} cases...")

    dataset = build_ragas_dataset(eval_cases)

    # RAGAS uses its own LLM for metric computation (faithfulness, relevancy)
    # We wrap ChatAnthropic so RAGAS uses Claude instead of OpenAI for judging
    judge_llm = LangchainLLMWrapper(
        ChatAnthropic(model="claude-sonnet-4-6", max_tokens=1024)
    )
    judge_embeddings = LangchainEmbeddingsWrapper(
        OpenAIEmbeddings(model="text-embedding-3-large")
    )

    result = evaluate(
        dataset    = dataset,
        metrics    = [
            faithfulness,
            answer_relevancy,
            context_precision,
            context_recall,
            answer_correctness,
        ],
        llm        = judge_llm,
        embeddings = judge_embeddings,
        raise_exceptions = False,
    )

    scores = {
        "faithfulness":       round(float(result["faithfulness"]),       4),
        "answer_relevancy":   round(float(result["answer_relevancy"]),   4),
        "context_precision":  round(float(result["context_precision"]),  4),
        "context_recall":     round(float(result["context_recall"]),     4),
        "answer_correctness": round(float(result["answer_correctness"]), 4),
    }

    regressions = _check_regressions(scores)
    timestamp   = datetime.now(timezone.utc).isoformat()

    output = {
        "timestamp":   timestamp,
        "scores":      scores,
        "regressions": regressions,
        "passed":      len(regressions) == 0,
        "eval_cases":  len(eval_cases),
    }

    _save_results(output)
    _print_report(output)

    return output


# ── Regression detection ──────────────────────────────────────────────────────

def _check_regressions(scores: dict) -> list[dict]:
    """Compare current scores against baseline. Flag drops > REGRESSION_THRESHOLD."""
    if not BASELINE_PATH.exists():
        print("No baseline found — saving current scores as baseline.")
        BASELINE_PATH.write_text(json.dumps(scores, indent=2))
        return []

    baseline   = json.loads(BASELINE_PATH.read_text())
    regressions = []

    for metric, score in scores.items():
        baseline_score = baseline.get(metric, 0)
        drop           = baseline_score - score
        if drop > REGRESSION_THRESHOLD:
            regressions.append({
                "metric":    metric,
                "baseline":  baseline_score,
                "current":   score,
                "drop":      round(drop, 4),
            })

    return regressions


def _save_results(output: dict) -> None:
    results_path = Path(__file__).parent / "eval_results_latest.json"
    results_path.write_text(json.dumps(output, indent=2))
    print(f"Results saved to {results_path}")


def _print_report(output: dict) -> None:
    print(f"\n{'='*55}")
    print(f"RAGAS Evaluation Report — {output['timestamp']}")
    print(f"{'='*55}")
    print(f"{'Metric':<25} {'Score':>8}  {'Status'}")
    print(f"{'-'*55}")

    regression_metrics = {r["metric"] for r in output["regressions"]}
    for metric, score in output["scores"].items():
        status = "REGRESSION" if metric in regression_metrics else "OK"
        flag   = "⚠" if status == "REGRESSION" else "✓"
        print(f"{metric:<25} {score:>8.4f}  {flag} {status}")

    print(f"\nOverall: {'PASSED' if output['passed'] else 'FAILED — regression detected'}")
    if output["regressions"]:
        print("\nRegressions:")
        for r in output["regressions"]:
            print(f"  {r['metric']}: {r['baseline']:.4f} → {r['current']:.4f} (drop: {r['drop']:.4f})")


if __name__ == "__main__":
    result = run_evaluation()
    exit(0 if result["passed"] else 1)
