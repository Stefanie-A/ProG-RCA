"""
tools/analyze_sensitivity.py
============================
Reads rca_results.csv files produced by the sensitivity sweep and generates:
  1. Console summary tables (theta / k-hop / window)
  2. sensitivity_report.csv  — machine-readable aggregated results
  3. sensitivity_plots.png   — three side-by-side figures ready for the paper

Usage
-----
# After running sensitivity_sweep.sh:
python tools/analyze_sensitivity.py --results-root results/sensitivity

# If all results are in a single flat CSV (no subdirectories):
python tools/analyze_sensitivity.py --flat-csv rca_results.csv

# Override output locations:
python tools/analyze_sensitivity.py --results-root results/sensitivity \
    --report-out sensitivity_report.csv \
    --plot-out   sensitivity_plots.png
"""

import argparse
import csv
import os
import sys
from pathlib import Path
from collections import defaultdict

# ---------------------------------------------------------------------------
# Optional matplotlib — graceful fallback to table-only output
# ---------------------------------------------------------------------------
try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker as mticker
    HAS_MPL = True
except ImportError:
    HAS_MPL = False
    print("[warn] matplotlib not installed — skipping plot generation.")
    print("       Install with: pip install matplotlib")

# ---------------------------------------------------------------------------
# Constants — must match what generate_experiment_data.py writes
# ---------------------------------------------------------------------------

THETA_KEY   = "theta"
KHOP_KEY    = "k_hop"
WINDOW_KEY  = "window_s"

PARAM_DIR_PREFIXES = {
    THETA_KEY:  "theta_",
    KHOP_KEY:   "k_",
    WINDOW_KEY: "window_",
}

REPORT_FIELDS = [
    "param_type", "param_value",
    "total_runs", "detected", "correct",
    "detection_rate", "localization_precision",
    "false_positive_rate", "mean_confidence",
    "mean_detection_latency_s",
]


# ---------------------------------------------------------------------------
# CSV loading
# ---------------------------------------------------------------------------

def load_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def find_result_csvs(root: Path) -> dict[str, list[tuple[str, list[dict]]]]:
    """
    Walk root looking for subdirectories named theta_X, k_X, window_X.
    Returns  { param_type: [(param_value_str, [rows]), ...] }
    """
    results: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)

    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        name = entry.name
        for param_type, prefix in PARAM_DIR_PREFIXES.items():
            if name.startswith(prefix):
                value_str = name[len(prefix):]
                csv_path = entry / "rca_results.csv"
                rows = load_csv(csv_path)
                if rows:
                    results[param_type].append((value_str, rows))
                else:
                    print(f"[warn] No rca_results.csv in {entry} — skipping.")
                break

    return results


def infer_param_from_flat(rows: list[dict]) -> dict[str, list[tuple[str, list[dict]]]]:
    """
    If the user has a single flat CSV, try to group by scenario name
    which should encode the parameter (e.g. 'theta_2.5_network_latency').
    Falls back to treating the whole file as a single group.
    """
    groups: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))

    for row in rows:
        scenario = row.get("scenario", "")
        for param_type, prefix in PARAM_DIR_PREFIXES.items():
            if prefix in scenario:
                # extract value between prefix and next underscore
                idx = scenario.index(prefix) + len(prefix)
                rest = scenario[idx:]
                value = rest.split("_")[0]
                groups[param_type][value].append(row)
                break
        else:
            groups["flat"]["all"].append(row)

    results: dict[str, list[tuple[str, list[dict]]]] = defaultdict(list)
    for param_type, val_dict in groups.items():
        for value, val_rows in sorted(val_dict.items()):
            results[param_type].append((value, val_rows))
    return results


# ---------------------------------------------------------------------------
# Metric computation
# ---------------------------------------------------------------------------

def safe_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def compute_metrics(rows: list[dict]) -> dict:
    """Aggregate a list of rca_results rows into summary metrics.
    Supports both old column names and the actual generate_experiment_data.py output:
      anomalies_detected (int)  → detected
      correct_target (True/False str) → correct
      confidence (float)        → llm_confidence
    """
    total = len(rows)

    # detected: support both int count column and boolean column
    def _is_detected(r):
        if "anomalies_detected" in r:
            return int(r.get("anomalies_detected", 0)) > 0
        return str(r.get("detected", "")).lower() == "true"

    detected = sum(1 for r in rows if _is_detected(r))

    # fault/baseline split
    fault_rows = [r for r in rows if r.get("fault_type", "") not in ("none", "error", "")]
    baseline_rows = [r for r in rows if r.get("fault_type", "") == "none"]

    # correct: support both correct_target and correct column names
    def _is_correct(r):
        for col in ("correct_target", "correct"):
            v = r.get(col, "")
            if v != "":
                return str(v).lower() == "true"
        return False

    correct = sum(1 for r in fault_rows if _is_correct(r))

    # False positives: anomaly detected on clean baseline
    fp  = sum(1 for r in baseline_rows if _is_detected(r))
    fpr = fp / len(baseline_rows) if baseline_rows else None

    detection_rate = detected / len(fault_rows) if fault_rows else 0.0
    precision      = correct / detected if detected > 0 else 0.0

    # confidence: support both 'confidence' and 'llm_confidence' column names
    confidences = [
        safe_float(r.get("confidence") or r.get("llm_confidence"))
        for r in rows
        if (r.get("confidence") or r.get("llm_confidence")) not in ("", None, "0.0", 0.0)
    ]
    mean_conf = sum(confidences) / len(confidences) if confidences else 0.0

    # latency: not present in generate_experiment_data output — default 0
    latencies = [safe_float(r.get("detection_latency_s")) for r in rows
                 if r.get("detection_latency_s") not in ("", None)]
    mean_lat = sum(latencies) / len(latencies) if latencies else 0.0

    return {
        "total_runs":               total,
        "detected":                 detected,
        "correct":                  correct,
        "detection_rate":           round(detection_rate, 4),
        "localization_precision":   round(precision, 4),
        "false_positive_rate":      round(fpr, 4) if fpr is not None else "N/A",
        "mean_confidence":          round(mean_conf, 4),
        "mean_detection_latency_s": round(mean_lat, 2),
    }


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------

