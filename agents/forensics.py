"""
Forensics Agent — improved.

Changes over v1:
  - Multi-turn chain-of-thought: hypothesis generation -> ranking -> remediation
  - Few-shot examples injected from feedback store
  - Structured parsing with fallback heuristics
  - Feedback store integration for post-cycle learning
"""
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

from agents.state import UnifiedSharedState, RCAHypothesis
from agents.feedback_store import get_feedback_store
from rag.grag import GRAGRetriever
from telemetry.ingestion import telemetry_store
import config

_llm: ChatOpenAI | None = None
_retriever = GRAGRetriever()


def get_llm() -> ChatOpenAI:
    global _llm
    if _llm is None:
        _llm = ChatOpenAI(
            model=config.LLM_MODEL,
            api_key=config.OPENAI_API_KEY,
            base_url=config.LLM_BASE_URL,
            temperature=0.2,
        )
    return _llm


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a senior SRE specializing in microservice gray failure analysis.
Gray failures are subtle behavioral degradations — latency drift, error rate creep,
resource pressure — where services remain alive but perform poorly.

You reason step by step. You are given:
- Anomaly signals with z-scores
- Dependency graph context (topology, propagation paths, blast radius)
- Correlated logs
- Similar past incidents (if available)

Be precise. Base analysis strictly on provided evidence."""

TURN1_PROMPT = """Given the telemetry context below, identify the 2-3 most likely
root cause hypotheses. For each, state the service, the failure mode, and the
supporting evidence from the context.

Context:
{context}

List hypotheses as:
HYPOTHESIS 1: <service> — <failure mode>
EVIDENCE: <what in the context supports this>

HYPOTHESIS 2: <service> — <failure mode>
EVIDENCE: <what in the context supports this>"""

TURN2_PROMPT = """Given your hypotheses above, rank them by likelihood and select
the single most probable root cause. Consider:
- Which service has the highest z-score anomaly?
- Which service is at the origin of the propagation chain?
- Which hypothesis is best supported by the dependency graph?

Then provide the final structured analysis:

ROOT_CAUSE: <one sentence>
CONFIDENCE: <0.0-1.0>
AFFECTED_SERVICES: <comma-separated, ordered by impact>
EVIDENCE:
- <point 1>
- <point 2>
REMEDIATIONS:
1. <highest priority>
2. <next>
3. <next>"""


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def parse_llm_response(text: str, anomalies) -> RCAHypothesis:
    lines = text.strip().split("\n")
    root_cause, confidence, affected, evidence, remediations = "", 0.5, [], [], []
    section = None

    for line in lines:
        line = line.strip()
        if line.startswith("ROOT_CAUSE:"):
            root_cause = line.replace("ROOT_CAUSE:", "").strip()
        elif line.startswith("CONFIDENCE:"):
            try:
                confidence = float(line.replace("CONFIDENCE:", "").strip())
            except ValueError:
                pass
        elif line.startswith("AFFECTED_SERVICES:"):
            affected = [s.strip() for s in line.replace("AFFECTED_SERVICES:", "").split(",")]
        elif line.startswith("EVIDENCE:"):
            section = "evidence"
        elif line.startswith("REMEDIATIONS:"):
            section = "remediations"
        elif line.startswith("- ") and section == "evidence":
            evidence.append(line[2:])
        elif line and line[0].isdigit() and ". " in line and section == "remediations":
            remediations.append(line.split(". ", 1)[1])

    if not root_cause:
        # Heuristic fallback: use highest z-score service
        if anomalies:
            focal = max(anomalies, key=lambda a: abs(a.zscore))
            root_cause = (
                f"Likely degradation in '{focal.service}' "
                f"({focal.metric}, z={focal.zscore:.2f})"
            )
        else:
            root_cause = "Unable to determine root cause from available context."

    return RCAHypothesis(
        root_cause=root_cause,
        confidence=confidence,
        affected_services=affected or [a.service for a in anomalies],
        evidence=evidence,
        remediations=remediations,
    )


# ---------------------------------------------------------------------------
# Agent
# ---------------------------------------------------------------------------

def forensics_agent(state: UnifiedSharedState) -> UnifiedSharedState:
    if not state.anomalies:
        state.final_report = "No anomalies to analyze."
        state.completed = True
        return state

    focal = max(state.anomalies, key=lambda a: abs(a.zscore))

    # Correlated logs
    correlated_logs = []
    if focal.trace_id:
        correlated_logs = telemetry_store.get_correlated_logs(focal.trace_id)

    # Retrieve similar past cases from feedback store
    anomaly_signatures = [f"{a.service}/{a.metric}" for a in state.anomalies]
    feedback_store = get_feedback_store()
    past_cases = feedback_store.get_similar_cases(anomaly_signatures, top_k=3)
    state.similar_past_cases = past_cases

    # G-RAG retrieval with ranked snippets + past cases
    context_snippets = _retriever.retrieve(
        anomalies=state.anomalies,
        dep_context=state.dependency_context,
        correlated_logs=correlated_logs,
        past_cases=past_cases,
    )
    state.grag_context = context_snippets
    context_block = "\n".join(context_snippets)

    try:
        llm = get_llm()

        # Turn 1: generate candidate hypotheses
        t1_response = llm.invoke([
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=TURN1_PROMPT.format(context=context_block)),
        ])
        hypotheses_text = t1_response.content

        # Turn 2: rank and produce final structured output
        t2_response = llm.invoke([
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=TURN1_PROMPT.format(context=context_block)),
            AIMessage(content=hypotheses_text),
            HumanMessage(content=TURN2_PROMPT),
        ])
        raw = t2_response.content

    except Exception as e:
        print(f"[forensics] LLM error: {e}")
        raw = ""

    hypothesis = parse_llm_response(raw, state.anomalies)
    state.hypotheses = [hypothesis]

    past_case_note = ""
    if past_cases:
        past_case_note = f"\nSimilar past cases used: {len(past_cases)}"

    state.final_report = (
        f"=== RCA Report (cycle {state.cycle_id}) ===\n"
        f"Root Cause: {hypothesis.root_cause}\n"
        f"Confidence: {hypothesis.confidence:.0%}\n"
        f"Affected Services: {', '.join(hypothesis.affected_services)}\n"
        f"{past_case_note}\n"
        f"Evidence:\n" + "\n".join(f"  • {e}" for e in hypothesis.evidence) + "\n\n"
        f"Remediations:\n" + "\n".join(f"  {i+1}. {r}" for i, r in enumerate(hypothesis.remediations))
    )

    print(f"[forensics] {state.final_report}")
    state.completed = True
    return state
