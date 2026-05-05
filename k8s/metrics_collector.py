"""
Prometheus metrics collector — scrapes real metrics from a Prometheus instance
and feeds them into the TelemetryStore, replacing the synthetic emitters.

Metrics collected per service:
  - latency_ms        (histogram p99 from http_request_duration_seconds)
  - error_rate        (rate of 5xx responses)
  - cpu_percent       (container_cpu_usage_seconds_total)
  - memory_percent    (container_memory_working_set_bytes)
  - request_rate      (rate of total requests)
"""
import os
import time
import threading
from typing import Optional

import httpx

from telemetry.ingestion import TelemetryStore
import config as cfg


PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
SCRAPE_INTERVAL = int(os.getenv("SCRAPE_INTERVAL_SECONDS", "10"))


class PrometheusCollector:
    """
    Polls Prometheus for per-service metrics and writes them into
    the shared TelemetryStore so the Watchman agent can analyze them.
    """

    def __init__(self, store: TelemetryStore, namespaces: Optional[list[str]] = None):
        self.store = store
        self.namespaces = namespaces or ["default"]
        self.base_url = PROMETHEUS_URL
        self._stop = threading.Event()

    def _query(self, promql: str) -> list[dict]:
        """Execute an instant PromQL query, return result list."""
        try:
            resp = httpx.get(
                f"{self.base_url}/api/v1/query",
                params={"query": promql},
                timeout=5.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("data", {}).get("result", [])
        except Exception as e:
            print(f"[prometheus] Query failed ({promql[:60]}...): {e}")
            return []

    def _ns_filter(self) -> str:
        """Build a PromQL namespace filter."""
        ns_list = "|".join(self.namespaces)
        return f'namespace=~"{ns_list}"'

    def collect_once(self):
        """Run one full scrape cycle across all metric types."""
        ns = self._ns_filter()

        queries = {
            "latency_ms": (
                f'histogram_quantile(0.99, sum by (service, le) '
                f'(rate(http_request_duration_seconds_bucket{{{ns}}}[1m]))) * 1000'
            ),
            "error_rate": (
                f'sum by (service) (rate(http_requests_total{{{ns},status=~"5.."}}[1m])) / '
                f'sum by (service) (rate(http_requests_total{{{ns}}}[1m]))'
            ),
            "cpu_percent": (
                f'sum by (pod) (rate(container_cpu_usage_seconds_total{{{ns}}}[1m])) * 100'
            ),
            "memory_percent": (
                f'sum by (pod) (container_memory_working_set_bytes{{{ns}}}) / '
                f'sum by (pod) (container_spec_memory_limit_bytes{{{ns}}} > 0) * 100'
            ),
            "request_rate": (
                f'sum by (service) (rate(http_requests_total{{{ns}}}[1m]))'
            ),
        }

        for metric_name, promql in queries.items():
            results = self._query(promql)
            for result in results:
                labels = result.get("metric", {})
                # Prefer 'service' label, fall back to 'pod' stripped of suffix
                service = (
                    labels.get("service")
                    or labels.get("app")
                    or self._pod_to_service(labels.get("pod", "unknown"))
                )
                try:
                    value = float(result["value"][1])
                    if value != value:  # NaN check
                        continue
                    self.store.record_metric(service, metric_name, value)
                except (KeyError, ValueError, IndexError):
                    continue

    def _pod_to_service(self, pod_name: str) -> str:
        """Strip ReplicaSet hash suffix from pod name to get service name."""
        parts = pod_name.rsplit("-", 2)
        return parts[0] if len(parts) >= 3 else pod_name

    def start(self):
        """Start background scrape loop."""
        def _loop():
            print(f"[prometheus] Collector started (interval={SCRAPE_INTERVAL}s, url={self.base_url})")
            while not self._stop.is_set():
                self.collect_once()
                time.sleep(SCRAPE_INTERVAL)

        t = threading.Thread(target=_loop, daemon=True)
        t.start()

    def stop(self):
        self._stop.set()
