"""
generate_experiment_data.py — generates labeled experimental data for RCA evaluation.

Writes:
  data/rca_results.csv   — per-cycle RCA outcomes
  data/raw_metrics.csv   — per-sample metric values for std dev computation

Usage:
    python tools/generate_experiment_data.py [--runs 5] [--warmup 45]
"""
import sys, os, csv, time, uuid, argparse, threading
from datetime import datetime
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
from telemetry.ingestion import TelemetryEmitter, TelemetryStore
from agents.state import UnifiedSharedState, AnomalySignal, DependencyContext
from rag.grag import GRAGRetriever
import config

SERVICES = [
    "api-gateway", "auth-service", "order-service",
    "inventory-service", "payment-service",
    "notification-service", "database-proxy",
]

# Dependency graph for G-RAG context (mirrors seeded Neo4j topology)
DEPENDENCIES = [
    ("api-gateway", "auth-service"),
    ("api-gateway", "order-service"),
    ("order-service", "inventory-service"),
    ("order-service", "payment-service"),
    ("order-service", "database-proxy"),
    ("payment-service", "database-proxy"),
    ("payment-service", "notification-service"),
    ("inventory-service", "database-proxy"),
]

FAULT_SCENARIOS = [
    {"name": "baseline",        "type": "none", "target": "none",                  "inject": None,               "drift": 1.0, "duration_s": 60},
    {"name": "network_latency", "type": "gray", "target": "payment-service",       "inject": "payment-service",  "drift": 5.0, "duration_s": 90},
    {"name": "cpu_stress",      "type": "gray", "target": "order-service",         "inject": "order-service",    "drift": 4.5, "duration_s": 90},
    {"name": "memory_stress",   "type": "gray", "target": "inventory-service",     "inject": "inventory-service","drift": 4.0, "duration_s": 90},
    {"name": "http_latency",    "type": "gray", "target": "api-gateway",           "inject": "api-gateway",      "drift": 6.0, "duration_s": 90},
    {"name": "pod_delete",      "type": "hard", "target": "notification-service",  "inject": "notification-service","drift": 10.0,"duration_s": 60},
]


def zscore(values: list[float]) -> float:
    if len(values) < 5:
        return 0.0
    arr = np.array(values)
    std = arr.std()
    if std == 0:
        return 0.0
    return float((arr[-1] - arr.mean()) / std)


def build_dep_context(focal_service: str) -> DependencyContext:
    """Build a DependencyContext from the hardcoded topology."""
    nodes = set()
    edges = []
    for caller, callee in DEPENDENCIES:
        if caller == focal_service or callee == focal_service:
            nodes.add(caller)
            nodes.add(callee)
            edges.append({"from": caller, "to": callee, "type": "CALLS", "weight": 1.0})
    # second hop
    direct = {e["to"] for e in edges if e["from"] == focal_service} | \
             {e["from"] for e in edges if e["to"] == focal_service}
    for caller, callee in DEPENDENCIES:
        if (caller in direct or callee in direct) and (caller, callee) not in [(e["from"], e["to"]) for e in edges]:
            nodes.add(caller); nodes.add(callee)
            edges.append({"from": caller, "to": callee, "type": "CALLS", "weight": 1.0})
    return DependencyContext(
        root_service=focal_service,
        nodes=[{"name": n} for n in nodes],
        edges=edges,
        hop_depth=2,
    )


