import os
from pathlib import Path
from dotenv import load_dotenv

# Explicitly load .env from the project root, not from parent directories
load_dotenv(dotenv_path=Path(__file__).parent / ".env", override=True)

# LLM (OpenRouter)
OPENAI_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "anthropic/claude-3.5-sonnet")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://openrouter.ai/api/v1")

# Neo4j
NEO4J_URI = os.getenv("NEO4J_URI", "bolt://localhost:7687")
NEO4J_USER = os.getenv("NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("NEO4J_PASSWORD", "password")

# OpenTelemetry
OTEL_EXPORTER_ENDPOINT = os.getenv("OTEL_EXPORTER_ENDPOINT", "http://localhost:4317")
OTEL_SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "rca-framework")

# Anomaly detection thresholds
ANOMALY_ZSCORE_THRESHOLD = float(os.getenv("ANOMALY_ZSCORE_THRESHOLD", "2.5"))
METRIC_WINDOW_SIZE = int(os.getenv("METRIC_WINDOW_SIZE", "60"))  # seconds

# G-RAG
GRAG_HOP_DEPTH = int(os.getenv("GRAG_HOP_DEPTH", "2"))          # neighborhood hops
GRAG_MAX_NODES = int(os.getenv("GRAG_MAX_NODES", "20"))

# Orchestration
POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL_SECONDS", "15"))
