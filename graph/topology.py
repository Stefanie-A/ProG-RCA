"""
Live Neo4j dependency graph management.
Maintains service topology and exposes causal neighborhood queries.
"""
from typing import Optional
from neo4j import GraphDatabase
import config


class TopologyGraph:
    """
    Wraps Neo4j driver. Nodes = microservices, edges = call dependencies.
    """

    def __init__(self):
        self.driver = GraphDatabase.driver(
            config.NEO4J_URI,
            auth=(config.NEO4J_USER, config.NEO4J_PASSWORD)
        )

    def close(self):
        self.driver.close()

    # ------------------------------------------------------------------
    # Graph population
    # ------------------------------------------------------------------

    def upsert_service(self, name: str, metadata: Optional[dict] = None):
        with self.driver.session() as session:
            session.run(
                "MERGE (s:Service {name: $name}) SET s += $meta",
                name=name, meta=metadata or {}
            )

    def upsert_dependency(self, caller: str, callee: str, weight: float = 1.0):
        """Create or update a CALLS relationship between two services."""
        with self.driver.session() as session:
            session.run(
                """
                MERGE (a:Service {name: $caller})
                MERGE (b:Service {name: $callee})
                MERGE (a)-[r:CALLS]->(b)
                SET r.weight = $weight
                """,
                caller=caller, callee=callee, weight=weight
            )

    def upsert_dependency_with_traffic(self, caller: str, callee: str, traffic_rps: float):
        """Update edge with observed traffic rate from Prometheus."""
        with self.driver.session() as session:
            session.run(
                """
                MERGE (a:Service {name: $caller})
                MERGE (b:Service {name: $callee})
                MERGE (a)-[r:CALLS]->(b)
                SET r.traffic_rps = $rps,
                    r.weight = CASE WHEN $rps > 100 THEN 2.0
                                    WHEN $rps > 10  THEN 1.5
                                    ELSE 1.0 END,
                    r.last_updated = datetime()
                """,
                caller=caller, callee=callee, rps=traffic_rps
            )

    def update_service_health(self, name: str, health: dict):
        """Persist latest health snapshot onto the node."""
        with self.driver.session() as session:
            session.run(
                "MATCH (s:Service {name: $name}) SET s += $health",
                name=name, health=health
            )

    # ------------------------------------------------------------------
    # Neighborhood queries (used by G-RAG)
    # ------------------------------------------------------------------

    def get_neighborhood(self, service: str, hops: int = config.GRAG_HOP_DEPTH) -> dict:
        """
        Return all nodes and edges within `hops` of the given service.
        This is the causal dependency neighborhood fed into G-RAG.
        """
        with self.driver.session() as session:
            result = session.run(
                f"""
                MATCH path = (s:Service {{name: $service}})-[*1..{hops}]-(neighbor)
                RETURN nodes(path) AS nodes, relationships(path) AS rels
                """,
                service=service
            )
            nodes_seen = {}
            edges = []
            for record in result:
                for node in record["nodes"]:
                    nid = node.element_id
                    if nid not in nodes_seen:
                        nodes_seen[nid] = dict(node)
                for rel in record["rels"]:
                    edges.append({
                        "from": rel.start_node["name"],
                        "to": rel.end_node["name"],
                        "type": rel.type,
                        "weight": rel.get("weight", 1.0),
                        "traffic_rps": rel.get("traffic_rps", 0.0),
                    })
            return {
                "nodes": list(nodes_seen.values()),
                "edges": edges,
            }

    def get_upstream_services(self, service: str) -> list[str]:
        """Services that call the given service (potential fault propagators)."""
        with self.driver.session() as session:
            result = session.run(
                "MATCH (upstream:Service)-[:CALLS]->(s:Service {name: $service}) RETURN upstream.name AS name",
                service=service
            )
            return [r["name"] for r in result]

    def get_downstream_services(self, service: str) -> list[str]:
        """Services called by the given service (blast radius)."""
        with self.driver.session() as session:
            result = session.run(
                "MATCH (s:Service {name: $service})-[:CALLS]->(downstream:Service) RETURN downstream.name AS name",
                service=service
            )
            return [r["name"] for r in result]

    def get_all_services(self) -> list[str]:
        with self.driver.session() as session:
            result = session.run("MATCH (s:Service) RETURN s.name AS name")
            return [r["name"] for r in result]

    # ------------------------------------------------------------------
    # Bootstrap sample topology
    # ------------------------------------------------------------------

    def seed_sample_topology(self):
        """Seed a representative microservice topology for demo purposes."""
        services = [
            ("api-gateway", {"tier": "edge"}),
            ("auth-service", {"tier": "platform"}),
            ("order-service", {"tier": "business"}),
            ("inventory-service", {"tier": "business"}),
            ("payment-service", {"tier": "business"}),
            ("notification-service", {"tier": "platform"}),
            ("database-proxy", {"tier": "data"}),
        ]
        for name, meta in services:
            self.upsert_service(name, meta)

        dependencies = [
            ("api-gateway", "auth-service"),
            ("api-gateway", "order-service"),
            ("order-service", "inventory-service"),
            ("order-service", "payment-service"),
            ("order-service", "database-proxy"),
            ("payment-service", "database-proxy"),
            ("payment-service", "notification-service"),
            ("inventory-service", "database-proxy"),
        ]
        for caller, callee in dependencies:
            self.upsert_dependency(caller, callee)

        print("[topology] Sample topology seeded.")
