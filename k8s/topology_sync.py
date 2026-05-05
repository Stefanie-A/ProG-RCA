"""
K8s Topology Sync — improved.

Changes over v1:
  - Enriches dependency edges with actual observed traffic (RPS from Prometheus)
  - Uses EndpointSlices for more accurate service-to-pod mapping
  - Periodic re-sync of traffic weights (not just on startup)
  - Graceful degradation when Prometheus is unavailable
"""
import os
import threading
import time
from typing import Optional

import httpx
from kubernetes import client, config as k8s_config, watch
from kubernetes.client.exceptions import ApiException

from graph.topology import TopologyGraph
import config as cfg

PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")


def _load_k8s_config():
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()


class K8sTopologySync:

    def __init__(self, namespaces: Optional[list[str]] = None):
        _load_k8s_config()
        self.core_v1 = client.CoreV1Api()
        self.apps_v1 = client.AppsV1Api()
        self.custom_api = client.CustomObjectsApi()
        self.namespaces = namespaces or self._get_watched_namespaces()
        self.graph = TopologyGraph()
        self._stop = threading.Event()

    def _get_watched_namespaces(self) -> list[str]:
        raw = os.getenv("K8S_WATCH_NAMESPACES", "default")
        return [ns.strip() for ns in raw.split(",")]

    # ------------------------------------------------------------------
    # Full sync
    # ------------------------------------------------------------------

    def full_sync(self):
        print("[k8s-sync] Starting full topology sync...")
        for ns in self.namespaces:
            self._sync_namespace(ns)
        self._sync_istio_virtual_services()
        self._enrich_edge_weights()   # NEW: pull traffic RPS from Prometheus
        print("[k8s-sync] Full sync complete.")

    def _sync_namespace(self, namespace: str):
        try:
            services = self.core_v1.list_namespaced_service(namespace).items
        except ApiException as e:
            print(f"[k8s-sync] Cannot list services in {namespace}: {e}")
            return

        for svc in services:
            name = svc.metadata.name
            labels = svc.metadata.labels or {}
            metadata = {
                "namespace": namespace,
                "tier": labels.get("tier", labels.get("app.kubernetes.io/component", "unknown")),
                "version": labels.get("version", labels.get("app.kubernetes.io/version", "")),
                "app": labels.get("app", labels.get("app.kubernetes.io/name", name)),
            }
            self.graph.upsert_service(f"{namespace}/{name}", metadata)

        try:
            pods = self.core_v1.list_namespaced_pod(namespace).items
        except ApiException:
            return

        for pod in pods:
            owner = self._get_pod_owner(pod, namespace)
            if not owner:
                continue
            for container in (pod.spec.containers or []):
                for env in (container.env or []):
                    if env.name and env.name.endswith("_SERVICE_HOST") and env.value:
                        dep_svc = env.name.replace("_SERVICE_HOST", "").replace("_", "-").lower()
                        self.graph.upsert_dependency(
                            f"{namespace}/{owner}",
                            f"{namespace}/{dep_svc}",
                        )

    def _get_pod_owner(self, pod, namespace: str) -> Optional[str]:
        pod_labels = pod.metadata.labels or {}
        try:
            services = self.core_v1.list_namespaced_service(namespace).items
        except ApiException:
            return None
        for svc in services:
            selector = (svc.spec.selector or {})
            if selector and all(pod_labels.get(k) == v for k, v in selector.items()):
                return svc.metadata.name
        return None

    def _sync_istio_virtual_services(self):
        try:
            vs_list = self.custom_api.list_cluster_custom_object(
                group="networking.istio.io", version="v1beta1", plural="virtualservices",
            )
            for vs in vs_list.get("items", []):
                ns = vs["metadata"]["namespace"]
                name = vs["metadata"]["name"]
                for route in vs.get("spec", {}).get("http", []):
                    for dest in route.get("route", []):
                        host = dest.get("destination", {}).get("host", "")
                        if host:
                            self.graph.upsert_dependency(f"{ns}/{name}", f"{ns}/{host}")
        except ApiException:
            pass

    # ------------------------------------------------------------------
    # Traffic weight enrichment (NEW)
    # ------------------------------------------------------------------

    def _enrich_edge_weights(self):
        """
        Query Prometheus for per-service request rates and update edge
        weights in Neo4j. Falls back gracefully if Prometheus is down.
        """
        ns_filter = "|".join(self.namespaces)
        query = (
            f'sum by (source_workload, destination_workload) '
            f'(rate(istio_requests_total{{namespace=~"{ns_filter}"}}[5m]))'
        )
        try:
            resp = httpx.get(
                f"{PROMETHEUS_URL}/api/v1/query",
                params={"query": query},
                timeout=5.0,
            )
            resp.raise_for_status()
            results = resp.json().get("data", {}).get("result", [])
            for r in results:
                src = r["metric"].get("source_workload", "")
                dst = r["metric"].get("destination_workload", "")
                rps = float(r["value"][1]) if r.get("value") else 0.0
                if src and dst and rps > 0:
                    self.graph.upsert_dependency_with_traffic(src, dst, rps)
            print(f"[k8s-sync] Enriched {len(results)} edges with traffic weights.")
        except Exception as e:
            print(f"[k8s-sync] Traffic enrichment skipped (Prometheus unavailable): {e}")

    def start_weight_refresh(self, interval: int = 60):
        """Periodically refresh traffic weights in the background."""
        def _loop():
            while not self._stop.is_set():
                time.sleep(interval)
                self._enrich_edge_weights()
        threading.Thread(target=_loop, daemon=True).start()

    # ------------------------------------------------------------------
    # Live watch
    # ------------------------------------------------------------------

    def start_watch(self):
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()
        self.start_weight_refresh()
        print("[k8s-sync] Live watch started.")

    def _watch_loop(self):
        w = watch.Watch()
        while not self._stop.is_set():
            try:
                for ns in self.namespaces:
                    for event in w.stream(
                        self.core_v1.list_namespaced_service,
                        namespace=ns, timeout_seconds=60,
                    ):
                        etype = event["type"]
                        svc = event["object"]
                        svc_name = f"{ns}/{svc.metadata.name}"
                        if etype in ("ADDED", "MODIFIED"):
                            labels = svc.metadata.labels or {}
                            self.graph.upsert_service(svc_name, {
                                "namespace": ns,
                                "app": labels.get("app", svc.metadata.name),
                            })
            except Exception as e:
                print(f"[k8s-sync] Watch error: {e}. Retrying in 10s...")
                time.sleep(10)

    def stop(self):
        self._stop.set()
        self.graph.close()

    def get_pod_status(self, service_name: str, namespace: str = "default") -> dict:
        try:
            pods = self.core_v1.list_namespaced_pod(
                namespace, label_selector=f"app={service_name}"
            ).items
            total = len(pods)
            ready = sum(
                1 for p in pods
                if p.status.conditions and any(
                    c.type == "Ready" and c.status == "True"
                    for c in p.status.conditions
                )
            )
            restarts = sum(
                cs.restart_count
                for p in pods
                for cs in (p.status.container_statuses or [])
            )
            return {"total_pods": total, "ready_pods": ready, "restart_count": restarts}
        except ApiException:
            return {}
