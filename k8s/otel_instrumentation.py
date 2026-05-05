"""
OTel SDK setup for in-cluster deployment.
Call init_instrumentation() at the start of any service you want to instrument.
Exports traces and metrics to the OTel collector running as a DaemonSet.
"""
import os
from opentelemetry import trace, metrics
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource, SERVICE_NAME, SERVICE_VERSION
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

# In-cluster: collector runs as DaemonSet on the node, reachable via node IP
# The downward API exposes the node IP as NODE_IP env var (see rca-framework.yaml)
_COLLECTOR_ENDPOINT = os.getenv(
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    f"http://{os.getenv('NODE_IP', 'localhost')}:4317"
)


def init_instrumentation(service_name: str, service_version: str = "1.0.0"):
    """
    Bootstrap OTel SDK for a microservice.
    Call once at application startup before creating any spans.
    """
    resource = Resource.create({
        SERVICE_NAME: service_name,
        SERVICE_VERSION: service_version,
        "k8s.namespace": os.getenv("POD_NAMESPACE", "default"),
        "k8s.pod.name": os.getenv("POD_NAME", "unknown"),
        "k8s.node.name": os.getenv("NODE_NAME", "unknown"),
    })

    # Traces
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint=_COLLECTOR_ENDPOINT, insecure=True)
        )
    )
    trace.set_tracer_provider(tracer_provider)

    # Metrics
    metric_reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=_COLLECTOR_ENDPOINT, insecure=True),
        export_interval_millis=10_000,
    )
    meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    metrics.set_meter_provider(meter_provider)

    print(f"[otel] Instrumentation initialized for '{service_name}' -> {_COLLECTOR_ENDPOINT}")
    return trace.get_tracer(service_name), metrics.get_meter(service_name)


def instrument_fastapi(app):
    """Auto-instrument a FastAPI app (adds trace context to all requests)."""
    FastAPIInstrumentor.instrument_app(app)
