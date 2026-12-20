"""Instrument provider ports without logging model inputs or outputs."""

from __future__ import annotations

from pydantic import BaseModel

from tropos.core.adapters.observability.runtime import RuntimeTelemetry
from tropos.core.application.embeddings.models import EmbeddingVector, SimilarityMetric
from tropos.core.application.ports.embeddings import EmbeddingProvider
from tropos.core.application.ports.llm import (
    LLMPort,
    StructuredCompletionRequest,
    StructuredCompletionResult,
    TextCompletionRequest,
    TextCompletionResult,
)


class ObservedLLM:
    def __init__(self, delegate: LLMPort, telemetry: RuntimeTelemetry, *, role: str) -> None:
        self._delegate = delegate
        self._telemetry = telemetry
        self._role = role

    def complete_text(self, request: TextCompletionRequest) -> TextCompletionResult:
        with self._telemetry.span("model." + self._role):
            try:
                result = self._delegate.complete_text(request)
            except Exception:
                self._telemetry.record_usage(self._role, None)
                raise
            self._telemetry.record_usage(self._role, result.metadata)
            return result

    def complete_structured[T: BaseModel](
        self, request: StructuredCompletionRequest[T]
    ) -> StructuredCompletionResult[T]:
        with self._telemetry.span("model." + self._role):
            try:
                result = self._delegate.complete_structured(request)
            except Exception:
                self._telemetry.record_usage(self._role, None)
                raise
            self._telemetry.record_usage(self._role, result.metadata)
            return result


class ObservedEmbeddingProvider:
    def __init__(self, delegate: EmbeddingProvider, telemetry: RuntimeTelemetry) -> None:
        self._delegate = delegate
        self._telemetry = telemetry

    @property
    def strategy_version(self) -> str:
        return self._delegate.strategy_version

    @property
    def model_identifier(self) -> str:
        return self._delegate.model_identifier

    @property
    def dimensions(self) -> int:
        return self._delegate.dimensions

    @property
    def similarity_metric(self) -> SimilarityMetric:
        return self._delegate.similarity_metric

    def embed_documents(self, texts: tuple[str, ...]) -> tuple[EmbeddingVector, ...]:
        with self._telemetry.span("embedding.documents"):
            return self._delegate.embed_documents(texts)

    def embed_query(self, text: str) -> EmbeddingVector:
        with self._telemetry.span("embedding.query"):
            return self._delegate.embed_query(text)
