# ============================================================
# Governium Contract Agent — Lambda Container Image
# Ref: Whitepaper Phase 2 — Containerize the contract agent for Lambda
#
# REPRODUCIBILITY (Audit C-08):
#   - Base image pinned to specific Python 3.12 tag
#   - requirements.txt uses == pinned versions
#   - spaCy model pinned to version 3.7.x
#   - sentence-transformers model pinned by name (HF revision)
#
# ChromaDB data is NOT baked into the image (GDPR Art.17).
# Vector store lives on EFS, mounted at /mnt/chromadb.
# ============================================================

FROM public.ecr.aws/lambda/python:3.12.2025.03.24.11

# Install system dependencies + clean in same layer to reduce image size
RUN dnf install -y gcc gcc-c++ && dnf clean all && rm -rf /var/cache/dnf

# Copy requirements first for layer caching
COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download spaCy model at build time (compliance #19: PII detection)
# Pin to specific version for reproducibility. Validate model loads.
RUN python -m spacy download en_core_web_sm-3.7.1 --direct && \
    python -c "import spacy; nlp = spacy.load('en_core_web_sm'); print(f'spaCy model loaded: {nlp.meta[\"name\"]} v{nlp.meta[\"version\"]}')"

# Pre-download sentence-transformers model at build time
# Avoids 200MB download on first Lambda cold start
# S-03: Pin to specific HuggingFace commit hash to prevent silent embedding drift.
# If this hash is updated, ALL tenant collections must be re-ingested.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', revision='e8f8c211226b894fcb81acc59f3b34ba3efd5f42')"

# Copy application code
COPY contract_agent/ ${LAMBDA_TASK_ROOT}/contract_agent/
COPY pyproject.toml ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -e ${LAMBDA_TASK_ROOT}

# Lambda handler
CMD ["contract_agent.handler.lambda_handler"]
