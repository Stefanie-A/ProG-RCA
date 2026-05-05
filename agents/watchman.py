"""
Watchman Agent — proactive anomaly surveillance.
Scans the telemetry store for gray failure precursors using z-score detection.
"""
import numpy as np
from datetime import datetime
from agents.state import UnifiedSharedState, AnomalySignal
from telemetry.ingestion import telemetry_store
import config


def zscore(values: list[float]) -> float:
    """Z-score of the most recent value relative to the window."""
    if len(values) < 5:
        return 0.0
    arr = np.array(values)
    mean, std = arr.mean(), arr.std()
    if std == 0:
        return 0.0
    return float((arr[-1] - mean) / std)


def watchman_agent(state: UnifiedSharedState) -> UnifiedSharedState:
    """
    Reads all metric series from the telemetry store.
    Flags any (service, metric) pair whose latest z-score exceeds threshold.
    Writes detected anomalies into state.anomalies.
    """
    anomalies: list[AnomalySignal] = []
    all_series = telemetry_store.get_all_series()

    for (service, metric), samples in all_series.items():
        if not samples:
            continue
        values = [s["value"] for s in samples]
        z = zscore(values)

        if abs(z) >= config.ANOMALY_ZSCORE_THRESHOLD:
            latest = samples[-1]
            anomalies.append(AnomalySignal(
                service=service,
                metric=metric,
                value=latest["value"],
                zscore=z,
                timestamp=latest["timestamp"],
                trace_id=latest.get("trace_id"),
                span_id=latest.get("span_id"),
            ))

    state.anomalies = anomalies

    if anomalies:
        summary_lines = [
            f"  • {a.service}/{a.metric}: z={a.zscore:.2f}, value={a.value:.2f}"
            for a in anomalies
        ]
        state.watchman_summary = (
            f"Watchman detected {len(anomalies)} anomaly precursor(s):\n"
            + "\n".join(summary_lines)
        )
    else:
        state.watchman_summary = "Watchman: no anomalies detected in current window."

    print(f"[watchman] {state.watchman_summary}")
    return state
