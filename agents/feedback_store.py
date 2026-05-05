"""
Feedback Store — persists operator confirmations and retrieves similar
past cases to inject as few-shot examples into the Forensics agent.

Storage: JSON file (simple, portable, no extra infra needed).
Retrieval: signature matching on anomalous service/metric pairs.
"""
import json
import os
import threading
from datetime import datetime
from typing import Optional

from agents.state import FeedbackRecord, RCAHypothesis

FEEDBACK_PATH = os.getenv("FEEDBACK_PATH", "data/feedback_store.json")


class FeedbackStore:
    """
    Thread-safe JSON-backed store for operator feedback records.
    """

    def __init__(self, path: str = FEEDBACK_PATH):
        self.path = path
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._records: list[FeedbackRecord] = self._load()

    def _load(self) -> list[FeedbackRecord]:
        if os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    raw = json.load(f)
                return [FeedbackRecord.model_validate(r) for r in raw]
            except Exception:
                return []
        return []

    def _save(self):
        with open(self.path, "w") as f:
            json.dump(
                [r.model_dump(mode="json") for r in self._records],
                f, indent=2, default=str
            )

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    def record_feedback(
        self,
        cycle_id: str,
        confirmed: bool,
        hypothesis: Optional[RCAHypothesis],
        anomaly_signatures: list[str],
        actual_root_cause: str = "",
        actual_affected_services: list[str] = None,
        operator_notes: str = "",
    ) -> FeedbackRecord:
        record = FeedbackRecord(
            cycle_id=cycle_id,
            confirmed=confirmed,
            hypothesis=hypothesis,
            anomaly_signatures=anomaly_signatures,
            actual_root_cause=actual_root_cause or (hypothesis.root_cause if hypothesis else ""),
            actual_affected_services=actual_affected_services or [],
            operator_notes=operator_notes,
        )
        with self._lock:
            self._records.append(record)
            self._save()
        print(f"[feedback] Recorded {'✓' if confirmed else '✗'} for cycle {cycle_id}")
        return record

    # ------------------------------------------------------------------
    # Retrieve similar past cases
    # ------------------------------------------------------------------

    def get_similar_cases(
        self,
        anomaly_signatures: list[str],
        top_k: int = 3,
        confirmed_only: bool = True,
    ) -> list[FeedbackRecord]:
        """
        Returns the top-k most similar past feedback records based on
        overlap of anomaly signatures (service/metric pairs).
        Only returns confirmed cases by default for few-shot quality.
        """
        with self._lock:
            candidates = [r for r in self._records
                          if not confirmed_only or r.confirmed]

        if not candidates:
            return []

        query_set = set(anomaly_signatures)

        def _similarity(record: FeedbackRecord) -> float:
            rec_set = set(record.anomaly_signatures)
            if not rec_set:
                return 0.0
            intersection = len(query_set & rec_set)
            union = len(query_set | rec_set)
            return intersection / union  # Jaccard similarity

        ranked = sorted(candidates, key=_similarity, reverse=True)
        return [r for r in ranked[:top_k] if _similarity(r) > 0]

    def summary(self) -> dict:
        total = len(self._records)
        confirmed = sum(1 for r in self._records if r.confirmed)
        return {
            "total_records": total,
            "confirmed": confirmed,
            "rejected": total - confirmed,
            "accuracy": confirmed / total if total > 0 else 0.0,
        }


# Singleton
_store: FeedbackStore | None = None


def get_feedback_store() -> FeedbackStore:
    global _store
    if _store is None:
        _store = FeedbackStore()
    return _store
