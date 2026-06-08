"""
OOMKilled RCA Agent — Home Depot Platform SRE
=============================================
LangGraph-based agent with RAG (Pinecone + Cohere rerank) and Guardrails AI.

Full pipeline:
  PagerDuty webhook
    → InputGuard (schema validation, PII check, NeMo jailbreak detection)
    → LangGraph StateGraph
        [agent node]  Claude decides tools to call
        [tools node]  ToolNode executes: RAG retriever + live MCP calls
        ...loops until end_turn
    → OutputGuard (RCA schema validation, no destructive commands, confidence gate)
    → PagerDuty note posted (or L2 escalation if any guard fails)

What changed and why:
  Raw SDK                          LangGraph
  ─────────────────────────────────────────────────────────────────────
  Manual while loop                StateGraph with nodes + edges
  Custom MCPDispatcher class       ToolNode (handles all tool execution)
  Dict message history             MessagesState (append-only, typed)
  No tracing                       LangSmith traces every node/edge
  No memory between runs           MemorySaver checkpointer (resumable)
  No streaming                     .stream() yields node outputs live
  No interrupt/human-in-loop       interrupt_before=["tools"] supported

Flow:
  PagerDuty webhook → Cloud Run → handle_pagerduty_webhook()
    → build_graph() → graph.invoke()
      → [agent node] Claude decides which tools to call
      → [tools node] ToolNode executes MCP HTTP calls
      → loops back to [agent node] until no more tool calls
      → END — RCA written to PagerDuty

LangSmith traces the full run at https://smith.langchain.com
Set LANGCHAIN_TRACING_V2=true and LANGCHAIN_API_KEY in the pod env.
"""

import json
import os
from datetime import datetime, timezone
from typing import Annotated, Optional

import httpx
import yaml
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import StructuredTool
from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from rag.retrieval.retriever import RCARetriever, build_retriever_tool
from rag.guardrails.guardrails_config import InputGuard, OutputGuard, ConversationGuard

# ── Config ────────────────────────────────────────────────────────────────────

MODEL       = "claude-sonnet-4-6"
SKILLS_FILE = os.path.join(os.path.dirname(__file__), "../skills/oomkilled_rca_skills.yaml")
MCP_CONFIG  = os.path.join(os.path.dirname(__file__), "../k8s/configmaps/mcp-endpoints.yaml")

# LangSmith — set these in the pod env (from K8s Secret) to get full traces
# in the LangSmith dashboard. Every node, edge, and tool call is recorded.
os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
os.environ.setdefault("LANGCHAIN_PROJECT",    "aiops-oomkilled-rca")


# ── Graph state ───────────────────────────────────────────────────────────────
# TypedDict defines the shape of the state that flows through every node.
# add_messages is a reducer — it appends new messages rather than replacing them.
# This is the LangGraph equivalent of manually managing messages = [...] in the
# raw SDK version.

class RCAState(TypedDict):
    messages:    Annotated[list, add_messages]
    incident_id: str
    alert:       dict
    rca_result:  dict


# ── MCP HTTP client ───────────────────────────────────────────────────────────
# Reads the in-cluster HTTP endpoint for each MCP server from the ConfigMap.
# In the raw SDK version this was the MCPDispatcher class — here it's a thin
# client that ToolNode calls transparently.

def _load_mcp_endpoints() -> dict:
    """Parse the ConfigMap YAML to get the mcpServers dict."""
    with open(MCP_CONFIG) as f:
        cm = yaml.safe_load(f)
    return json.loads(cm["data"]["mcp-endpoints.json"])["mcpServers"]


def _load_skill_server_map() -> dict[str, str]:
    """tool_name → server_name mapping from the skills YAML."""
    with open(SKILLS_FILE) as f:
        skills = yaml.safe_load(f)
    return {s["name"]: s["server"] for s in skills["skills"]}


def _call_mcp_http(server_url: str, tool_name: str, tool_input: dict) -> dict:
    """
    POST a tool call to an MCP server running as a GKE pod.
    The server URL is an in-cluster DNS address:
      http://kubernetes-mcp-server.aiops.svc.cluster.local:8080/mcp
    MCP HTTP transport spec: POST /mcp with {tool, input} JSON body.
    """
    payload = {"tool": tool_name, "input": tool_input}
    try:
        resp = httpx.post(f"{server_url}", json=payload, timeout=30.0)
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError as e:
        return {"error": str(e), "tool": tool_name, "server": server_url}


# ── Build LangChain StructuredTools from skills YAML ─────────────────────────
# StructuredTool.from_function() is the LangChain pattern for declaring a tool.
# Each tool gets:
#   - name: matches the skill name in the YAML
#   - description: what Claude reads to decide when to call it (critical for quality)
#   - args_schema: Pydantic model generated from the YAML input_schema
#   - func: closure that calls the right MCP server over HTTP
#
# In the raw SDK version, tools were plain dicts passed in tools=[...].
# Here they are typed, validated, and auto-documented.

