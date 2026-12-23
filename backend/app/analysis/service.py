"""Жизненный цикл проверки: создание, выполнение в воркере, сохранение результата.

Инварианты:
- исходный файл не сохраняется: текст извлекается, проверяется тип и обезличивается
  при загрузке, воркер берёт готовые блоки из documents.blocks (НФ-04);
- документы, загруженные до этого (storage_key есть, blocks нет), обрабатываются по
  старому пути: файл разбирается и удаляется сразу после извлечения текста;
- в БД пишется только обезличенный текст;
- технические сбои отделены от юридических замечаний; при сбое LLM сохраняются
  замечания правил, проверка помечается is_partial (частичный результат лучше отказа);
- снимок входа (версии нормативки, модели, промпты, параметры) — в analyses.snapshot (НФТ-7);
- проверка идёт только по активной принятой версии профиля выбранного типа документа:
  нет такой версии — запуск блокируется, другой профиль или вся нормативная база
  вместо неё не подставляются.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.audit.service import log_event
from app.core.config import Settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.models import (
    Analysis,
    AnalysisChunk,
    AnalysisStatus,
    CheckProfile,
    Document,
    DocumentType,
    Finding,
    FindingCitation,
    FindingOrigin,
    LLMCall,
    ProfileSource,
    RegulationVersion,
    RegulationVersionStatus,
    Retrieval,
)
from app.core.security import CurrentUser, can_read_analysis
from app.documents.parser import EmptyDocumentError, parse_document
from app.domain.chunker import CLAUSE_PATTERN
from app.domain.models import AnalysisReport, CheckStatus, ParsedDocument, TextBlock
from app.domain.profiles import CheckProfileDefinition, ProfileNotRegistered, get_profile
from app.knowledge.embedding_cache import CachedEmbedder
from app.knowledge.rerank import Reranker
from app.knowledge.retrieval import HybridRetriever, KnowledgeBaseEmpty, RetrievalSettings
from app.llm.calllog import start_call_log, stop_call_log
from app.llm.client import LLMClient
from app.llm.embeddings import AsyncEmbedder

from .analyzer import ContractAnalyzer, anonymize_document, dedup_key
from .context_check import effective_context, evaluation_date, resolve_context
from .postprocess import (
    article_from_source,
    categorize,
    finding_title,
    is_reportable,
    locate_quote,
    to_finding_status,
)
from .type_check import classify_blocks, is_confirmed_by_user, resolve_type_check

logger = logging.getLogger(__name__)

ACTIVE_STATUSES = (AnalysisStatus.QUEUED, AnalysisStatus.EXTRACTING, AnalysisStatus.ANALYZING)

STAGE_LABELS = {
    "queued": "В очереди",
    "extracting": "Извлечение текста",
    "analyzing": "Проверка пунктов",
    "saving": "Сохранение результата",
    "done": "Готово",
}


class AnalysisFailed(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class AnalysisStopped(Exception):
    """The job is no longer active; do not publish or overwrite its final state."""


PROFILE_NOT_CONFIGURED = (
    "Для этого типа документа нет активной принятой версии профиля проверки. "
    "Обратитесь к администратору."
)


async def active_profile(
    session: AsyncSession, document_type_id: str
) -> tuple[CheckProfile, CheckProfileDefinition] | None:
    """Активная версия профиля типа документа и её описание из реестра."""
    row = await session.scalar(
        select(CheckProfile).where(
            CheckProfile.document_type_id == document_type_id, CheckProfile.is_active
        )
    )
    if row is None:
        return None
    try:
        return row, get_profile(row.document_type_id, row.version)
    except ProfileNotRegistered:
        logger.error(
            "Активная версия %s профиля «%s» отсутствует в реестре", row.version, document_type_id
        )
        return None


@dataclass(slots=True)
class PipelineDeps:
    settings: Settings
    sessionmaker: async_sessionmaker[AsyncSession]
    llm: LLMClient
    embedder: AsyncEmbedder
    reranker: Reranker


# ============================================================ создание (API)


async def create_analysis(
    session: AsyncSession,
    *,
    user: CurrentUser,
    document_id: uuid.UUID,
    document_type_id: str,
    idempotency_key: str | None,
    confirm_document_type: bool = False,
    clarifications: dict[str, str] | None = None,
) -> tuple[Analysis, bool]:
    """Создаёт проверку. Возвращает (analysis, created); при повторе Idempotency-Key — прежнюю.

    Если вид документа по тексту не совпадает с выбранным типом, проверка не создаётся
    (409 document_type_clarification_required), пока пользователь не подтвердит тип.
    """
    if idempotency_key:
        existing = await session.scalar(
            select(Analysis).where(
                Analysis.organization_id == user.organization_id,
                Analysis.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if not can_read_analysis(
                user, organization_id=existing.organization_id, created_by=existing.created_by
            ):
                raise NotFoundError("Документ не найден")
            if existing.document_id != document_id or existing.document_type_id != document_type_id:
                raise ConflictError("Этот запрос уже использован для другого документа.")
            return existing, False

    document = await session.get(Document, document_id)
    if (
        document is None
        or document.organization_id != user.organization_id
        or (
            document.uploaded_by != user.id
            and user.role.value not in ("org_admin", "service_admin")
        )
    ):
        raise NotFoundError("Документ не найден")
    if document.blocks is None and document.storage_key is None:
        raise ConflictError(
            "Файл этого документа уже обработан и удалён. Загрузите документ повторно.",
            code="document_already_processed",
        )
    already = await session.scalar(select(Analysis.id).where(Analysis.document_id == document_id))
    if already is not None:
        raise ConflictError(
            "Для этого документа проверка уже запущена.",
            code="analysis_exists",
            details={"analysis_id": str(already)},
        )

    document_type = await session.get(DocumentType, document_type_id)
    if document_type is None:
        raise NotFoundError("Неизвестный тип документа")
    if not document_type.is_enabled:
        raise AppError(
            "Проверка этого типа документов пока недоступна.",
            code="document_type_disabled",
            status_code=422,
        )
    profile = await active_profile(session, document_type_id)
    if profile is None:
        raise AppError(PROFILE_NOT_CONFIGURED, code="profile_not_configured", status_code=422)

    # Документы, загруженные до классификации, но с блоками, классифицируются здесь.
    # У самых старых (только файл) вид проверяет воркер признаками профиля.
    type_check = None
    if document.classification is None and document.blocks is not None:
        document.classification = classify_blocks(document.original_filename, document.blocks)
    if document.classification is not None:
        type_check = resolve_type_check(
            document.classification,
            selected_type_id=document_type_id,
            selected_title=document_type.title,
            confirmed=confirm_document_type,
        )

    # Контекст (право, даты, стороны, роли): без обязательных сведений — запрос уточнения.
    # У документов без блоков контекст извлекает воркер.
    context = None
    if document.blocks is not None:
        context = resolve_context(
            profile[1].context,
            [TextBlock(**block) for block in document.blocks],
            clarifications or {},
            today=date.today(),
        )

    analysis = Analysis(
        document_id=document.id,
        organization_id=user.organization_id,
        created_by=user.id,
        document_type_id=document_type_id,
        profile_id=profile[0].id,
        status=AnalysisStatus.QUEUED,
        stage=STAGE_LABELS["queued"],
        idempotency_key=idempotency_key,
        snapshot={
            key: value
            for key, value in (
                ("type_check", type_check),
                ("extraction", document.extraction),
                ("context", context),
            )
            if value
        },
    )
    session.add(analysis)
    await session.flush()
    await log_event(
        session,
        actor=user,
        action="analysis.create",
        entity_type="analysis",
        entity_id=str(analysis.id),
        payload={
            "document_id": str(document.id),
            "document_type_id": document_type_id,
            "type_check": type_check["status"] if type_check else None,
        },
    )
    return analysis, True


# ============================================================ выполнение (воркер)


async def _set(sessionmaker, analysis_id: uuid.UUID, **values) -> bool:
    async with sessionmaker() as session:
        result = await session.execute(
            update(Analysis)
            .where(
                Analysis.id == analysis_id,
                Analysis.status.in_((AnalysisStatus.EXTRACTING, AnalysisStatus.ANALYZING)),
            )
            .values(**values)
            .returning(Analysis.id)
        )
        updated = result.scalar_one_or_none() is not None
        await session.commit()
        return updated


def _purge_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Не удалось удалить временный файл %s", path.name)


async def cancel_active_analysis(
    session: AsyncSession,
    analysis: Analysis,
    user: CurrentUser,
    settings: Settings,
) -> None:
    """The caller holds the analysis row lock. Cancelling never deletes a report."""
    if analysis.status is AnalysisStatus.CANCELLED:
        return
    if analysis.status not in ACTIVE_STATUSES:
        raise ConflictError("Проверка уже завершилась.", code="analysis_not_cancellable")
    queued_path = None
    if analysis.status is AnalysisStatus.QUEUED:
        document = await session.get(Document, analysis.document_id)
        if document and document.storage_key:
            queued_path = settings.upload_tmp_dir / document.storage_key
            document.storage_key = None
            document.purged_at = datetime.now(UTC)
    analysis.status = AnalysisStatus.CANCELLED
    analysis.stage = "Отменена"
    analysis.finished_at = datetime.now(UTC)
    await log_event(
        session,
        actor=user,
        action="analysis.cancel",
        entity_type="analysis",
        entity_id=str(analysis.id),
    )
    await session.commit()
    if queued_path:
        _purge_file(queued_path)


async def run_analysis(deps: PipelineDeps, analysis_id: uuid.UUID) -> None:
    sessionmaker = deps.sessionmaker
    async with sessionmaker() as session:
        analysis = await session.get(Analysis, analysis_id, with_for_update=True)
        if analysis is None:
            logger.warning("Проверка %s не найдена", analysis_id)
            return
        if analysis.status not in (AnalysisStatus.QUEUED,):
            logger.info("Проверка %s уже в статусе %s", analysis_id, analysis.status.value)
            return
        document = await session.get(Document, analysis.document_id)
        profile = (
            await session.get(CheckProfile, analysis.profile_id) if analysis.profile_id else None
        )
        definition = None
        if profile is not None and profile.document_type_id == analysis.document_type_id:
            try:
                definition = get_profile(profile.document_type_id, profile.version)
            except ProfileNotRegistered:
                definition = None
        storage_key = document.storage_key if document else None
        stored_blocks = list(document.blocks) if document and document.blocks is not None else None
        original_filename = document.original_filename if document else ""
        profile_params = dict(profile.params) if profile else {}
        profile_id = profile.id if profile else None
        profile_version = profile.version if profile else None
        type_check = (analysis.snapshot or {}).get("type_check")
        extraction = (analysis.snapshot or {}).get("extraction")
        context = (analysis.snapshot or {}).get("context")
        type_confirmed = is_confirmed_by_user(type_check)
        analysis.status = AnalysisStatus.EXTRACTING
        analysis.stage = STAGE_LABELS["extracting"]
        analysis.progress = 0.05
        analysis.attempt += 1
        analysis.started_at = datetime.now(UTC)
        analysis.heartbeat_at = datetime.now(UTC)
        await session.commit()

    try:
        if stored_blocks is not None:
            # 1–2. Текст извлечён, тип проверен и текст обезличен при загрузке.
            parsed = ParsedDocument(
                filename=original_filename,
                blocks=[TextBlock(**block) for block in stored_blocks],
            )
        else:
            # Старый путь для документов, загруженных до обновления.
            # 1. Извлечение текста и немедленное удаление оригинала.
            if not storage_key:
                raise AnalysisFailed(
                    "file_missing", "Исходный файл не найден. Загрузите документ повторно."
                )
            path = deps.settings.upload_tmp_dir / storage_key
            parsed = None
            try:
                parsed = parse_document(path)
            except EmptyDocumentError as error:
                err_code = (
                    "no_text_layer"
                    if (path.suffix.lower() == ".pdf" or "текстового слоя" in str(error))
                    else "empty_file"
                )
                raise AnalysisFailed(err_code, str(error)) from error
            except Exception as error:  # CorruptedDocumentError и любые сбои разбора
                raise AnalysisFailed(
                    "parse_failed", "Файл не читается: он повреждён или защищён."
                ) from error
            finally:
                _purge_file(path)
                pages = {b.page_number for b in parsed.blocks if b.page_number} if parsed else set()
                async with sessionmaker() as session:
                    await session.execute(
                        update(Document)
                        .where(Document.id == analysis.document_id)
                        .values(
                            storage_key=None,
                            purged_at=datetime.now(UTC),
                            page_count=len(pages) or None,
                        )
                    )
                    await session.commit()
            parsed.filename = original_filename

            # 2. Тип документа (Ф-12) — признаками выбранного профиля.
            if (
                definition is not None
                and not type_confirmed
                and not definition.matches_document(parsed)
            ):
                raise AnalysisFailed(definition.mismatch_code, definition.mismatch_message)

        if context is None and definition is not None and definition.context is not None:
            # Старый документ без блоков: контекст по обезличенному тексту, без уточнений.
            try:
                context = resolve_context(
                    definition.context,
                    anonymize_document(parsed).blocks,
                    {},
                    today=date.today(),
                )
            except AppError as error:
                raise AnalysisFailed(error.code, error.message) from error
        document_context = effective_context(context)

        # Без принятой версии профиля проверка не идёт. Проверяется после извлечения,
        # чтобы исходный файл старого документа был удалён в любом случае.
        if definition is None or profile_id is None:
            raise AnalysisFailed("profile_not_configured", PROFILE_NOT_CONFIGURED)

        # 3. Снимок нормативки и поиск.
        settings = deps.settings
        retrieval_settings = RetrievalSettings.from_params(profile_params, settings)
        retriever = HybridRetriever(
            sessionmaker,
            CachedEmbedder(deps.embedder, sessionmaker),
            settings=retrieval_settings,
            reranker=deps.reranker,
        )
        try:
            # Нормы — в редакции на дату оценки из контекста (по умолчанию — сегодня).
            await retriever.load(
                profile_id=profile_id,
                on_date=evaluation_date(document_context, definition.context),
            )
        except KnowledgeBaseEmpty as error:
            raise AnalysisFailed("knowledge_base_empty", error.message) from error

        async with sessionmaker() as session:
            active_versions = [
                str(v)
                for v in await session.scalars(
                    select(RegulationVersion.id)
                    .join(
                        ProfileSource,
                        ProfileSource.source_id == RegulationVersion.source_id,
                    )
                    .where(
                        ProfileSource.profile_id == profile_id,
                        RegulationVersion.status == RegulationVersionStatus.ACTIVE,
                    )
                )
            ]
        snapshot = {
            "regulation_versions": active_versions,
            "regulation_chunks": retriever.size,
            "profile_id": str(profile_id),
            **({"type_check": type_check} if type_check else {}),
            **({"extraction": extraction} if extraction else {}),
            **({"context": context} if context else {}),
            "profile": {
                "document_type_id": definition.document_type_id,
                "version": profile_version,
            },
            "retrieval": {
                "candidates": retrieval_settings.candidates,
                "top_k": retrieval_settings.top_k,
                "similarity_floor": retrieval_settings.similarity_floor,
                "channels": sorted(retrieval_settings.channels),
            },
            "prompts": definition.prompts.fingerprint(),
        }
        if not await _set(
            sessionmaker,
            analysis_id,
            status=AnalysisStatus.ANALYZING,
            stage=STAGE_LABELS["analyzing"],
            progress=0.1,
            heartbeat_at=datetime.now(UTC),
            llm_provider=getattr(deps.llm, "provider", "mock"),
            llm_model=getattr(deps.llm, "model_name", ""),
            embedding_model=deps.embedder.model_name,
            reranker=deps.reranker.name,
            snapshot=snapshot,
        ):
            return

        # 4. Проверка.
        async def progress(done: int, total: int) -> None:
            if not await _set(
                sessionmaker,
                analysis_id,
                chunks_total=total,
                chunks_done=done,
                progress=round(0.1 + 0.85 * done / max(total, 1), 3),
                stage=f"{STAGE_LABELS['analyzing']}: {done} из {total}",
                heartbeat_at=datetime.now(UTC),
            ):
                raise AnalysisStopped

        analyzer = ContractAnalyzer(
            retriever,
            deps.llm,
            profile=definition,
            params=profile_params,
            top_k=retrieval_settings.top_k,
            max_parallel=settings.llm_max_parallel,
        )
        call_log, token = start_call_log()
        try:
            report = await analyzer.analyze_document(
                parsed,
                progress=progress,
                type_confirmed=type_confirmed,
                context=document_context,
            )
        finally:
            stop_call_log(token)
        # Документ, не прошедший сверку вида, не получает отчёт без замечаний.
        if not report.supported_document:
            raise AnalysisFailed(definition.mismatch_code, report.message)

        # 5. Сохранение.
        if not await _set(sessionmaker, analysis_id, stage=STAGE_LABELS["saving"], progress=0.97):
            return
        await _persist(sessionmaker, analysis_id, report, retriever, call_log.records)
    except AnalysisStopped:
        return
    except AnalysisFailed as failure:
        await _set(
            sessionmaker,
            analysis_id,
            status=AnalysisStatus.FAILED,
            stage="Ошибка обработки",
            error_code=failure.code,
            error_message=failure.message,
            finished_at=datetime.now(UTC),
        )
        logger.info("Проверка %s: %s", analysis_id, failure.code)
    except Exception as error:
        logger.exception("Проверка %s упала", analysis_id)
        await _set(
            sessionmaker,
            analysis_id,
            status=AnalysisStatus.FAILED,
            stage="Ошибка обработки",
            error_code="internal_error",
            error_message=(
                "Внутренняя ошибка при обработке документа. Повторите попытку позже "
                f"({type(error).__name__})."
            ),
            finished_at=datetime.now(UTC),
        )


def _clause_of(text: str) -> str | None:
    match = CLAUSE_PATTERN.match(text)
    return match.group("id") if match else None


async def _persist(
    sessionmaker,
    analysis_id: uuid.UUID,
    report: AnalysisReport,
    retriever: HybridRetriever,
    call_records,
) -> None:
    by_key = {chunk.chunk_id: chunk for chunk in retriever.chunks}
    blocks = {block.block_id: block for block in report.blocks}
    chunks_by_key = {chunk.chunk_id: chunk for chunk in report.chunks}

    async with sessionmaker() as session:
        analysis = await session.get(Analysis, analysis_id, with_for_update=True)
        if analysis is None or analysis.status is not AnalysisStatus.ANALYZING:
            return
        analysis.document_blocks = [
            {
                "block_id": block.block_id,
                "text": block.text,
                "page": block.page_number,
                "clause": _clause_of(block.text),
            }
            for block in report.blocks
        ]

        chunk_rows: dict[str, AnalysisChunk] = {}
        for ordinal, chunk in enumerate(report.chunks):
            row = AnalysisChunk(
                analysis_id=analysis_id,
                chunk_key=chunk.chunk_id,
                ordinal=ordinal,
                text=chunk.text,
                char_length=len(chunk.text),
                block_ids=chunk.block_ids,
                page_numbers=chunk.page_numbers,
            )
            session.add(row)
            chunk_rows[chunk.chunk_id] = row
        await session.flush()

        counts = {"critical": 0, "recommended": 0, "info": 0, "technical_errors": 0}
        for result in report.results:
            store = (
                is_reportable(result)
                or result.status == CheckStatus.ERROR
                or (
                    result.status == CheckStatus.NOT_APPLICABLE
                    and result.validation_notes
                    and result.origin.startswith("llm")
                )
            )
            if not store:
                continue
            regulation = by_key.get(result.regulation_chunk_id or "")
            article = (regulation.article if regulation else None) or article_from_source(
                result.source
            )
            category = categorize(result)
            published = is_reportable(result)
            if result.status == CheckStatus.ERROR:
                counts["technical_errors"] += 1
            elif published:
                counts[category.value] += 1
            chunk = chunks_by_key.get(result.chunk_id)
            # Подсветка всех связанных цитат: у противоречия их несколько, в разных пунктах.
            quoted = [(item.chunk_id, item.quote) for item in result.related_quotes] or [
                (result.chunk_id, result.contract_quote)
            ]
            highlights = [
                {"block_id": s.block_id, "start": s.start, "end": s.end, "page": s.page}
                for chunk_key, quote in (quoted if published else [])
                for s in locate_quote(quote, chunks_by_key.get(chunk_key), blocks)
            ]
            finding = Finding(
                analysis_id=analysis_id,
                chunk_id=chunk_rows[result.chunk_id].id if result.chunk_id in chunk_rows else None,
                chunk_key=result.chunk_id,
                origin=FindingOrigin(result.origin),
                rule_id=result.rule_id,
                status=to_finding_status(result.status),
                category=category,
                article=article,
                source_label=finding_title(result, article),
                source_edition=regulation.edition_date or "" if regulation else "",
                contract_quote=result.contract_quote,
                law_quote=result.law_quote,
                comment=result.comment,
                recommendation=result.recommendation,
                highlights=highlights,
                retrieval_score=result.retrieval_score,
                is_published=published,
                validation_notes=result.validation_notes,
                related_quotes=[
                    {"chunk_key": item.chunk_id, "quote": item.quote}
                    for item in result.related_quotes
                ],
                dedup_key=hashlib.sha1("|".join(dedup_key(result)).encode()).hexdigest()
                if published
                else uuid.uuid4().hex,
            )
            session.add(finding)
            if regulation is not None and regulation.db_id and published:
                await session.flush()
                session.add(
                    FindingCitation(
                        finding_id=finding.id, regulation_chunk_id=uuid.UUID(regulation.db_id)
                    )
                )

        for chunk_key, items in report.retrievals.items():
            row = chunk_rows.get(chunk_key)
            if row is None:
                continue
            for item in items:
                if not item.regulation.db_id:
                    continue
                trace = item.trace
                session.add(
                    Retrieval(
                        analysis_id=analysis_id,
                        chunk_id=row.id,
                        regulation_chunk_id=uuid.UUID(item.regulation.db_id),
                        rank=int(trace.get("rank", 0)),
                        channels=list(trace.get("channels", [])),
                        vector_score=trace.get("vector_score"),
                        lexical_score=trace.get("lexical_score"),
                        fused_score=trace.get("fused_score"),
                        rerank_score=trace.get("rerank_score"),
                        was_sent_to_llm=True,
                    )
                )

        for record in call_records:
            row = chunk_rows.get(record.chunk_key or "")
            session.add(
                LLMCall(
                    analysis_id=analysis_id,
                    chunk_id=row.id if row else None,
                    purpose=record.purpose,
                    provider=record.provider,
                    model=record.model,
                    attempt=record.attempt,
                    used_json_schema=record.used_json_schema,
                    prompt_tokens=record.prompt_tokens,
                    completion_tokens=record.completion_tokens,
                    latency_ms=record.latency_ms,
                    http_status=record.http_status,
                    outcome=record.outcome,
                    error_message=record.error_message,
                )
            )

        llm_chunk_errors = counts["technical_errors"]
        analysis.summary = {**counts, "chunks_total": report.chunks_total}
        analysis.chunks_total = report.chunks_total
        analysis.chunks_done = report.chunks_total
        analysis.is_partial = llm_chunk_errors > 0
        analysis.status = AnalysisStatus.COMPLETED
        analysis.stage = STAGE_LABELS["done"]
        analysis.progress = 1.0
        analysis.finished_at = datetime.now(UTC)
        await session.commit()


# ============================================================ сторож


async def recover_stale(
    sessionmaker, *, stale_after: timedelta = timedelta(minutes=5), max_attempts: int = 3
) -> list[uuid.UUID]:
    """Находит проверки, у которых умер воркер. Возвращает id для повторной постановки."""
    threshold = datetime.now(UTC) - stale_after
    requeue: list[uuid.UUID] = []
    async with sessionmaker() as session:
        stale = list(
            await session.scalars(
                select(Analysis)
                .where(
                    Analysis.status.in_([AnalysisStatus.EXTRACTING, AnalysisStatus.ANALYZING]),
                    Analysis.heartbeat_at < threshold,
                )
                .with_for_update(skip_locked=True)
            )
        )
        for analysis in stale:
            document = await session.get(Document, analysis.document_id)
            if (
                document
                and (document.blocks is not None or document.storage_key)
                and analysis.attempt < max_attempts
            ):
                analysis.status = AnalysisStatus.QUEUED
                analysis.stage = STAGE_LABELS["queued"]
                requeue.append(analysis.id)
            else:
                analysis.status = AnalysisStatus.FAILED
                analysis.stage = "Ошибка обработки"
                analysis.error_code = "worker_lost"
                analysis.error_message = (
                    "Обработка прервана из-за перезапуска сервиса. Загрузите документ повторно."
                )
                analysis.finished_at = datetime.now(UTC)
        await session.commit()
    return requeue
