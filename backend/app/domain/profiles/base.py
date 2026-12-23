"""Профиль проверки: всё, что отличает проверку одного типа документа от другого.

Профиль версионируется и задаёт правила, промпты, источники норм и извлечение фактов.
Анализатор и конвейер не знают о конкретных типах документов: они получают профиль
явно и не подставляют чужой, если нужного нет.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.domain.annexes import AnnexIndex
from app.domain.context import DocumentContext, FactSpec
from app.domain.models import (
    ChunkCheckResult,
    ContractChunk,
    ParsedDocument,
    RequiredTermEvidence,
)
from app.domain.ports import ArticleLookup
from app.domain.rules import HardConstraintEvaluation


@dataclass(frozen=True, slots=True)
class PromptSet:
    """Промпты профиля. Проверка полноты договора необязательна."""

    chunk_check: str
    chunk_repair: str
    rerank: str
    required_terms: str | None = None
    required_terms_repair: str | None = None

    def fingerprint(self) -> dict[str, str]:
        hashes = {
            "chunk_check": _hash(self.chunk_check, self.chunk_repair),
            "rerank": _hash(self.rerank),
        }
        if self.required_terms:
            hashes["required_terms"] = _hash(self.required_terms, self.required_terms_repair or "")
        return hashes


@dataclass(frozen=True, slots=True)
class SourceRef:
    """Нормативный источник, которым ограничен поиск норм профиля."""

    id: str
    title: str
    url: str | None = None


class ProfileRules(Protocol):
    """Детерминированная часть проверки, своя у каждого профиля."""

    def extract_facts(self, chunks: list[ContractChunk]) -> Any:
        """Факты документа, нужные правилам пунктов (например, режим работы)."""

    def check_chunk(
        self,
        chunk: ContractChunk,
        document_text: str,
        knowledge_base: ArticleLookup,
        facts: Any,
    ) -> HardConstraintEvaluation:
        """Нарушения в одном пункте."""

    def check_document(
        self,
        chunks: list[ContractChunk],
        knowledge_base: ArticleLookup,
        *,
        evidence: list[RequiredTermEvidence] | None,
        params: Mapping[str, Any],
        annexes: AnnexIndex,
        context: DocumentContext | None,
    ) -> list[ChunkCheckResult]:
        """Замечания уровня всего документа (обязательные условия и т. п.).

        Условие, вынесенное в отсутствующее приложение, не считается отсутствующим:
        вместо замечания — пометка об ограничении проверки.
        """


@dataclass(frozen=True, slots=True)
class ContextSpec:
    """Контекст, без которого применимость норм профиля не определить."""

    facts: tuple[FactSpec, ...]
    extract: Callable[..., DocumentContext]  # (blocks, *, evaluation_date) -> контекст
    missing: Callable[[DocumentContext], list[FactSpec]]
    blocking_reason: Callable[[DocumentContext], str | None]
    evaluation_date_fact: str = "evaluation_date"


@dataclass(frozen=True, slots=True)
class CheckProfileDefinition:
    document_type_id: str
    version: int
    title: str
    sources: tuple[SourceRef, ...]
    params: Mapping[str, Any]
    prompts: PromptSet
    rules: ProfileRules
    matches_document: Callable[[ParsedDocument], bool]
    mismatch_code: str
    mismatch_message: str
    # Профиль активируется при начальной настройке только если его нормативная база
    # поставляется вместе с сервисом. Иначе версию принимает администратор.
    active_by_default: bool = False
    context: ContextSpec | None = None
    notes: str = field(default="")

    @property
    def key(self) -> tuple[str, int]:
        return self.document_type_id, self.version

    @property
    def source_ids(self) -> tuple[str, ...]:
        return tuple(source.id for source in self.sources)


def required_articles(params: Mapping[str, Any]) -> tuple[str, ...]:
    """Статьи для проверки полноты из параметров профиля; без значений по умолчанию."""
    return tuple(str(item) for item in params.get("required_articles", ()))


def _hash(*parts: str) -> str:
    return hashlib.sha256("\n---\n".join(parts).encode("utf-8")).hexdigest()[:16]