_retriever   = RCARetriever()
_input_guard  = InputGuard()
_output_guard = OutputGuard()
_conv_guard   = ConversationGuard()


def build_tools() -> list[StructuredTool]:
    with open(SKILLS_FILE) as f:
        skills_config = yaml.safe_load(f)

    endpoints     = _load_mcp_endpoints()
    server_map    = _load_skill_server_map()
    tools         = []

    for skill in skills_config["skills"]:
        name        = skill["name"]
        description = skill["description"].strip()
        server_name = skill["server"]
        server_url  = endpoints.get(server_name, {}).get("url", "")

        # Dynamically build a Pydantic model from the YAML input_schema.
        # LangChain uses this to validate inputs before calling the tool
        # and to generate the JSON schema Claude sees in the system prompt.
        properties   = skill["input_schema"].get("properties", {})
        required     = skill["input_schema"].get("required", [])
        field_defs   = {}
        annotations  = {}

        for prop_name, prop_schema in properties.items():
            prop_type   = prop_schema.get("type", "string")
            prop_desc   = prop_schema.get("description", "")
            default_val = prop_schema.get("default", ... if prop_name in required else None)
            py_type     = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}.get(prop_type, str)
            annotations[prop_name]  = py_type
            field_defs[prop_name]   = Field(default=default_val, description=prop_desc)

        # Create a dynamic Pydantic model — each skill gets its own typed schema
        args_schema = type(
            f"{name.replace('_', ' ').title().replace(' ', '')}Input",
            (BaseModel,),
            {"__annotations__": annotations, **field_defs}
        )

        # The tool function is a closure over server_url and name
        def make_tool_fn(surl: str, sname: str):
            def tool_fn(**kwargs) -> str:
                result = _call_mcp_http(surl, sname, kwargs)
                return json.dumps(result, default=str)
            tool_fn.__name__ = sname
            return tool_fn

        tools.append(
            StructuredTool.from_function(
                func        = make_tool_fn(server_url, name),
                name        = name,
                description = description,
                args_schema = args_schema,
            )
        )

    # RAG retriever tool — searches Pinecone for similar past incidents + runbooks.
    # Claude calls this FIRST before any kubectl/metrics tool to check if this
    # pattern was seen before. Hybrid search (dense + sparse) + Cohere rerank.
    tools.append(build_retriever_tool(_retriever))

    return tools


# ── LangGraph nodes ───────────────────────────────────────────────────────────

def agent_node(state: RCAState, config: RunnableConfig) -> dict:
    """
    Agent node — the only place Claude is called.
    ChatAnthropic.bind_tools() attaches the tool schemas to the model.
    Claude returns either a final answer or tool_calls — LangGraph reads
    tool_calls off the AIMessage and routes to the tools node automatically
    via the tools_condition edge.

    In the raw SDK version this was the while loop body — checking stop_reason
    and manually routing. Here the graph handles routing declaratively.
    """
    tools  = build_tools()
    model  = ChatAnthropic(model=MODEL, max_tokens=8192).bind_tools(tools)

    with open(SKILLS_FILE) as f:
        skills_config = yaml.safe_load(f)
    system = skills_config["system_prompt"]

    # Prepend SystemMessage if not already in state
    all_messages = state["messages"]
    if not any(isinstance(m, SystemMessage) for m in all_messages):
        all_messages = [SystemMessage(content=system)] + all_messages

    response = model.invoke(all_messages, config)

    return {"messages": [response]}


def build_graph(checkpointer=None) -> StateGraph:
    """
    Build the LangGraph StateGraph.

    Graph structure:
      START → agent → (tools_condition) → tools → agent → ...
                                        ↘ END

    tools_condition is a LangGraph built-in edge function:
      if last AIMessage has tool_calls → go to "tools"
      else → go to END

    MemorySaver checkpointer: persists state between invocations so if
    Cloud Run times out mid-investigation, the next invocation resumes
    from the last completed node instead of starting over.
    """
    tools    = build_tools()
    tool_node = ToolNode(tools)   # handles ALL tool execution — no custom dispatcher needed

    graph = StateGraph(RCAState)

    graph.add_node("agent", agent_node)
    graph.add_node("tools", tool_node)

    graph.add_edge(START,   "agent")
    graph.add_conditional_edges("agent", tools_condition)  # routes to tools or END
    graph.add_edge("tools", "agent")                       # always loop back after tools

    return graph.compile(checkpointer=checkpointer)


# ── PagerDuty webhook handler ─────────────────────────────────────────────────