def build_report(all_results: dict[str, list[tuple[str, list[dict]]]]) -> list[dict]:
    report_rows = []
    for param_type, groups in all_results.items():
        for value_str, rows in groups:
            metrics = compute_metrics(rows)
            report_rows.append({
                "param_type":  param_type,
                "param_value": value_str,
                **metrics,
            })
    return report_rows


def save_report(rows: list[dict], path: Path):
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=REPORT_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    print(f"[report] Saved → {path.resolve()}")


# ---------------------------------------------------------------------------
# Console tables
# ---------------------------------------------------------------------------

def pct(v):
    if v == "N/A":
        return "N/A"
    return f"{float(v)*100:.1f}%"


def print_table(param_type: str, groups: list[tuple[str, list[dict]]]):
    LABELS = {
        THETA_KEY:  "θ (z-score threshold)",
        KHOP_KEY:   "k (G-RAG hop depth)",
        WINDOW_KEY: "Window size (s)",
    }
    label = LABELS.get(param_type, param_type)

    header = f"\n{'='*70}\n  Sensitivity: {label}\n{'='*70}"
    print(header)
    print(f"{'Value':<10} {'Det.Rate':>10} {'Precision':>12} {'FPR':>8} {'Confidence':>12} {'Latency(s)':>12}")
    print("-" * 70)
    for value_str, rows in groups:
        m = compute_metrics(rows)
        print(
            f"{value_str:<10} "
            f"{pct(m['detection_rate']):>10} "
            f"{pct(m['localization_precision']):>12} "
            f"{pct(m['false_positive_rate']) if m['false_positive_rate'] != 'N/A' else 'N/A':>8} "
            f"{m['mean_confidence']:>12.3f} "
            f"{m['mean_detection_latency_s']:>12.2f}"
        )
    print("=" * 70)


# ---------------------------------------------------------------------------
# Plotting
# ---------------------------------------------------------------------------

COLORS = {
    "detection_rate":         "#2196F3",
    "localization_precision": "#4CAF50",
    "false_positive_rate":    "#F44336",
}

PLOT_TITLES = {
    THETA_KEY:  "θ (anomaly z-score threshold)",
    KHOP_KEY:   "k (G-RAG neighbourhood hops)",
    WINDOW_KEY: "Metric window size (seconds)",
}


def _extract_series(groups: list[tuple[str, list[dict]]]):
    x_labels, det, prec, fpr = [], [], [], []
    for value_str, rows in groups:
        m = compute_metrics(rows)
        x_labels.append(value_str)
        det.append(m["detection_rate"] * 100)
        prec.append(m["localization_precision"] * 100)
        fpr_val = m["false_positive_rate"]
        fpr.append(float(fpr_val) * 100 if fpr_val != "N/A" else None)
    return x_labels, det, prec, fpr


