"""
Topology Agent — maintains and queries the live Neo4j dependency graph.
Resolves the causal dependency neighborhood for detected anomalies.
"""
from agents.state import UnifiedSharedState, DependencyContext
from graph.topology import TopologyGraph
import config

_graph: TopologyGraph | None = None


def get_graph() -> TopologyGraph:
    global _graph
    if _graph is None:
        _graph = TopologyGraph()
    return _graph


def topology_agent(state: UnifiedSharedState) -> UnifiedSharedState:
    """
    For each detected anomaly, queries Neo4j for the dependency neighborhood.
    Merges all neighborhoods into a single DependencyContext written to state.
    Skips gracefully if Neo4j is unavailable.
    """
    if not state.anomalies:
        state.topology_summary = "Topology: no anomalies to resolve."
        return state

    try:
        graph = get_graph()
    except Exception as e:
        state.topology_summary = f"Topology: Neo4j unavailable ({e}). Using empty context."
        state.dependency_context = DependencyContext(
            root_service=state.anomalies[0].service,
            nodes=[], edges=[], hop_depth=config.GRAG_HOP_DEPTH
        )
        return state

    # Use the highest-zscore anomaly as the focal service
    focal = max(state.anomalies, key=lambda a: abs(a.zscore))
    root_service = focal.service

    try:
        neighborhood = graph.get_neighborhood(root_service, hops=config.GRAG_HOP_DEPTH)
    except Exception as e:
        neighborhood = {"nodes": [], "edges": []}
        print(f"[topology] Graph query failed: {e}")

    # Also update health metadata for all anomalous services
    for anomaly in state.anomalies:
        try:
            graph.update_service_health(anomaly.service, {
                f"latest_{anomaly.metric}": anomaly.value,
                f"zscore_{anomaly.metric}": anomaly.zscore,
            })
        except Exception:
            pass

    state.dependency_context = DependencyContext(
        root_service=root_service,
        nodes=neighborhood["nodes"],
        edges=neighborhood["edges"],
        hop_depth=config.GRAG_HOP_DEPTH,
    )

    node_names = [n.get("name", "?") for n in neighborhood["nodes"]]
    state.topology_summary = (
        f"Topology: resolved {len(node_names)} nodes and "
        f"{len(neighborhood['edges'])} edges around '{root_service}'."
    )
    print(f"[topology] {state.topology_summary}")
    return state
