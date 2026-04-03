def get_embedding_function():
    """
    Multilingual embedding model — handles Bulgarian, English, and cross-language queries.
    Single source of truth: used by both ingestion and search.

    WARNING (S-03): Model weights are pinned by commit hash in the Dockerfile.
    Changing the model or its version requires full re-ingestion of ALL tenant
    collections — existing embeddings will be incompatible with new vectors.

    LOCAL DEV WARNING: In the Lambda container, this loads the pre-downloaded
    model (pinned revision). In local dev, SentenceTransformerEmbeddingFunction
    downloads the LATEST version from HuggingFace — which may differ from
    production. Do NOT ingest documents locally and then deploy those vectors
    to production EFS. Always re-ingest in the target environment.
    """
    from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
    return SentenceTransformerEmbeddingFunction(
        model_name="paraphrase-multilingual-MiniLM-L12-v2"
    )