def make_plots(all_results: dict[str, list[tuple[str, list[dict]]]], out_path: Path):
    if not HAS_MPL:
        return

    param_types = [k for k in [THETA_KEY, KHOP_KEY, WINDOW_KEY] if k in all_results]
    n = len(param_types)
    if n == 0:
        print("[plot] No data to plot.")
        return

    fig, axes = plt.subplots(1, n, figsize=(6 * n, 5), constrained_layout=True)
    if n == 1:
        axes = [axes]

    fig.patch.set_facecolor("#0f1117")
    for ax, param_type in zip(axes, param_types):
        ax.set_facecolor("#1a1d27")
        groups = all_results[param_type]
        x_labels, det, prec, fpr = _extract_series(groups)
        x = range(len(x_labels))

        ax.plot(x, det,  "o-", color=COLORS["detection_rate"],
                linewidth=2, markersize=7, label="Detection Rate")
        ax.plot(x, prec, "s-", color=COLORS["localization_precision"],
                linewidth=2, markersize=7, label="Localization Precision")

        fpr_clean = [(i, v) for i, v in enumerate(fpr) if v is not None]
        if fpr_clean:
            xi, yi = zip(*fpr_clean)
            ax.plot(xi, yi, "^--", color=COLORS["false_positive_rate"],
                    linewidth=1.5, markersize=7, label="False Positive Rate")

        ax.set_xticks(list(x))
        ax.set_xticklabels(x_labels, color="#cccccc", fontsize=10)
        ax.set_ylim(-5, 105)
        ax.yaxis.set_major_formatter(mticker.FuncFormatter(lambda v, _: f"{v:.0f}%"))
        ax.tick_params(colors="#cccccc")
        ax.set_title(PLOT_TITLES.get(param_type, param_type),
                     color="#ffffff", fontsize=12, pad=10)
        ax.set_xlabel("Parameter Value", color="#aaaaaa", fontsize=10)
        ax.set_ylabel("Rate (%)", color="#aaaaaa", fontsize=10)
        ax.spines[:].set_color("#333344")
        ax.grid(axis="y", color="#2a2d3e", linewidth=0.8)
        ax.legend(facecolor="#1a1d27", edgecolor="#333344",
                  labelcolor="#cccccc", fontsize=9)

    fig.suptitle("ProG-RCA Sensitivity Analysis", color="#ffffff",
                 fontsize=15, fontweight="bold", y=1.02)

    plt.savefig(out_path, dpi=150, bbox_inches="tight",
                facecolor=fig.get_facecolor())
    plt.close()
    print(f"[plot] Saved → {out_path.resolve()}")


# ---------------------------------------------------------------------------
# Paper-ready LaTeX table snippet
# ---------------------------------------------------------------------------

def print_latex_tables(all_results: dict[str, list[tuple[str, list[dict]]]]):
    PARAM_LABELS = {
        THETA_KEY:  r"$\theta$",
        KHOP_KEY:   r"$k$",
        WINDOW_KEY: "Window (s)",
    }
    for param_type in [THETA_KEY, KHOP_KEY, WINDOW_KEY]:
        if param_type not in all_results:
            continue
        groups = all_results[param_type]
        col = PARAM_LABELS.get(param_type, param_type)
        print(f"\n% --- LaTeX table: {param_type} sensitivity ---")
        print(r"\begin{table}[h]")
        print(r"\centering")
        print(r"\caption{Sensitivity analysis: " + PLOT_TITLES.get(param_type, param_type) + r"}")
        print(r"\begin{tabular}{lrrr}")
        print(r"\hline")
        print(f"{col} & Detection Rate & Precision & FPR \\\\ \\hline")
        for value_str, rows in groups:
            m = compute_metrics(rows)
            fpr_str = pct(m["false_positive_rate"]) if m["false_positive_rate"] != "N/A" else "--"
            print(f"{value_str} & {pct(m['detection_rate'])} & "
                  f"{pct(m['localization_precision'])} & {fpr_str} \\\\")
        print(r"\hline")
        print(r"\end{tabular}")
        print(r"\end{table}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Sensitivity analysis for ProG-RCA experiment results"
    )
    parser.add_argument("--results-root", type=Path, default=None,
                        help="Root directory containing theta_X / k_X / window_X subdirs")
    parser.add_argument("--flat-csv", type=Path, default=None,
                        help="Single flat rca_results.csv (alternative to --results-root)")
    parser.add_argument("--report-out", type=Path, default=Path("sensitivity_report.csv"),
                        help="Output path for aggregated CSV report")
    parser.add_argument("--plot-out", type=Path, default=Path("sensitivity_plots.png"),
                        help="Output path for sensitivity plot image")
    parser.add_argument("--latex", action="store_true",
                        help="Also print LaTeX table snippets to stdout")
    args = parser.parse_args()

    if args.results_root is None and args.flat_csv is None:
        # try sensible defaults
        if Path("results/sensitivity").exists():
            args.results_root = Path("results/sensitivity")
        elif Path("rca_results.csv").exists():
            args.flat_csv = Path("rca_results.csv")
        else:
            print("[error] No results found. Provide --results-root or --flat-csv.")
            sys.exit(1)

    if args.results_root:
        print(f"[loader] Scanning {args.results_root} ...")
        all_results = find_result_csvs(args.results_root)
    else:
        print(f"[loader] Reading flat CSV {args.flat_csv} ...")
        rows = load_csv(args.flat_csv)
        all_results = infer_param_from_flat(rows)

    if not all_results:
        print("[error] No results loaded. Check your paths and CSV contents.")
        sys.exit(1)

    # Console tables
    for param_type in [THETA_KEY, KHOP_KEY, WINDOW_KEY]:
        if param_type in all_results:
            print_table(param_type, all_results[param_type])

    # CSV report
    report_rows = build_report(all_results)
    save_report(report_rows, args.report_out)

    # Plot
    make_plots(all_results, args.plot_out)

    # Optional LaTeX
    if args.latex:
        print_latex_tables(all_results)

    print("\n[done] Sensitivity analysis complete.")
    print(f"       Report : {args.report_out.resolve()}")
    if HAS_MPL:
        print(f"       Plot   : {args.plot_out.resolve()}")


if __name__ == "__main__":
    main()