def handle_pagerduty_webhook(event: dict) -> dict:
    """
    Entry point for Cloud Run / GKE pod webhook invocation.
    Extracts alert context from the PagerDuty webhook, builds the initial
    HumanMessage, and invokes the graph.

    thread_id: set to incident_id so MemorySaver checkpoints are keyed
    per-incident — parallel incidents get isolated state.
    """
    messages = event.get("messages", [])
    if not messages:
        return {"status": "no_messages", "skipped": True}

    for msg in messages:
        if msg.get("event") not in ("incident.triggered", "incident.reopened"):
            continue

        incident    = msg.get("incident", {})
        incident_id = incident.get("id")
        title       = incident.get("title", "")

        if not any(kw in title for kw in ("OOMKilled", "CrashLoopBackOff", "OOM", "memory")):
            continue

        details     = incident.get("body", {}).get("details", {})
        alert       = {
            "incident_id":  incident_id,
            "title":        title,
            "service_name": details.get("service_name", "unknown"),
            "namespace":    details.get("namespace", "webapp"),
            "pod_name":     details.get("pod_name", ""),
            "cluster":      details.get("cluster", "prod-webapp-gke"),
            "node_name":    details.get("node_name", ""),
            "event_time":   details.get("event_time", datetime.now(timezone.utc).isoformat()),
            "exit_code":    details.get("exit_code", "137"),
        }

        # ── Input guardrails ──────────────────────────────────────────────────
        is_valid, error = _input_guard.validate(alert)
        if not is_valid:
            print(f"[InputGuard] BLOCKED — {error}")
            return {"status": "blocked_by_input_guard", "incident_id": incident_id, "reason": error}

        is_safe, block_reason = _conv_guard.check_input(title)
        if not is_safe:
            print(f"[ConversationGuard] BLOCKED — {block_reason}")
            return {"status": "blocked_by_nemo_rails", "incident_id": incident_id, "reason": block_reason}

        initial_message = HumanMessage(content=f"""
PagerDuty incident {incident_id} fired: {title}

Alert context:
{json.dumps(alert, indent=2)}

Start by calling search_past_incidents to check if this pattern was seen before.
Then investigate the live pod state, memory metrics, logs, and traces.
When you have determined the root cause, output a JSON block with keys:
root_cause, confidence, evidence (list), immediate_fix, permanent_fix,
is_recurring, is_regression. Then post the full RCA to PagerDuty.
""")

        # MemorySaver: each incident gets its own thread so parallel incidents
        # don't share state. In production swap for PostgresSaver (Cloud SQL).
        checkpointer = MemorySaver()
        graph        = build_graph(checkpointer=checkpointer)
        config       = RunnableConfig(configurable={"thread_id": incident_id})

        print(f"\nInvoking RCA graph — incident: {incident_id}, service: {alert['service_name']}")

        # .stream() yields each node's output as it completes — useful for
        # real-time progress logging. Use .invoke() if you only need the final state.
        final_state = None
        for step in graph.stream(
            {"messages": [initial_message], "incident_id": incident_id, "alert": alert, "rca_result": {}},
            config=config,
            stream_mode="values",
        ):
            node_name = list(step.keys())[-1] if step else "unknown"
            print(f"  [Graph step] node={node_name}")
            final_state = step

        last_message = final_state["messages"][-1] if final_state else None
        rca_text     = last_message.content if last_message else ""

        # ── Output guardrails ─────────────────────────────────────────────────
        is_valid, validated_rca, error = _output_guard.validate(rca_text)
        if not is_valid:
            print(f"[OutputGuard] FAILED — {error} — escalating to L2")
            return {
                "status":      "escalated",
                "incident_id": incident_id,
                "reason":      error,
                "raw_rca":     rca_text,
            }

        return {
            "status":      "complete",
            "incident_id": incident_id,
            "rca_summary": rca_text,
            "confidence":  validated_rca.confidence if validated_rca else None,
        }

    return {"status": "no_matching_incidents"}


# ── Local test harness ────────────────────────────────────────────────────────

if __name__ == "__main__":
    mock_webhook = {
        "messages": [{
            "event": "incident.triggered",
            "incident": {
                "id": "P1A2B3C",
                "title": "OOMKilled: cart-service (webapp) — exit code 137",
                "body": {
                    "details": {
                        "service_name": "cart-service",
                        "namespace":    "webapp",
                        "pod_name":     "cart-service-7d9f8b-xk2pq",
                        "cluster":      "prod-webapp-gke",
                        "node_name":    "gke-prod-pool-us-central1-a-abc123",
                        "event_time":   "2026-06-08T14:23:00Z",
                        "exit_code":    "137",
                    }
                }
            }
        }]
    }

    result = handle_pagerduty_webhook(mock_webhook)
    print("\nFinal result:")
    print(json.dumps(result, default=str, indent=2))
