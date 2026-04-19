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
# (DEC-063 pending). The image no longer bundles any spaCy language
# models; all 22 per-language models plus the xx_ent_wiki_sm
# multilingual fallback are loaded at runtime from EFS via
# pii._load_spacy_model with an LRU cache.
#
# Cold-start impact: the dominant factor remains EFS mount
# attachment (~200-500 ms one-time at container init), which was
# already present for ChromaDB and is unchanged by Option X. The
# image-footprint change from removing ~15-20 MB of language-model
# data is negligible relative to the ~3.9 GB image total. The real
# benefit of EFS-resident models is operational: the roster can be
# updated without rebuilding the container.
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
#
# Bake sentence-transformers model at /var/task/hf_cache/ (read-only at Lambda
# runtime; readable OK for model loads). Lambda init-time code in
# contract_agent/data/__init__.py creates /tmp/hf_cache/ (writable) and
# symlinks hub/ subdir to enable HF library metadata writes at runtime.
# See T081 diagnostic + state/BACKEND_STATE.md § Cycle 3 Option 1 hybrid for full rationale.
RUN mkdir -p /var/task/hf_cache/hub && \
    python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', revision='e8f8c211226b894fcb81acc59f3b34ba3efd5f42', cache_folder='/var/task/hf_cache/hub')" && \
    mkdir -p /var/task/hf_cache/hub/models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/refs && \
    echo -n 'e8f8c211226b894fcb81acc59f3b34ba3efd5f42' > /var/task/hf_cache/hub/models--sentence-transformers--paraphrase-multilingual-MiniLM-L12-v2/refs/main

# Verify baked cache works in offline mode (catches bake regressions at CI time
# rather than at Lambda cold-start). If ST library rename, path convention
# changes, or the bake silently produces a broken layout, this RUN fails
# and the image build fails — broken image never reaches ECR.
#
# Note: this self-test verifies the BAKE at /var/task/hf_cache/hub/ only.
# The runtime symlink chain (/tmp/hf_cache/hub -> /var/task/hf_cache/hub) is
# installed by contract_agent/data/__init__.py::_setup_hf_cache_runtime()
# at Lambda cold-start and is covered by tests/test_embedding_cache.py.
RUN HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 HF_HOME=/var/task/hf_cache \
    python -c "from sentence_transformers import SentenceTransformer; \
m = SentenceTransformer('sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2', cache_folder='/var/task/hf_cache/hub'); \
v = m.encode(['bake verification']); \
assert len(v[0]) == 384, f'expected 384-dim, got {len(v[0])}'; \
print(f'Dockerfile bake self-test PASSED — {len(v[0])}-dim vector')"

# Copy application code
COPY contract_agent/ ${LAMBDA_TASK_ROOT}/contract_agent/
COPY pyproject.toml ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -e ${LAMBDA_TASK_ROOT}

# Lambda handler
CMD ["contract_agent.handler.lambda_handler"]
