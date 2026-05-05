"""
Sample service B (payment-service) — starts normal, then injects a gray failure
after 30 seconds to simulate latency drift.
"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import time
import uuid
from telemetry.ingestion import TelemetryEmitter, telemetry_store

emitter = TelemetryEmitter("payment-service", telemetry_store)

if __name__ == "__main__":
    print("[service-b] payment-service emitting telemetry...")
    print("[service-b] Gray failure will be injected in 30 seconds...")
    start = time.time()
    injected = False

    while True:
        if not injected and time.time() - start > 30:
            print("[service-b] >>> Injecting gray failure (latency drift x4) <<<")
            emitter.inject_gray_failure(drift_factor=4.0)
            injected = True

        trace_id = str(uuid.uuid4())
        emitter.emit(trace_id=trace_id)
        time.sleep(1)
