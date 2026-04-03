import json
import logging

from .source import DataSource
from .hardcoded import HardcodedSource
from . import get_embedding_function

logger = logging.getLogger(__name__)


class ContractSource(DataSource):
    """
    RAG-backed data source — searches ingested contract documents via ChromaDB.

    Supports tenant-scoped, multi-level collections with metadata filtering:
      - Collection naming: tenant_{id}_level_{n} (7 per tenant, levels 0-6)
      - Metadata filtering: book_type, document_type at query time (ADR #12)
      - Backward compat: no tenant_id = single 'fidic_documents' collection (local dev)

    Falls back to HardcodedSource when no documents are loaded.
    """

    def __init__(self, vector_store_path: str = None, tenant_id: str = None,
                 allowed_levels: list = None, book_type_filter: str = None):
        """
        Args:
            vector_store_path: Path to ChromaDB persistent storage.
            tenant_id: Tenant identifier for collection scoping.
                If None, uses legacy single-collection mode.
            allowed_levels: List of sensitivity levels (0-6) this user can access.
                Derived from RBAC config. Default [0] (public only).
            book_type_filter: If set, only return chunks with this book_type.
                Values: red, yellow, silver, gold, mdb, white (ADR #12).
        """
        import os
        self.fallback = HardcodedSource()
        self.collections = []
        self.tenant_id = tenant_id
        self.book_type_filter = book_type_filter

        if allowed_levels is None:
            # Default to public-only access. Callers must explicitly pass
            # allowed_levels from RBAC config for higher sensitivity.
            # Local dev (no tenant_id) uses legacy single-collection mode
            # which bypasses level scoping entirely.
            allowed_levels = [0]

        if vector_store_path is None:
            from ..config import EFS_MOUNT_PATH
            vector_store_path = EFS_MOUNT_PATH

        if not os.path.exists(vector_store_path):
            logger.info("No vector store directory at %s, using hardcoded fallback", vector_store_path)
            return

        try:
            import chromadb
            client = chromadb.PersistentClient(path=vector_store_path)
            embedding_fn = get_embedding_function()

            if tenant_id:
                # Multi-tenant mode: open tenant_{id}_level_{n} collections
                for level in allowed_levels:
                    col_name = f"tenant_{tenant_id}_level_{level}"
                    try:
                        col = client.get_collection(col_name, embedding_function=embedding_fn)
                        if col.count() > 0:
                            self.collections.append(col)
                    except ValueError:
                        # Collection doesn't exist yet — normal for new tenants
                        pass
                    except Exception as e:
                        logger.error("Unexpected error loading collection %s: %s", col_name, e, exc_info=True)
                total = sum(c.count() for c in self.collections)
                logger.info("Loaded %d tenant collections (%d chunks) for tenant %s",
                            len(self.collections), total, tenant_id)
            else:
                # Legacy single-collection mode (local dev backward compat)
                try:
                    col = client.get_collection("fidic_documents", embedding_function=embedding_fn)
                    if col.count() > 0:
                        self.collections.append(col)
                    logger.info("Loaded legacy vector store: %d chunks", col.count())
                except Exception as e:
                    logger.info("No legacy vector store found: %s", e)

        except Exception as e:
            logger.warning("Failed to initialize vector store: %s", e)

    def search(self, query: str, top_k: int = 5) -> list:
        """
        Semantic search over ingested documents.

        Searches across all allowed-level collections, merges results,
        and sorts by distance. Applies book_type metadata filter if set.

        Confidence thresholds (validated against test data):
          HIGH   < 0.40  — direct match, trust it
          MEDIUM 0.40–0.60 — related content, use with caveat
          LOW    0.60–0.80 — weak match, warn the engineer
          NONE   > 0.80  — irrelevant, say so
        """
        if not self.collections:
            logger.warning("No collections loaded — falling back to hardcoded data. "
                           "Results may not reflect the client's actual contract.")
            return self.fallback.search(query, top_k)

        all_chunks = []

        for collection in self.collections:
            try:
                query_kwargs = {
                    "query_texts": [query],
                    "n_results": min(top_k, collection.count()),
                }

                # Metadata filtering (ADR #12)
                where_filter = self._build_where_filter()
                if where_filter:
                    query_kwargs["where"] = where_filter

                results = collection.query(**query_kwargs)

                for i in range(len(results["documents"][0])):
                    distance = results["distances"][0][i] if results.get("distances") else None
                    meta = results["metadatas"][0][i]
                    confidence = self._distance_to_confidence(distance)

                    # Deserialize JSON-encoded metadata fields
                    pages_raw = meta.get("pages", "[]")
                    pages = json.loads(pages_raw) if isinstance(pages_raw, str) else pages_raw
                    dsids_raw = meta.get("data_subject_ids", "[]")
                    data_subject_ids = json.loads(dsids_raw) if isinstance(dsids_raw, str) else dsids_raw

                    all_chunks.append({
                        "text": results["documents"][0][i],
                        "source": meta.get("source", "unknown"),
                        "heading": meta.get("heading", ""),
                        "doc_type": meta.get("doc_type", ""),
                        "pages": pages,
                        "book_type": meta.get("book_type", ""),
                        "document_type": meta.get("document_type", ""),
                        "data_subject_ids": data_subject_ids,
                        "sensitivity_level": meta.get("sensitivity_level", 0),
                        "distance": distance,
                        "confidence": confidence,
                    })

            except Exception as e:
                logger.warning("Search failed on collection: %s", e)
                continue

        if not all_chunks:
            logger.warning("ChromaDB returned no results — falling back to hardcoded data.")
            return self.fallback.search(query, top_k)

        # Sort by distance (best matches first), take top_k
        all_chunks.sort(key=lambda c: c.get("distance", 999))
        return all_chunks[:top_k]

    def _build_where_filter(self) -> dict:
        """Build ChromaDB where clause from active filters."""
        conditions = {}
        if self.book_type_filter:
            conditions["book_type"] = self.book_type_filter
        return conditions if conditions else None

    @staticmethod
    def _distance_to_confidence(distance: float) -> str:
        """Convert embedding distance to confidence label."""
        if distance is None:
            return "NONE"
        if distance < 0.40:
            return "HIGH"
        if distance < 0.60:
            return "MEDIUM"
        if distance < 0.80:
            return "LOW"
        return "NONE"

    def get_document_structure(self, source_filename: str = None) -> list:
        """
        Reconstruct TOC from chunk headings.
        Searches across all loaded collections.
        """
        if not self.collections:
            return []

        headings = []
        seen = set()

        for collection in self.collections:
            try:
                if source_filename:
                    results = collection.get(where={"source": source_filename})
                else:
                    results = collection.get()

                entries = list(zip(results["metadatas"], results["documents"]))
                entries.sort(key=lambda x: x[0].get("chunk_index", 0))

                for meta, doc in entries:
                    heading = meta.get("heading", "").strip()
                    source = meta.get("source", "unknown")
                    key = f"{source}:{heading}"

                    if heading and key not in seen:
                        seen.add(key)
                        headings.append({
                            "heading": heading,
                            "source": source,
                            "pages": meta.get("pages", "[]"),
                        })
            except Exception as e:
                logger.warning("Structure query failed: %s", e)

        return headings

    def get_deadline(self, clause: str) -> dict:
        """
        Get deadline for a clause.
        Phase 1 fallback — hardcoded. Phase 5 will implement
        contract-backed extraction via search results.
        """
        return self.fallback.get_deadline(clause)

    def get_chain(self, event_type: str) -> dict:
        """
        Get procedural chain. Hardcoded chains are authoritative,
        but contract text is attached for reference.
        """
        return self.fallback.get_chain(event_type)
