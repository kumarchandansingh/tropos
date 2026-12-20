"""Compose operational retrieval strategies from runtime settings."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from tropos.core.adapters.embeddings.ollama import OllamaEmbeddingProvider
from tropos.core.adapters.embeddings.openai import OpenAIEmbeddingProvider
from tropos.core.adapters.embeddings.sqlite import SQLiteEmbeddingRepository
from tropos.core.adapters.observability.providers import ObservedEmbeddingProvider
from tropos.core.adapters.observability.runtime import RuntimeTelemetry
from tropos.core.adapters.retrieval.exact_vector import ExactVectorKnowledgeRetriever
from tropos.core.adapters.retrieval.hybrid_rrf import HybridRrfKnowledgeRetriever
from tropos.core.adapters.retrieval.sqlite_fts import SQLiteFtsKnowledgeRetriever
from tropos.core.application.embeddings.materialize import (
    EmbeddingMaterializationResult,
    MaterializeEmbeddings,
)
from tropos.core.application.ports.embeddings import EmbeddingProvider
from tropos.core.application.ports.retrieval import KnowledgeChunkRetriever
from tropos.core.runtime_config import (
    EmbeddingRuntimeSettings,
    RetrievalStrategy,
)


@dataclass(frozen=True, slots=True)
class RetrievalRuntime:
    retriever: KnowledgeChunkRetriever
    materialization: EmbeddingMaterializationResult | None


def _embedding_provider(settings: EmbeddingRuntimeSettings) -> EmbeddingProvider:
    if settings.provider == "ollama":
        return OllamaEmbeddingProvider(model=settings.model, dimensions=settings.dimensions)
    if settings.provider == "openai":
        return OpenAIEmbeddingProvider(
            api_key=settings.require_api_key(),
            model=settings.model,
            dimensions=settings.dimensions,
        )
    raise RuntimeError(f"unsupported embedding provider: {settings.provider}")


def materialize_runtime_embeddings(
    *,
    database_path: str | Path,
    settings: EmbeddingRuntimeSettings,
    telemetry: RuntimeTelemetry | None = None,
) -> EmbeddingMaterializationResult:
    provider = _embedding_provider(settings)
    if telemetry is not None:
        provider = ObservedEmbeddingProvider(provider, telemetry)
    repository = SQLiteEmbeddingRepository(database_path)
    return MaterializeEmbeddings(
        provider=provider,
        repository=repository,
    ).execute()


def build_runtime_retrieval(
    *,
    database_path: str | Path,
    strategy: RetrievalStrategy,
    embedding_settings: EmbeddingRuntimeSettings,
    materialize_missing: bool = False,
    telemetry: RuntimeTelemetry | None = None,
) -> RetrievalRuntime:
    lexical = SQLiteFtsKnowledgeRetriever(database_path)
    if strategy is RetrievalStrategy.BM25:
        return RetrievalRuntime(retriever=lexical, materialization=None)

    provider = _embedding_provider(embedding_settings)
    if telemetry is not None:
        provider = ObservedEmbeddingProvider(provider, telemetry)
    repository = SQLiteEmbeddingRepository(database_path)
    materialization = (
        MaterializeEmbeddings(provider=provider, repository=repository).execute()
        if materialize_missing
        else None
    )
    if not materialize_missing:
        missing = repository.missing_current_chunks(
            embedding_strategy_version=provider.strategy_version,
            limit=1,
        )
        if missing:
            raise RuntimeError(
                "Semantic index is incomplete for the configured embedding strategy. "
                "Run 'tropos embeddings materialize' or use Build semantic index before "
                "selecting dense_exact or hybrid_rrf."
            )
    dense = ExactVectorKnowledgeRetriever(
        provider=provider,
        repository=repository,
    )
    if strategy is RetrievalStrategy.DENSE_EXACT:
        return RetrievalRuntime(retriever=dense, materialization=materialization)
    if strategy is RetrievalStrategy.HYBRID_RRF:
        return RetrievalRuntime(
            retriever=HybridRrfKnowledgeRetriever(
                lexical=lexical,
                dense=dense,
            ),
            materialization=materialization,
        )
    raise AssertionError(f"unsupported retrieval strategy: {strategy}")
