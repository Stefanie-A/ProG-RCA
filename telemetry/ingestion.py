"""
Synchronized telemetry ingestion pipeline.
Correlates metrics, logs, and K8s traffic via shared trace contexts.
"""
import time
import random
import threading
from collections import defaultdict, deque
from datetime import datetime
from typing import Optional

from opentelemetry import trace, metrics
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter

import config

# ---------------------------------------------------------------------------
# OTel SDK bootstrap
# ---------------------------------------------------------------------------

def init_otel(service_name: str = config.OTEL_SERVICE_NAME):
    tracer_provider = TracerProvider()
    try:
        span_exporter = OTLPSpanExporter(endpoint=config.OTEL_EXPORTER_ENDPOINT, insecure=True)
        tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
    except Exception:
        pass  # collector may not be running in dev mode
    trace.set_tracer_provider(tracer_provider)

    metric_exporter = None
    try:
        metric_exporter = OTLPMetricExporter(endpoint=config.OTEL_EXPORTER_ENDPOINT, insecure=True)
    except Exception:
        pass

    reader = PeriodicExportingMetricReader(metric_exporter) if metric_exporter else None
    meter_provider = MeterProvider(metric_readers=[reader] if reader else [])
    metrics.set_meter_provider(meter_provider)

    return trace.get_tracer(service_name), metrics.get_meter(service_name)


# ---------------------------------------------------------------------------
# In-memory telemetry store (sliding window per service/metric)
# ---------------------------------------------------------------------------

class TelemetryStore:
    """
    Holds a sliding window of metric samples and log entries,
    keyed by (service, metric_name) and correlated by trace_id.
    """

    def __init__(self, window_size: int = config.METRIC_WINDOW_SIZE):
        self.window_size = window_size
        self._metrics: dict[tuple, deque] = defaultdict(lambda: deque(maxlen=window_size))
        self._logs: dict[str, list] = defaultdict(list)   # trace_id -> log entries
        self._lock = threading.Lock()

    def record_metric(self, service: str, metric: str, value: float,
                      trace_id: Optional[str] = None, span_id: Optional[str] = None):
        with self._lock:
            self._metrics[(service, metric)].append({
                "value": value,
                "timestamp": datetime.utcnow(),
                "trace_id": trace_id,
                "span_id": span_id,
            })

    def record_log(self, service: str, level: str, message: str,
                   trace_id: Optional[str] = None):
        with self._lock:
            entry = {
                "service": service,
                "level": level,
                "message": message,
                "trace_id": trace_id,
                "timestamp": datetime.utcnow(),
            }
            if trace_id:
                self._logs[trace_id].append(entry)

    def get_metric_window(self, service: str, metric: str) -> list[dict]:
        with self._lock:
            return list(self._metrics.get((service, metric), []))

    def get_all_series(self) -> dict[tuple, list]:
        with self._lock:
            return {k: list(v) for k, v in self._metrics.items()}

    def get_correlated_logs(self, trace_id: str) -> list[dict]:
        with self._lock:
            return self._logs.get(trace_id, [])


# ---------------------------------------------------------------------------
# Simulated telemetry emitter (used by sample_app and tests)
# ---------------------------------------------------------------------------

class TelemetryEmitter:
    """
    Emits synthetic metrics for a named service.
    Supports injecting gray failure patterns (latency drift, error rate creep).
    """

    def __init__(self, service_name: str, store: TelemetryStore):
        self.service = service_name
        self.store = store
        self._gray_failure_active = False
        self._drift_factor = 1.0

    def inject_gray_failure(self, drift_factor: float = 3.0):
        """Gradually increase latency/error metrics to simulate gray failure."""
        self._gray_failure_active = True
        self._drift_factor = drift_factor

    def reset(self):
        self._gray_failure_active = False
        self._drift_factor = 1.0

    def emit(self, trace_id: Optional[str] = None):
        base_latency = 50 + random.gauss(0, 5)
        base_error_rate = 0.01 + random.gauss(0, 0.002)
        base_cpu = 30 + random.gauss(0, 3)
        base_memory = 45 + random.gauss(0, 4)

        if self._gray_failure_active:
            base_latency *= self._drift_factor
            base_error_rate *= self._drift_factor * 2
            base_cpu *= min(self._drift_factor, 2.0)

        self.store.record_metric(self.service, "latency_ms", max(0, base_latency), trace_id)
        self.store.record_metric(self.service, "error_rate", max(0, base_error_rate), trace_id)
        self.store.record_metric(self.service, "cpu_percent", max(0, base_cpu), trace_id)
        self.store.record_metric(self.service, "memory_percent", max(0, base_memory), trace_id)

        if self._gray_failure_active and random.random() < 0.3:
            self.store.record_log(
                self.service, "WARN",
                f"Elevated latency detected: {base_latency:.1f}ms",
                trace_id
            )


# Singleton store shared across the framework
telemetry_store = TelemetryStore()
