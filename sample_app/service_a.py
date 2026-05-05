"""
Sample service A (api-gateway) — emits normal telemetry.
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import time
import uuid
from telemetry.ingestion import TelemetryEmitter, telemetry_store

emitter = TelemetryEmitter("api-gateway", telemetry_store)

if __name__ == "__main__":
    print("[service-a] api-gateway emitting telemetry...")
    while True:
        trace_id = str(uuid.uuid4())
        emitter.emit(trace_id=trace_id)
        time.sleep(1)
