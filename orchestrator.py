"""
LangGraph orchestration — three-tier agent pipeline with Unified Shared State.

Flow:
  watchman_node -> topology_node -> forensics_node -> END
                       |
                  (no anomalies) -> END (short-circuit)
"""
import uuid
from datetime import datetime
from typing import Any

from langgraph.graph import StateGraph, END

from agents.state import UnifiedSharedState
from agents.watchman import watchman_agent
from agents.topology_agent import topology_agent
from agents.forensics import forensics_agent


# ---------------------------------------------------------------------------
# LangGraph node wrappers
# LangGraph passes state as a dict; we convert to/from our Pydantic model.
# ---------------------------------------------------------------------------

def _to_dict(state: UnifiedSharedState) -> dict:
    return state.model_dump()

def _from_dict(d: dict) -> UnifiedSharedState:
    return UnifiedSharedState.model_validate(d)


def watchman_node(state: dict) -> dict:
    result = watchman_agent(_from_dict(state))
    return _to_dict(result)

def topology_node(state: dict) -> dict:
    result = topology_agent(_from_dict(state))
    return _to_dict(result)

def forensics_node(state: dict) -> dict:
    result = forensics_agent(_from_dict(state))
    return _to_dict(result)


def should_continue(state: dict) -> str:
    """Route: skip topology+forensics if watchman found nothing."""
    anomalies = state.get("anomalies", [])
    return "topology" if anomalies else END


# ---------------------------------------------------------------------------
# Build the graph
# ---------------------------------------------------------------------------

def build_graph() -> Any:
    builder = StateGraph(dict)

    builder.add_node("watchman", watchman_node)
    builder.add_node("topology", topology_node)
    builder.add_node("forensics", forensics_node)

    builder.set_entry_point("watchman")
    builder.add_conditional_edges("watchman", should_continue, {
        "topology": "topology",
        END: END,
    })
    builder.add_edge("topology", "forensics")
    builder.add_edge("forensics", END)

    return builder.compile()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_graph = None

def get_compiled_graph():
    global _graph
    if _graph is None:
        _graph = build_graph()
    return _graph


def run_rca_cycle() -> UnifiedSharedState:
    """Execute one full RCA cycle and return the final state."""
    initial = UnifiedSharedState(
        cycle_id=str(uuid.uuid4())[:8],
        started_at=datetime.utcnow(),
    )
    graph = get_compiled_graph()
    final_dict = graph.invoke(_to_dict(initial))
    return _from_dict(final_dict)
