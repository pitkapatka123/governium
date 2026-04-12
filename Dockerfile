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

# Pre-download spaCy models at build time (compliance #19: PII detection)
# Pin to specific versions for reproducibility. Validate models load.
#
# Two models are installed side-by-side:
#   - en_core_web_sm-3.7.1 — English PII NER for EN queries and
#     the EN-side post-translation scrub (existing).
#   - bg_core_news_sm-3.7.0 — Bulgarian PII NER for BG queries and
#     the BG-side pre-translation scrub (cycle-2 P1-2 / S15). Without
#     this model the NER pass in pii.detect_pii(text, lang="bg") would
#     fall through to the en_core_web_sm fallback which cannot detect
#     Cyrillic personal names, leaving "Иван Петров" in plaintext as
#     the query flows into Bedrock invocation logs.
#
# Both pinned to the spaCy 3.7.x model line for model-compatibility
# parity — en_core_web_sm 3.7.1 pairs with bg_core_news_sm 3.7.0,
# the matching Bulgarian model release on the 3.7.x train.
RUN python -m spacy download en_core_web_sm-3.7.1 --direct && \
    python -m spacy download bg_core_news_sm-3.7.0 --direct && \
    python -c "import spacy; nlp_en = spacy.load('en_core_web_sm'); nlp_bg = spacy.load('bg_core_news_sm'); print(f'spaCy EN: {nlp_en.meta[\"name\"]} v{nlp_en.meta[\"version\"]}'); print(f'spaCy BG: {nlp_bg.meta[\"name\"]} v{nlp_bg.meta[\"version\"]}')"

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
