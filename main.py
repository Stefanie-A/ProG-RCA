"""
Main entry point — runs the full gray failure RCA framework.

Modes:
  --mode simulate   (default) Synthetic telemetry with injected gray failures
  --mode k8s        Live K8s cluster: real Prometheus metrics + K8s topology sync

Usage:
    python main.py [--mode simulate|k8s] [--seed-graph] [--inject-failure <svc>] [--once]
"""
import time
import uuid
import argparse
import threading

import config
from telemetry.ingestion import TelemetryEmitter, telemetry_store
from orchestrator import run_rca_cycle

SERVICES = [
    "api-gateway", "auth-service", "order-service",
    "inventory-service", "payment-service",
    "notification-service", "database-proxy",
]
_emitters: dict[str, TelemetryEmitter] = {}


# ---------------------------------------------------------------------------
# Simulation mode
# ---------------------------------------------------------------------------

def start_telemetry_simulation(inject_failure: str | None = None):
    for svc in SERVICES:
        emitter = TelemetryEmitter(svc, telemetry_store)
        _emitters[svc] = emitter
        def _loop(e=emitter):
            while True:
                e.emit(trace_id=str(uuid.uuid4()))
                time.sleep(1)
        threading.Thread(target=_loop, daemon=True).start()

    if inject_failure:
        print(f"[main] Gray failure injection into '{inject_failure}' in 20s...")
        def _inject():
            time.sleep(20)
            print(f"[main] >>> Injecting gray failure into '{inject_failure}' <<<")
            if inject_failure in _emitters:
                _emitters[inject_failure].inject_gray_failure(drift_factor=4.0)
        threading.Thread(target=_inject, daemon=True).start()

    print(f"[main] Simulation started for {len(SERVICES)} services.")


# ---------------------------------------------------------------------------
# K8s live mode
# ---------------------------------------------------------------------------

def start_k8s_mode(namespaces: list[str]):
    from k8s.topology_sync import K8sTopologySync
    from k8s.metrics_collector import PrometheusCollector

    print("[main] Starting K8s topology sync...")
    topo_sync = K8sTopologySync(namespaces=namespaces)
    topo_sync.full_sync()
    topo_sync.start_watch()

    print("[main] Starting Prometheus metrics collector...")
    collector = PrometheusCollector(store=telemetry_store, namespaces=namespaces)
    collector.start()

    print("[main] K8s live mode active.")


# ---------------------------------------------------------------------------
# Optional: seed Neo4j with sample topology (simulate mode only)
# ---------------------------------------------------------------------------

def seed_graph():
    try:
        from graph.topology import TopologyGraph
        g = TopologyGraph()
        g.seed_sample_topology()
        g.close()
    except Exception as e:
        print(f"[main] Neo4j seed failed (is Neo4j running?): {e}")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Gray Failure RCA Framework")
    parser.add_argument("--mode", choices=["simulate", "k8s"], default="simulate",
                        help="'simulate' for synthetic data, 'k8s' for live cluster")
    parser.add_argument("--namespaces", type=str, default="default",
                        help="Comma-separated K8s namespaces to watch (k8s mode)")
    parser.add_argument("--seed-graph", action="store_true",
                        help="Seed Neo4j with sample topology (simulate mode)")
    parser.add_argument("--inject-failure", type=str, default="payment-service",
                        help="Service to inject gray failure into (simulate mode)")
    parser.add_argument("--once", action="store_true",
                        help="Run one RCA cycle and exit")
    args = parser.parse_args()

    print("=" * 60)
    print(f"  Gray Failure RCA Framework  [mode={args.mode}]")
    print("=" * 60)

    if args.mode == "simulate":
        if args.seed_graph:
            seed_graph()
        start_telemetry_simulation(inject_failure=args.inject_failure)
        if not args.once:
            print("[main] Warming up telemetry window (15s)...")
            time.sleep(15)
    else:
        namespaces = [ns.strip() for ns in args.namespaces.split(",")]
        start_k8s_mode(namespaces)
        print("[main] Waiting 15s for initial metrics to populate...")
        time.sleep(15)

    print(f"[main] RCA polling loop started (interval={config.POLL_INTERVAL_SECONDS}s)")

    cycle = 0
    while True:
        cycle += 1
        print(f"\n[main] --- RCA Cycle {cycle} ---")
        try:
            state = run_rca_cycle()
            if state.anomalies:
                print(f"\n{'='*60}")
                print(state.final_report)
                print("=" * 60)
            else:
                print("[main] System healthy — no anomalies detected.")
        except Exception as e:
            print(f"[main] RCA cycle error: {e}")

        if args.once:
            break
        time.sleep(config.POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
