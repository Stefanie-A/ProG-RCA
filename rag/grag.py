"""
Graph-Augmented Retrieval (G-RAG) — improved.

Changes over v1:
  - Edges scored by traffic weight + anomaly z-score correlation
  - Snippets ranked by causal relevance before truncation
  - Propagation path tracing (upstream fault chain)
  - Historical failure pattern snippets from feedback store
"""
from typing import Optional
from agents.state import AnomalySignal, DependencyContext
import config


class GRAGRetriever:

    def retrieve(
        self,
        anomalies: list[AnomalySignal],
        dep_context: Optional[DependencyContext],
        correlated_logs: Optional[list[dict]] = None,
        past_cases: Optional[list] = None,   # list[FeedbackRecord]
    ) -> list[str]:
        """
        Returns ranked causal context snippets for the Forensics LLM.
        Snippets are scored and ordered by causal relevance.
        """
        scored: list[tuple[float, str]] = []

        anomalous_services = {a.service: a for a in anomalies}

        # 1. Anomaly signals — scored by absolute z-score
        for a in anomalies:
            score = min(abs(a.zscore) / 10.0, 1.0)
            scored.append((score, (
                f"[ANOMALY] Service '{a.service}' — metric '{a.metric}' "
                f"value={a.value:.2f}, z-score={a.zscore:.2f} "
                f"at {a.timestamp.isoformat()}"
                + (f" | trace={a.trace_id}" if a.trace_id else "")
            )))

        if dep_context:
            # 2. Topology overview
            node_names = [n.get("name", "?") for n in dep_context.nodes]
            scored.append((0.7, (
                f"[TOPOLOGY] Neighborhood of '{dep_context.root_service}' "
                f"(depth={dep_context.hop_depth}): {', '.join(node_names)}"
            )))

            # 3. Edges — scored by traffic weight and anomaly involvement
            for edge in dep_context.edges:
                edge_score = self._score_edge(edge, anomalous_services)
                direction = self._edge_direction(edge, anomalous_services)
                scored.append((edge_score, (
                    f"[DEPENDENCY:{direction}] '{edge['from']}' -> '{edge['to']}' "
                    f"weight={edge.get('weight', 1.0):.2f} "
                    f"traffic={edge.get('traffic_rps', 'unknown')}"
                )))

            # 4. Propagation path — trace fault chain through graph
            for path_snippet in self._trace_propagation_paths(anomalies, dep_context):
                scored.append((0.9, path_snippet))

        # 5. Correlated logs — scored by severity
        if correlated_logs:
            level_score = {"ERROR": 1.0, "WARN": 0.7, "INFO": 0.3}
            for log in correlated_logs[:15]:
                s = level_score.get(log.get("level", "INFO"), 0.3)
                scored.append((s, (
                    f"[LOG:{log.get('level','INFO')}] {log.get('service','')} — "
                    f"{log.get('message','')} (trace={log.get('trace_id','')})"
                )))

        # 6. Historical similar cases from feedback store
        if past_cases:
            for i, case in enumerate(past_cases[:3]):
                h = case.hypothesis
                if h:
                    scored.append((0.85, (
                        f"[PAST_CASE:{i+1}] Similar anomaly pattern previously resolved: "
                        f"Root cause was '{h.root_cause}'. "
                        f"Affected: {', '.join(h.affected_services)}. "
                        f"Fix: {h.remediations[0] if h.remediations else 'N/A'}"
                    )))

        # Sort by score descending, take top MAX_NODES snippets
        scored.sort(key=lambda x: x[0], reverse=True)
        return [snippet for _, snippet in scored[:config.GRAG_MAX_NODES]]

    def _score_edge(self, edge: dict, anomalous_services: dict) -> float:
        """
        Score an edge by how directly it connects to anomalous services
        and by its traffic weight.
        """
        base = 0.3
        weight = float(edge.get("weight", 1.0))
        traffic = float(edge.get("traffic_rps", 0) or 0)

        # Boost if either endpoint is anomalous
        if edge["from"] in anomalous_services:
            base += 0.4 + min(abs(anomalous_services[edge["from"]].zscore) / 20.0, 0.2)
        if edge["to"] in anomalous_services:
            base += 0.4 + min(abs(anomalous_services[edge["to"]].zscore) / 20.0, 0.2)

        # Normalize traffic contribution
        traffic_boost = min(traffic / 1000.0, 0.1) if traffic > 0 else 0.0

        return min(base + weight * 0.05 + traffic_boost, 1.0)

    def _edge_direction(self, edge: dict, anomalous_services: dict) -> str:
        """Label edge direction relative to fault."""
        if edge["to"] in anomalous_services:
            return "UPSTREAM"    # caller -> anomalous callee
        if edge["from"] in anomalous_services:
            return "DOWNSTREAM"  # anomalous caller -> dependency
        return "LATERAL"

    def _trace_propagation_paths(
        self,
        anomalies: list[AnomalySignal],
        dep_context: DependencyContext,
    ) -> list[str]:
        """
        Identify likely fault propagation chains by walking the edge graph
        from each anomalous service and building path descriptions.
        """
        paths = []
        anomalous = {a.service for a in anomalies}

        # Build adjacency for quick lookup
        callers: dict[str, list[str]] = {}
        callees: dict[str, list[str]] = {}
        for edge in dep_context.edges:
            callers.setdefault(edge["to"], []).append(edge["from"])
            callees.setdefault(edge["from"], []).append(edge["to"])

        for svc in anomalous:
            # Upstream chain: who calls this service?
            upstream = callers.get(svc, [])
            if upstream:
                paths.append(
                    f"[PROPAGATION] Fault in '{svc}' may have been triggered by "
                    f"upstream callers: {', '.join(upstream)}"
                )
            # Downstream blast radius
            downstream = callees.get(svc, [])
            if downstream:
                paths.append(
                    f"[BLAST_RADIUS] Fault in '{svc}' may degrade downstream: "
                    f"{', '.join(downstream)}"
                )

        return paths
