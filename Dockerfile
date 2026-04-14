# ============================================================
# Governium Contract Agent — Lambda Container Image
# Ref: Whitepaper Phase 2 — Containerize the contract agent for Lambda
#
# REPRODUCIBILITY (Audit C-08):
#   - Base image pinned to specific Python 3.12 tag
#   - requirements.txt uses == pinned versions
#   - spaCy LIBRARY pinned via requirements.txt (no model download)
#   - sentence-transformers model pinned by name (HF revision)
#
# ChromaDB data is NOT baked into the image (GDPR Art.17).
# Vector store lives on EFS at /mnt/efs/chromadb/ (DEC-063 pending —
# Option X single-access-point topology; prior path was /mnt/chromadb
# via a chromadb-scoped access point).
#
# spaCy models live on EFS at /mnt/efs/models/spacy/{model_name}/
# (DEC-063 pending). The image only ships the spaCy library; all
# 22+1 per-language models and the xx_ent_wiki_sm multilingual
# fallback are loaded at runtime via pii._load_spacy_model. This
# keeps the image small (~15-20 MB smaller than the previous
# en_core_web_sm bundle) and lets the model roster be updated
# without rebuilding the container.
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

# NOTE: NO spaCy model is downloaded at image build time. The
# spaCy Python package itself is installed via requirements.txt;
# the actual NER models (en_core_web_sm, xx_ent_wiki_sm, and the
# 20 other per-language models) live on EFS at
# /mnt/efs/models/spacy/ and are loaded by pii._load_spacy_model
# with an LRU cache at runtime (DEC-063 pending). This is
# intentional and NOT a missing step — see the header comment.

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
