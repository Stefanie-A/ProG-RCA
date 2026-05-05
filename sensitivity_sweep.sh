#!/usr/bin/env bash
# =============================================================================
# sensitivity_sweep.sh
# Runs the full hyperparameter sensitivity sweep for ProG-RCA.
# Results are written to results/sensitivity/{param}_{value}/rca_results.csv
#
# Usage:
#   ./sensitivity_sweep.sh [--runs N] [--warmup N] [--dry-run]
#
# Requires:
#   docker compose up -d   (Neo4j + Prometheus must be running)
# =============================================================================
set -euo pipefail

RUNS=20
WARMUP=30
DRY_RUN=false
RESULTS_ROOT="results/sensitivity"

# Parse args
while [[ $# -gt 0 ]]; do
  case $1 in
    --runs)    RUNS="$2";    shift 2 ;;
    --warmup)  WARMUP="$2";  shift 2 ;;
    --dry-run) DRY_RUN=true; shift   ;;
    *) echo "Unknown arg: $1"; exit 1 ;;
  esac
done

GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info() { echo -e "${GREEN}[sweep]${NC} $*"; }
warn() { echo -e "${YELLOW}[warn]${NC}  $*"; }

run_experiment() {
  local param_type="$1"
  local param_value="$2"
  local env_var="$3"
  local out_dir="${RESULTS_ROOT}/${param_type}_${param_value}"

  info "Running ${param_type}=${param_value}  →  ${out_dir}"
  mkdir -p "$out_dir"

  if [ "$DRY_RUN" = true ]; then
    warn "DRY RUN — skipping actual experiment"
    return
  fi

  env "$env_var"="$param_value" \
    python tools/generate_experiment_data.py \
      --runs "$RUNS" \
      --warmup "$WARMUP" \
      --output-dir "$out_dir"

  info "Done: ${param_type}=${param_value}"
  echo ""
}

# =============================================================================
echo ""
info "============================================================"
info "  ProG-RCA Sensitivity Sweep"
info "  runs=${RUNS}  warmup=${WARMUP}s"
info "  output → ${RESULTS_ROOT}/"
info "============================================================"
echo ""

# Verify infrastructure is up
if ! python -c "from neo4j import GraphDatabase; GraphDatabase.driver('bolt://localhost:7687', auth=('neo4j','password')).verify_connectivity()" 2>/dev/null; then
  warn "Neo4j not reachable — run 'docker compose up -d' first"
  exit 1
fi
info "Neo4j reachable ✓"

mkdir -p "$RESULTS_ROOT"

# =============================================================================
# 1. Theta (z-score threshold) sweep
# =============================================================================
info "--- Theta sensitivity ---"
for theta in 1.5 2.0 2.5 3.0 3.5; do
  run_experiment "theta" "$theta" "ANOMALY_ZSCORE_THRESHOLD"
  sleep 5   # brief cooldown between param sets
done

# =============================================================================
# 2. K-hop (G-RAG depth) sweep
# =============================================================================
info "--- K-hop sensitivity ---"
for k in 1 2 3; do
  run_experiment "k" "$k" "GRAG_HOP_DEPTH"
  sleep 5
done

# =============================================================================
# 3. Window size sweep
# =============================================================================
info "--- Window size sensitivity ---"
for window in 60 180 300 600; do
  run_experiment "window" "$window" "METRIC_WINDOW_SIZE"
  sleep 5
done

# =============================================================================
# 4. Baseline (no injection) — for FPR measurement at default settings
# =============================================================================
info "--- Baseline (no injection, FPR measurement) ---"
mkdir -p "${RESULTS_ROOT}/baseline"
if [ "$DRY_RUN" = false ]; then
  python tools/generate_experiment_data.py \
    --runs "$RUNS" \
    --warmup "$WARMUP" \
    --output-dir "${RESULTS_ROOT}/baseline" \
    --no-inject 2>/dev/null || \
  python tools/generate_experiment_data.py \
    --runs "$RUNS" \
    --warmup "$WARMUP" \
    --output-dir "${RESULTS_ROOT}/baseline"
fi

# =============================================================================
# 5. Run analysis automatically
# =============================================================================
echo ""
info "============================================================"
info "  Sweep complete. Running analysis..."
info "============================================================"

python tools/analyze_sensitivity.py \
  --results-root "$RESULTS_ROOT" \
  --report-out sensitivity_report.csv \
  --plot-out sensitivity_plots.png \
  --latex

echo ""
info "============================================================"
info "  All done."
info "  sensitivity_report.csv  — aggregated metrics table"
info "  sensitivity_plots.png   — figure for your paper"
info "============================================================"