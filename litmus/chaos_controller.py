"""
Chaos Controller — coordinates Litmus ChaosEngine execution with RCA cycles.

Responsibilities:
  1. Watch ChaosEngine status via K8s API
  2. Timestamp experiment start/stop → annotate RCA reports with ground truth
  3. Trigger extra RCA cycles during active chaos windows
  4. Write a labeled results CSV for offline analysis
"""
import csv
import os
import time
import threading
from datetime import datetime, timezone
from typing import Optional

from kubernetes import client, config as k8s_config
from kubernetes.client.exceptions import ApiException

from orchestrator import run_rca_cycle


LITMUS_NAMESPACE = os.getenv("LITMUS_NAMESPACE", "litmus")
RESULTS_CSV = os.getenv("RESULTS_CSV", "rca_results.csv")

# Ground-truth label for each ChaosEngine name
ENGINE_LABELS = {
    "network-latency-engine":  {"fault": "network_latency",  "target": "paymentservice",        "type": "gray"},
    "cpu-stress-engine":       {"fault": "cpu_stress",        "target": "checkoutservice",       "type": "gray"},
    "memory-stress-engine":    {"fault": "memory_stress",     "target": "recommendationservice", "type": "gray"},
    "http-latency-engine":     {"fault": "http_latency",      "target": "cartservice",           "type": "gray"},
    "pod-delete-engine":       {"fault": "pod_delete",        "target": "currencyservice",       "type": "hard"},
}


def _load_k8s():
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()


class ChaosController:
    def __init__(self):
        _load_k8s()
        self.custom = client.CustomObjectsApi()
        self._active_engine: Optional[str] = None
        self._active_since: Optional[datetime] = None
        self._results: list[dict] = []
        self._stop = threading.Event()

        # Initialize CSV
        with open(RESULTS_CSV, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "cycle_id", "timestamp", "fault_type", "target_service",
                "failure_class", "chaos_active", "anomalies_detected",
                "root_cause_predicted", "confidence", "correct_target",
                "affected_services", "top_remediation",
            ])
            writer.writeheader()
        print(f"[chaos-ctrl] Results will be written to {RESULTS_CSV}")

    # ------------------------------------------------------------------
    # ChaosEngine status polling
    # ------------------------------------------------------------------

    def get_engine_status(self, engine_name: str) -> Optional[str]:
        """Return ChaosEngine experimentStatus (Running, Completed, etc.)"""
        try:
            obj = self.custom.get_namespaced_custom_object(
                group="litmuschaos.io",
                version="v1alpha1",
                namespace=LITMUS_NAMESPACE,
                plural="chaosengines",
                name=engine_name,
            )
            return obj.get("status", {}).get("engineStatus", "unknown")
        except ApiException:
            return None

    def get_active_engine(self) -> Optional[tuple[str, dict]]:
        """Return (engine_name, label_dict) if any engine is currently Running."""
        for engine_name, labels in ENGINE_LABELS.items():
            status = self.get_engine_status(engine_name)
            if status == "active":
                return engine_name, labels
        return None, None

    # ------------------------------------------------------------------
    # RCA cycle + result logging
    # ------------------------------------------------------------------

    def run_and_record(self, chaos_active: bool, fault_info: Optional[dict]):
        """Run one RCA cycle and write labeled result to CSV."""
        state = run_rca_cycle()

        hypothesis = state.hypotheses[0] if state.hypotheses else None
        anomaly_services = [a.service for a in state.anomalies]

        # Check if the framework correctly identified the target service
        correct_target = False
        if fault_info and hypothesis:
            target = fault_info["target"]
            correct_target = (
                target in hypothesis.affected_services
                or target in hypothesis.root_cause.lower()
                or any(target in svc for svc in hypothesis.affected_services)
            )

        row = {
            "cycle_id": state.cycle_id,
            "timestamp": state.started_at.isoformat(),
            "fault_type": fault_info["fault"] if fault_info else "none",
            "target_service": fault_info["target"] if fault_info else "none",
            "failure_class": fault_info["type"] if fault_info else "none",
            "chaos_active": chaos_active,
            "anomalies_detected": len(state.anomalies),
            "root_cause_predicted": hypothesis.root_cause if hypothesis else "",
            "confidence": hypothesis.confidence if hypothesis else 0.0,
            "correct_target": correct_target,
            "affected_services": "|".join(hypothesis.affected_services) if hypothesis else "",
            "top_remediation": hypothesis.remediations[0] if hypothesis and hypothesis.remediations else "",
        }

        self._results.append(row)
        with open(RESULTS_CSV, "a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row.keys()))
            writer.writerow(row)

        status_icon = "✓" if correct_target else "✗"
        print(
            f"[chaos-ctrl] {status_icon} cycle={state.cycle_id} "
            f"fault={row['fault_type']} anomalies={row['anomalies_detected']} "
            f"correct={correct_target} confidence={row['confidence']:.0%}"
        )
        return state

    # ------------------------------------------------------------------
    # Main watch loop
    # ------------------------------------------------------------------

    def start(self, poll_interval: int = 15):
        """Watch for active chaos engines and run labeled RCA cycles."""
        print("[chaos-ctrl] Starting chaos-aware RCA loop...")

        def _loop():
            while not self._stop.is_set():
                engine_name, fault_info = self.get_active_engine()
                chaos_active = engine_name is not None

                if chaos_active and self._active_engine != engine_name:
                    self._active_engine = engine_name
                    self._active_since = datetime.now(timezone.utc)
                    print(f"\n[chaos-ctrl] >>> Chaos started: {engine_name} "
                          f"(fault={fault_info['fault']}, target={fault_info['target']}) <<<")

                elif not chaos_active and self._active_engine:
                    print(f"[chaos-ctrl] Chaos ended: {self._active_engine}")
                    self._active_engine = None
                    self._active_since = None

                self.run_and_record(chaos_active, fault_info)
                time.sleep(poll_interval)

        t = threading.Thread(target=_loop, daemon=True)
        t.start()

    def stop(self):
        self._stop.set()

    def print_summary(self):
        """Print detection accuracy summary across all recorded cycles."""
        if not self._results:
            print("[chaos-ctrl] No results recorded yet.")
            return

        chaos_rows = [r for r in self._results if r["chaos_active"]]
        if not chaos_rows:
            print("[chaos-ctrl] No chaos-active cycles recorded yet.")
            return

        correct = sum(1 for r in chaos_rows if r["correct_target"])
        detected = sum(1 for r in chaos_rows if r["anomalies_detected"] > 0)
        total = len(chaos_rows)

        print("\n" + "=" * 50)
        print("  Chaos Detection Summary")
        print("=" * 50)
        print(f"  Total chaos cycles : {total}")
        print(f"  Anomaly detection  : {detected}/{total} ({detected/total:.0%})")
        print(f"  Correct RCA target : {correct}/{total} ({correct/total:.0%})")

        # Per fault type breakdown
        fault_types = set(r["fault_type"] for r in chaos_rows)
        for ft in sorted(fault_types):
            ft_rows = [r for r in chaos_rows if r["fault_type"] == ft]
            ft_correct = sum(1 for r in ft_rows if r["correct_target"])
            print(f"    {ft:25s}: {ft_correct}/{len(ft_rows)}")
        print("=" * 50)
