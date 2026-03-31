import json
from .source import DataSource
from .hardcoded import HardcodedSource
from . import get_embedding_function


class ContractSource(DataSource):
    """
    RAG-backed data source — searches ingested contract documents via ChromaDB.
    Falls back to HardcodedSource when no documents are loaded.
    """

    def __init__(self, vector_store_path: str = None):
        import os
        self.fallback = HardcodedSource()
        self.collection = None

        if vector_store_path is None:
            vector_store_path = os.path.join(
                os.path.dirname(__file__), "..", "..", "vector_store"
            )

        if os.path.exists(vector_store_path):
            try:
                import chromadb
                client = chromadb.PersistentClient(path=vector_store_path)
                embedding_fn = get_embedding_function()
                self.collection = client.get_collection(
                    "fidic_documents",
                    embedding_function=embedding_fn
                )
                count = self.collection.count()
                print(f"[ContractSource] Loaded vector store: {count} chunks")
            except Exception as e:
                print(f"[ContractSource] No vector store found, using fallback: {e}")
                self.collection = None
        else:
            print("[ContractSource] No vector store directory, using hardcoded fallback")

    def search(self, query: str, top_k: int = 5) -> list:
        """
        Semantic search over ingested documents.
        Returns list of dicts with text, source, metadata, and confidence.
        Confidence thresholds (validated against test data):
          HIGH   < 0.40  — direct match, trust it
          MEDIUM 0.40–0.60 — related content, use with caveat
          LOW    0.60–0.80 — weak match, warn the engineer
          NONE   > 0.80  — irrelevant, say so
        """
        if self.collection is None or self.collection.count() == 0:
            return self.fallback.search(query, top_k)

        try:
            results = self.collection.query(
                query_texts=[query],
                n_results=top_k
            )

            chunks = []
            for i in range(len(results["documents"][0])):
                distance = results["distances"][0][i] if results.get("distances") else None
                confidence = self._distance_to_confidence(distance)

                chunks.append({
                    "text": results["documents"][0][i],
                    "source": results["metadatas"][0][i].get("source", "unknown"),
                    "heading": results["metadatas"][0][i].get("heading", ""),
                    "doc_type": results["metadatas"][0][i].get("doc_type", ""),
                    "pages": results["metadatas"][0][i].get("pages", "[]"),
                    "distance": distance,
                    "confidence": confidence,
                })

            return chunks

        except Exception as e:
            print(f"[ContractSource] Search failed: {e}")
            return self.fallback.search(query, top_k)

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
        If no filename given, returns structure for all documents.
        """
        if self.collection is None or self.collection.count() == 0:
            return []

        try:
            if source_filename:
                results = self.collection.get(
                    where={"source": source_filename}
                )
            else:
                results = self.collection.get()

            headings = []
            seen = set()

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

            return headings

        except Exception as e:
            print(f"[ContractSource] Structure query failed: {e}")
            return []

    def get_deadline(self, clause: str) -> dict:
        """
        Get deadline for a clause.
        Currently hardcoded — Day 13 will implement real contract-backed extraction.
        """
        return self.fallback.get_deadline(clause)

    def get_chain(self, event_type: str) -> dict:
        """
        Get procedural chain. Hardcoded chains are authoritative,
        but contract text is attached for reference.
        """
        return self.fallback.get_chain(event_type)
