def get_embedding_function():
    """
    Multilingual embedding model — handles Bulgarian, English, and cross-language queries.
    Single source of truth: used by both ingestion and search.
    """
    from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
    return SentenceTransformerEmbeddingFunction(
        model_name="paraphrase-multilingual-MiniLM-L12-v2"
    )
