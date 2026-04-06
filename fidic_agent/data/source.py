class DataSource:
    """Abstract interface for contract data. All tools use this."""

    def search(self, query: str, top_k: int = 5) -> list:
        """Semantic search — returns relevant document chunks."""
        raise NotImplementedError

    def get_deadline(self, clause: str) -> dict:
        """Direct lookup by clause number."""
        raise NotImplementedError

    def get_chain(self, event_type: str) -> dict:
        """Get procedural chain for an event type."""
        raise NotImplementedError