def run_scenario(scenario: dict, warmup_s: int = 45) -> tuple[list[dict], UnifiedSharedState]:
    store = TelemetryStore(window_size=100)
    emitters = {svc: TelemetryEmitter(svc, store) for svc in SERVICES}
    stop_flag = threading.Event()

    def _emit_loop():
        while not stop_flag.is_set():
            for svc, emitter in emitters.items():
                emitter.emit(trace_id=str(uuid.uuid4()))
            time.sleep(1)

    t = threading.Thread(target=_emit_loop, daemon=True)
    t.start()

    # --- Phase 1: baseline warmup ---
    print(f"  Warmup {warmup_s}s...", end="", flush=True)
    time.sleep(warmup_s)
    print(" done")

    # --- Phase 2: inject fault ---
    if scenario["inject"]:
        emitters[scenario["inject"]].inject_gray_failure(drift_factor=scenario["drift"])
        print(f"  Fault injected into '{scenario['inject']}' (drift={scenario['drift']}x)")

    # --- Phase 3: let fault accumulate ---
    wait = min(scenario["duration_s"], 50)
    print(f"  Waiting {wait}s for z-scores to build...", end="", flush=True)
    time.sleep(wait)
    print(" done")

    stop_flag.set()

    # --- Capture raw samples ---
    raw_rows = []
    all_series = store.get_all_series()
    for (svc, metric), samples in all_series.items():
        for s in samples:
            raw_rows.append({
                "scenario": scenario["name"],
                "fault_type": scenario["type"],
                "service": svc,
                "metric": metric,
                "value": round(s["value"], 4),
                "timestamp": s["timestamp"].isoformat(),
                "fault_active": scenario["inject"] is not None,
                "is_target": svc == scenario["inject"],
            })

    # --- Compute anomalies directly (bypass global store dependency) ---
    threshold = 2.0  # lower than production 2.5 for experiment sensitivity
    anomalies = []
    for (svc, metric), samples in all_series.items():
        if not samples:
            continue
        values = [s["value"] for s in samples]
        z = zscore(values)
        if abs(z) >= threshold:
            latest = samples[-1]
            anomalies.append(AnomalySignal(
                service=svc, metric=metric,
                value=latest["value"], zscore=z,
                timestamp=latest["timestamp"],
            ))

    # Show top z-scores
    top_z = sorted(
        [(svc, m, zscore([s["value"] for s in smpls]))
         for (svc, m), smpls in all_series.items() if len(smpls) >= 5],
        key=lambda x: abs(x[2]), reverse=True
    )[:5]
    print(f"  Top z-scores: {[(s, m, f'{z:.2f}') for s,m,z in top_z]}")
    print(f"  Anomalies detected: {len(anomalies)}")

    # --- Build state ---
    state = UnifiedSharedState(
        cycle_id=str(uuid.uuid4())[:8],
        started_at=datetime.utcnow(),
        anomalies=anomalies,
        watchman_summary=f"Detected {len(anomalies)} anomaly precursors." if anomalies else "No anomalies.",
    )

    # --- Topology context ---
    if anomalies:
        focal = max(anomalies, key=lambda a: abs(a.zscore))
        state.dependency_context = build_dep_context(focal.service)
        state.topology_summary = (
            f"Resolved {len(state.dependency_context.nodes)} nodes around '{focal.service}'."
        )

    # --- G-RAG + LLM (Forensics) ---
    if anomalies:
        from agents.forensics import forensics_agent
        state = forensics_agent(state)
    else:
        state.final_report = "No anomalies — no RCA performed."
        state.completed = True

    return raw_rows, state


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--output-dir", type=str, default="data")
    parser.add_argument("--warmup", type=int, default=45)
    parser.add_argument("--theta", type=float, default=None)
    parser.add_argument("--k-hop", type=int, default=None)
    parser.add_argument("--window", type=int, default=None)
    args = parser.parse_args()
    if args.theta: config.ANOMALY_ZSCORE_THRESHOLD = args.theta
    if args.k_hop: config.GRAG_HOP_DEPTH = args.k_hop
    if args.window: config.METRIC_WINDOW_SIZE = args.window

    os.makedirs(args.output_dir, exist_ok=True)
    rca_csv = os.path.join(args.output_dir, "rca_results.csv")
    raw_csv = os.path.join(args.output_dir, "raw_metrics.csv")

    rca_fields = [
        "run", "scenario", "fault_type", "target_service",
        "cycle_id", "timestamp", "anomalies_detected",
        "anomalous_services", "root_cause_predicted",
        "confidence", "correct_target", "affected_services",
        "top_remediation",
    ]
    raw_fields = [
        "run", "scenario", "fault_type", "service", "metric",
        "value", "timestamp", "fault_active", "is_target",
    ]

    total = args.runs * len(FAULT_SCENARIOS)
    done = 0

    with open(rca_csv, "w", newline="") as rf, open(raw_csv, "w", newline="") as mf:
        rca_w = csv.DictWriter(rf, fieldnames=rca_fields)
        raw_w = csv.DictWriter(mf, fieldnames=raw_fields)
        rca_w.writeheader()
        raw_w.writeheader()

        for run in range(1, args.runs + 1):
            for scenario in FAULT_SCENARIOS:
                done += 1
                print(f"\n[{done}/{total}] Run {run} — {scenario['name']}")
                try:
                    raw_rows, state = run_scenario(scenario, warmup_s=args.warmup)
                except Exception as e:
                    print(f"  ERROR: {e}")
                    import traceback; traceback.print_exc()
                    continue

                for row in raw_rows:
                    raw_w.writerow({"run": run, **row})

                h = state.hypotheses[0] if state.hypotheses else None
                correct = False
                if h and scenario["inject"]:
                    correct = (
                        scenario["inject"] in (h.affected_services or [])
                        or scenario["inject"] in h.root_cause.lower()
                        or scenario["target"] in h.root_cause.lower()
                    )

                rca_w.writerow({
                    "run": run,
                    "scenario": scenario["name"],
                    "fault_type": scenario["type"],
                    "target_service": scenario["target"],
                    "cycle_id": state.cycle_id,
                    "timestamp": state.started_at.isoformat(),
                    "anomalies_detected": len(state.anomalies),
                    "anomalous_services": "|".join(a.service for a in state.anomalies),
                    "root_cause_predicted": h.root_cause if h else "",
                    "confidence": h.confidence if h else 0.0,
                    "correct_target": correct,
                    "affected_services": "|".join(h.affected_services) if h else "",
                    "top_remediation": h.remediations[0] if h and h.remediations else "",
                })
                rf.flush(); mf.flush()

                if h:
                    print(f"  anomalies={len(state.anomalies)} correct={correct} confidence={h.confidence:.0%}")
                else:
                    print(f"  anomalies={len(state.anomalies)} — no hypothesis generated")

    print(f"\nDone. {rca_csv}  |  {raw_csv}")
    _stddev_summary(raw_csv)


def _stddev_summary(raw_csv: str):
    data = defaultdict(list)
    with open(raw_csv) as f:
        for row in csv.DictReader(f):
            data[(row["scenario"], row["service"], row["metric"])].append(float(row["value"]))

    print(f"\n{'Scenario':<20} {'Service':<25} {'Metric':<15} {'Mean':>8} {'Std':>8} {'N':>5}")
    print("-" * 85)
    for (sc, svc, m), vals in sorted(data.items()):
        a = np.array(vals)
        print(f"{sc:<20} {svc:<25} {m:<15} {a.mean():>8.2f} {a.std():>8.2f} {len(a):>5}")


if __name__ == "__main__":
    main()
