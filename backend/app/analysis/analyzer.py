"""Оркестратор проверки одного документа (чистая логика конвейера без БД).

Порядок: проверка типа документа (Ф-12) → обезличивание блоков → чанкирование →
проверка полноты всего договора → по каждому пункту (параллельно, с ограничением):
правила → поиск норм → LLM → проверка цитат → дедупликация.

Специфика типа документа (правила, факты, промпты, параметры) приходит только из
переданного профиля проверки; своих значений по умолчанию у анализатора нет.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from app.documents.parser import parse_document
from app.domain.annexes import AnnexIndex
from app.domain.anonymizer import anonymize_text
from app.domain.chunker import chunk_document
from app.domain.context import DocumentContext
from app.domain.crossclause import find_contradictions
from app.domain.models import (
    AnalysisReport,
    CheckStatus,
    ChunkCheckResult,
    ContractChunk,
    ParsedDocument,
    RetrievedRegulation,
)
from app.domain.profiles import CheckProfileDefinition, required_articles
from app.domain.report_md import build_markdown_report
from app.domain.validation import validate_chunk_result
from app.llm.calllog import set_current_chunk
from app.llm.client import LLMClient, LLMResponseFormatError
from app.llm.prompts import use_prompts

ProgressCallback = Callable[[int, int], Awaitable[None]]


def anonymize_document(document: ParsedDocument) -> ParsedDocument:
    """Единственная точка, где сырой текст превращается в обезличенный (Р-7).

    Обезличиваются и блоки, и фрагменты текста в отчёте об извлечении (заголовки
    приложений, цитаты ссылок на них): отчёт тоже сохраняется в БД.
    """
    extraction = document.extraction
    if extraction is not None:
        extraction = extraction.model_copy(
            update={
                "annexes": [
                    annex.model_copy(update={"title": anonymize_text(annex.title)})
                    for annex in extraction.annexes
                ],
                "annex_references": [
                    ref.model_copy(update={"quote": anonymize_text(ref.quote)})
                    for ref in extraction.annex_references
                ],
            }
        )
    return ParsedDocument(
        filename=document.filename,
        blocks=[
            block.model_copy(update={"text": anonymize_text(block.text)})
            for block in document.blocks
        ],
        extraction=extraction,
    )


class ContractAnalyzer:
    def __init__(
        self,
        knowledge_base,
        llm_client: LLMClient,
        *,
        profile: CheckProfileDefinition,
        params: Mapping[str, Any] | None = None,
        top_k: int = 3,
        max_parallel: int = 5,
    ) -> None:
        """`params` — параметры принятой версии профиля из БД; по умолчанию — из реестра."""
        self._knowledge_base = knowledge_base
        self._llm_client = llm_client
        self._profile = profile
        self._params = dict(profile.params if params is None else params)
        self._top_k = top_k
        self._max_parallel = max(1, max_parallel)
        self._required_articles = required_articles(self._params)

    @property
    def profile(self) -> CheckProfileDefinition:
        return self._profile

    async def analyze(self, path: str | Path) -> AnalysisReport:
        return await self.analyze_document(parse_document(path))

    async def _search(self, query: str) -> list[RetrievedRegulation]:
        result = self._knowledge_base.search(query, top_k=self._top_k)
        if inspect.isawaitable(result):
            result = await result
        return list(result)

    async def analyze_document(
        self,
        document: ParsedDocument,
        *,
        progress: ProgressCallback | None = None,
        type_confirmed: bool = False,
        context: DocumentContext | None = None,
    ) -> AnalysisReport:
        """`type_confirmed` — пользователь подтвердил тип, хотя он не совпал с видом по тексту."""
        if not type_confirmed and not self._profile.matches_document(document):
            msg = self._profile.mismatch_message
            return AnalysisReport(
                filename=document.filename,
                supported_document=False,
                message=msg,
                chunks_total=0,
                results=[],
                markdown=build_markdown_report(
                    document.filename, [], supported_document=False, message=msg
                ),
            )

        with use_prompts(self._profile.prompts):
            return await self._analyze_supported(document, progress, context)

    async def _analyze_supported(
        self,
        document: ParsedDocument,
        progress: ProgressCallback | None,
        context: DocumentContext | None = None,
    ) -> AnalysisReport:
        document = anonymize_document(document)
        chunks = chunk_document(document)
        facts = self._profile.rules.extract_facts(chunks)
        document_text = "\n".join(block.text for block in document.blocks)
        set_context = getattr(self._knowledge_base, "set_document_context", None)
        if set_context is not None:
            set_context(document_text)
        technical: list[ChunkCheckResult] = []
        required_term_results = await self._check_document_requirements(
            chunks, document_text, technical, AnnexIndex.from_blocks(document.blocks), context
        )
        required_by_chunk: dict[str, list[ChunkCheckResult]] = {}
        for result in required_term_results:
            required_by_chunk.setdefault(result.chunk_id, []).append(result)

        semaphore = asyncio.Semaphore(self._max_parallel)
        done = 0
        lock = asyncio.Lock()
        retrievals: dict[str, list[RetrievedRegulation]] = {}
        if progress is not None:
            await progress(0, len(chunks))

        async def run(chunk: ContractChunk) -> list[ChunkCheckResult]:
            nonlocal done
            async with semaphore:
                token = set_current_chunk(chunk.chunk_id)
                try:
                    results = await self._check_chunk(chunk, document_text, retrievals, facts)
                finally:
                    set_current_chunk(None)
                    del token
                if progress is not None:
                    async with lock:
                        done += 1
                        await progress(done, len(chunks))
            return results + required_by_chunk.get(chunk.chunk_id, [])

        tasks = [asyncio.create_task(run(chunk)) for chunk in chunks]
        try:
            per_chunk = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        results = technical + [item for chunk_results in per_chunk for item in chunk_results]
        results.extend(required_by_chunk.get("document", []))
        if self._params.get("cross_clause", True):
            # Межпунктовые противоречия: сроки, суммы, ставки, права и ссылки (детерминированно).
            results.extend(find_contradictions(document.blocks, chunks))
        results = _deduplicate_results(results)

        return AnalysisReport(
            filename=document.filename,
            supported_document=True,
            message="Анализ завершён.",
            chunks_total=len(chunks),
            results=results,
            markdown=build_markdown_report(document.filename, results),
            blocks=document.blocks,
            chunks=chunks,
            retrievals=retrievals,
        )

    async def _check_chunk(
        self,
        chunk: ContractChunk,
        document_text: str,
        retrievals: dict[str, list[RetrievedRegulation]],
        facts: Any,
    ) -> list[ChunkCheckResult]:
        results: list[ChunkCheckResult] = []
        rule_evaluation = self._profile.rules.check_chunk(
            chunk, document_text, self._knowledge_base, facts
        )
        results.extend(rule_evaluation.findings)

        found = await self._search(chunk.text)
        retrievals[chunk.chunk_id] = found
        regulations = found
        if not regulations:
            results.append(
                ChunkCheckResult(
                    chunk_id=chunk.chunk_id,
                    status=CheckStatus.NOT_APPLICABLE,
                    comment="Релевантные нормы не найдены.",
                    origin="llm_chunk",
                )
            )
            return results

        try:
            llm_results = await self._llm_client.check_chunk(chunk, regulations)
            for llm_result in llm_results:
                checked = validate_chunk_result(llm_result, chunk, regulations)
                checked.origin = "llm_chunk"
                results.append(checked)
        except LLMResponseFormatError as error:
            results.append(
                _technical_error(
                    chunk.chunk_id,
                    "Пункт не проверен: модель дважды вернула ответ в некорректном формате.",
                    error,
                    regulations,
                )
            )
        except Exception as error:
            results.append(
                _technical_error(
                    chunk.chunk_id,
                    "Пункт не проверен из-за технической ошибки языковой модели.",
                    error,
                    regulations,
                )
            )
        return results

    async def _check_document_requirements(
        self,
        chunks: list[ContractChunk],
        document_text: str,
        technical_results: list[ChunkCheckResult],
        annexes: AnnexIndex,
        context: DocumentContext | None,
    ) -> list[ChunkCheckResult]:
        checker = (
            getattr(self._llm_client, "check_required_terms", None)
            if self._profile.prompts.required_terms
            else None
        )
        evidence = None
        regulations = (
            self._required_term_regulations() if checker and len(document_text) <= 30_000 else []
        )
        if regulations:
            try:
                token = set_current_chunk("document")
                try:
                    evidence = await checker(chunks, regulations)
                finally:
                    set_current_chunk(None)
                    del token
            except Exception as error:
                technical_results.append(
                    ChunkCheckResult(
                        chunk_id="document",
                        status=CheckStatus.ERROR,
                        comment=(
                            "Семантическую проверку полноты выполнить не удалось. "
                            "Применены базовые правила."
                        ),
                        validation_notes=[f"{type(error).__name__}: {error}"],
                        origin="llm_document",
                    )
                )
        return self._profile.rules.check_document(
            chunks,
            self._knowledge_base,
            evidence=evidence,
            params=self._params,
            annexes=annexes,
            context=context,
        )

    def _required_term_regulations(self) -> list[RetrievedRegulation]:
        regulations: list[RetrievedRegulation] = []
        for article in self._required_articles:
            regulations.extend(
                RetrievedRegulation(regulation=item, similarity_score=1.0)
                for item in self._knowledge_base.find_by_article(article)
            )
        return regulations


def _technical_error(
    chunk_id: str,
    comment: str,
    error: Exception,
    regulations: list[RetrievedRegulation],
) -> ChunkCheckResult:
    return ChunkCheckResult(
        chunk_id=chunk_id,
        status=CheckStatus.ERROR,
        comment=comment + " Повторите проверку.",
        retrieval_score=regulations[0].similarity_score if regulations else None,
        validation_notes=[f"{type(error).__name__}: {error}"],
        origin="llm_chunk",
    )


def _deduplicate_results(results: list[ChunkCheckResult]) -> list[ChunkCheckResult]:
    """Keep the first equivalent finding; deterministic rules are added first."""
    unique: list[ChunkCheckResult] = []
    seen: set[tuple[str, str, str, str]] = set()
    for result in results:
        if result.status in {CheckStatus.OK, CheckStatus.NOT_APPLICABLE, CheckStatus.ERROR}:
            unique.append(result)
            continue
        key = dedup_key(result)
        if key in seen:
            continue
        seen.add(key)
        unique.append(result)
    return unique


def dedup_key(result: ChunkCheckResult) -> tuple[str, str, str, str]:
    return (
        result.chunk_id,
        " ".join(result.source.lower().split()),
        " ".join(result.contract_quote.lower().split()),
        " ".join(result.law_quote.lower().split()),
    )
