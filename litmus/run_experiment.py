"""
run_experiment.py — full experiment runner.

1. Starts Prometheus metrics collector (real K8s metrics -> telemetry store)
2. Starts K8s topology sync (live Neo4j graph)
3. Starts ChaosController (watches Litmus engines, labels RCA cycles)
4. Applies the gray-failure-workflow to kick off experiments
5. Runs until workflow completes, then prints summary + saves results

Usage:
    python litmus/run_experiment.py [--namespaces default] [--dry-run]
"""
import os
import sys
import time
import argparse
import subprocess

# ensure project root is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from kubernetes import client, config as k8s_config
from kubernetes.client.exceptions import ApiException

from telemetry.ingestion import telemetry_store
from k8s.topology_sync import K8sTopologySync
from k8s.metrics_collector import PrometheusCollector
from litmus.chaos_controller import ChaosController

LITMUS_NAMESPACE = os.getenv("LITMUS_NAMESPACE", "litmus")
WORKFLOW_MANIFEST = os.path.join(os.path.dirname(__file__), "workflows", "gray-failure-workflow.yaml")


def wait_for_workflow(workflow_name: str, timeout: int = 1800):
    """Poll Argo Workflow status until Succeeded/Failed or timeout."""
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()

    custom = client.CustomObjectsApi()
    start = time.time()

    print(f"[runner] Waiting for workflow '{workflow_name}' to complete...")
    while time.time() - start < timeout:
        try:
            wf = custom.get_namespaced_custom_object(
                group="argoproj.io",
                version="v1alpha1",
                namespace=LITMUS_NAMESPACE,
                plural="workflows",
                name=workflow_name,
            )
            phase = wf.get("status", {}).get("phase", "Pending")
            print(f"[runner] Workflow phase: {phase}")
            if phase in ("Succeeded", "Failed", "Error"):
                return phase
        except ApiException as e:
            print(f"[runner] Workflow status check failed: {e}")
        time.sleep(20)

    return "Timeout"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--namespaces", default="default",
                        help="Comma-separated K8s namespaces to watch")
    parser.add_argument("--dry-run", action="store_true",
                        help="Skip applying workflow, just start RCA loop")
    parser.add_argument("--poll-interval", type=int, default=15)
    args = parser.parse_args()

    namespaces = [ns.strip() for ns in args.namespaces.split(",")]

    print("=" * 60)
    print("  Gray Failure RCA — Experiment Runner")
    print("=" * 60)

    # 1. Live K8s topology sync
    print("[runner] Starting topology sync...")
    topo = K8sTopologySync(namespaces=namespaces)
    topo.full_sync()
    topo.start_watch()

    # 2. Prometheus metrics collector
    print("[runner] Starting Prometheus collector...")
    collector = PrometheusCollector(store=telemetry_store, namespaces=namespaces)
    collector.start()

    # 3. Wait for initial metrics window
    print("[runner] Warming up metrics window (30s)...")
    time.sleep(30)

    # 4. Start chaos-aware RCA controller
    controller = ChaosController()
    controller.start(poll_interval=args.poll_interval)

    # 5. Apply Litmus workflow
    if not args.dry_run:
        print("[runner] Applying Litmus chaos workflow...")
        result = subprocess.run(
            ["kubectl", "apply", "-f", WORKFLOW_MANIFEST, "-n", LITMUS_NAMESPACE],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"[runner] WARNING: workflow apply failed:\n{result.stderr}")
        else:
            print(f"[runner] Workflow applied: {result.stdout.strip()}")

        # 6. Wait for workflow to finish
        final_phase = wait_for_workflow("gray-failure-research-workflow")
        print(f"[runner] Workflow finished with phase: {final_phase}")
    else:
        print("[runner] Dry run mode — RCA loop running. Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(10)
        except KeyboardInterrupt:
            pass

    # 7. Print summary
    controller.print_summary()
    controller.stop()
    topo.stop()
    collector.stop()

    print(f"\n[runner] Results saved to: {os.path.abspath('rca_results.csv')}")


if __name__ == "__main__":
    main()
