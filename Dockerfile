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

# Pinned to SHA256 manifest digest (DEC-040 hardened 2026-04-12).
# The prior date-pinned tag public.ecr.aws/lambda/python:3.12.2025.03.24.11
# was garbage-collected by AWS. SHA digests are truly immutable — AWS cannot
# rotate or GC a digest-pinned reference without publishing the same bytes,
# which is the strongest guarantee possible.
# Current reference: public.ecr.aws/lambda/python:3.12 multi-arch manifest
# captured 2026-04-12. To update, pull :3.12 and update the digest below.
FROM public.ecr.aws/lambda/python@sha256:c30b14d7908c1ca45ad97b9cd49008a65f5c2df96ab49c7cec596a629da424dd

# Install system dependencies + clean in same layer to reduce image size
RUN dnf install -y gcc gcc-c++ && dnf clean all && rm -rf /var/cache/dnf

# Copy requirements first for layer caching
COPY requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r requirements.txt

# Pre-download spaCy model at build time (compliance #19: PII detection)
# Pin to specific version for reproducibility. Validate model loads.
#
# en_core_web_sm-3.7.1 — English PII NER for EN queries and as
# fallback NER for other languages. Personal name detection for
# all languages (EN, BG, AR, ZH, etc.) is supplemented by a
# focused Bedrock Sonnet call (DEC-059 expanded) in the external
# search path (router._extract_names_via_llm). bg_core_news_sm
# does NOT exist in spaCy's official model registry (confirmed
# 2026-04-12: 404 on GitHub for every version). Regex PII
# patterns (phone, email, UNIK) fire for all languages regardless
# of the NER model.
RUN python -m spacy download en_core_web_sm-3.7.1 --direct && \
    python -c "import spacy; nlp = spacy.load('en_core_web_sm'); print(f'spaCy: {nlp.meta[\"name\"]} v{nlp.meta[\"version\"]}')"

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
