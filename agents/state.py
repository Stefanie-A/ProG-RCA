"""
Unified Shared State — the structured, mutable context object passed
atomically between agents at each LangGraph transition.
"""
from typing import Any, Optional
from pydantic import BaseModel, Field
from datetime import datetime


class AnomalySignal(BaseModel):
    service: str
    metric: str
    value: float
    zscore: float
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    trace_id: Optional[str] = None
    span_id: Optional[str] = None


class DependencyContext(BaseModel):
    """Subgraph returned by the Topology agent for a detected anomaly."""
    root_service: str
    nodes: list[dict[str, Any]] = Field(default_factory=list)
    edges: list[dict[str, Any]] = Field(default_factory=list)
    hop_depth: int = 2


class RCAHypothesis(BaseModel):
    root_cause: str
    confidence: float          # 0-1
    affected_services: list[str] = Field(default_factory=list)
    evidence: list[str] = Field(default_factory=list)
    remediations: list[str] = Field(default_factory=list)


class FeedbackRecord(BaseModel):
    """Operator feedback on a completed RCA cycle."""
    cycle_id: str
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    confirmed: bool                        # True = hypothesis was correct
    actual_root_cause: Optional[str] = None
    actual_affected_services: list[str] = Field(default_factory=list)
    operator_notes: str = ""
    hypothesis: Optional[RCAHypothesis] = None
    anomaly_signatures: list[str] = Field(default_factory=list)  # service/metric pairs


class UnifiedSharedState(BaseModel):
    """
    Central state object threaded through all agent transitions.
    Each agent reads what it needs and writes its outputs back here.
    """
    # --- Watchman outputs ---
    anomalies: list[AnomalySignal] = Field(default_factory=list)
    watchman_summary: str = ""

    # --- Topology agent outputs ---
    dependency_context: Optional[DependencyContext] = None
    topology_summary: str = ""

    # --- Forensics agent outputs ---
    grag_context: list[str] = Field(default_factory=list)
    hypotheses: list[RCAHypothesis] = Field(default_factory=list)
    final_report: str = ""

    # --- Feedback context (injected before forensics) ---
    similar_past_cases: list[FeedbackRecord] = Field(default_factory=list)

    # --- Pipeline metadata ---
    cycle_id: str = ""
    started_at: datetime = Field(default_factory=datetime.utcnow)
    completed: bool = False
    error: Optional[str] = None
