"""
submit_feedback.py — CLI for operators to confirm or reject RCA hypotheses.

Usage:
    python tools/submit_feedback.py --cycle-id <id> --confirmed
    python tools/submit_feedback.py --cycle-id <id> --rejected --actual "database connection pool exhaustion"
    python tools/submit_feedback.py --summary
"""
import sys, os, argparse, csv
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from agents.feedback_store import get_feedback_store
from agents.state import RCAHypothesis


def load_hypothesis_from_csv(cycle_id: str) -> tuple[RCAHypothesis | None, list[str]]:
    """Look up a past RCA result from rca_results.csv by cycle_id."""
    csv_path = os.path.join("data", "rca_results.csv")
    if not os.path.exists(csv_path):
        return None, []
    with open(csv_path) as f:
        for row in csv.DictReader(f):
            if row.get("cycle_id") == cycle_id:
                h = RCAHypothesis(
                    root_cause=row.get("root_cause_predicted", ""),
                    confidence=float(row.get("confidence", 0.5)),
                    affected_services=[s for s in row.get("affected_services", "").split("|") if s],
                    remediations=[row.get("top_remediation", "")] if row.get("top_remediation") else [],
                )
                sigs = [s for s in row.get("anomalous_services", "").split("|") if s]
                return h, sigs
    return None, []


def main():
    parser = argparse.ArgumentParser(description="Submit operator feedback on RCA cycle")
    parser.add_argument("--cycle-id", type=str, help="RCA cycle ID to provide feedback on")
    parser.add_argument("--confirmed", action="store_true", help="Mark hypothesis as correct")
    parser.add_argument("--rejected", action="store_true", help="Mark hypothesis as incorrect")
    parser.add_argument("--actual", type=str, default="", help="Actual root cause (if rejected)")
    parser.add_argument("--affected", type=str, default="", help="Actual affected services (comma-separated)")
    parser.add_argument("--notes", type=str, default="", help="Operator notes")
    parser.add_argument("--summary", action="store_true", help="Print feedback store summary")
    args = parser.parse_args()

    store = get_feedback_store()

    if args.summary:
        s = store.summary()
        print(f"\nFeedback Store Summary")
        print(f"  Total records : {s['total_records']}")
        print(f"  Confirmed     : {s['confirmed']}")
        print(f"  Rejected      : {s['rejected']}")
        print(f"  Accuracy      : {s['accuracy']:.0%}")
        return

    if not args.cycle_id:
        parser.print_help()
        return

    if not args.confirmed and not args.rejected:
        print("Specify --confirmed or --rejected")
        return

    hypothesis, signatures = load_hypothesis_from_csv(args.cycle_id)
    if not hypothesis:
        print(f"Cycle ID '{args.cycle_id}' not found in data/rca_results.csv")
        print("You can still submit feedback manually:")
        hypothesis = None
        signatures = []

    affected = [s.strip() for s in args.affected.split(",") if s.strip()]

    store.record_feedback(
        cycle_id=args.cycle_id,
        confirmed=args.confirmed,
        hypothesis=hypothesis,
        anomaly_signatures=signatures,
        actual_root_cause=args.actual,
        actual_affected_services=affected,
        operator_notes=args.notes,
    )

    status = "confirmed ✓" if args.confirmed else "rejected ✗"
    print(f"Feedback recorded for cycle {args.cycle_id}: {status}")
    if args.actual:
        print(f"Actual root cause: {args.actual}")


if __name__ == "__main__":
    main()
