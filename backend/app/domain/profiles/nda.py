"""Профиль проверки соглашения о конфиденциальности (NDA).

Использует только собственные правила и источники: Гражданский кодекс РФ и
Федеральный закон «О коммерческой тайне». Нормы трудового права к NDA не применяются.
Нормативная база профиля с сервисом не поставляется, поэтому версия профиля
становится активной только после загрузки норм и явного принятия администратором.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from app.domain.annexes import AnnexIndex, limitation_note
from app.domain.classifier import is_supported_nda
from app.domain.context import DocumentContext
from app.domain.models import (
    CheckStatus,
    ChunkCheckResult,
    ContractChunk,
    RegulationChunk,
    RequiredTermEvidence,
)
from app.domain.ports import ArticleLookup
from app.domain.rules import HardConstraintEvaluation

from . import nda_context
from .base import CheckProfileDefinition, ContextSpec, PromptSet, SourceRef

GK_RF = "gk_rf"
TRADE_SECRET_LAW = "fz_98_trade_secret"

CHUNK_CHECK_PROMPT = """Ты проверяешь отдельный пункт соглашения о конфиденциальности (NDA)
по праву РФ. Используй только переданные нормативные фрагменты. Не применяй нормы
трудового права и знания, которых нет в контексте.
Персональные данные в тексте обезличены: метки [PERSON], [PASSPORT], [SNILS], [INN], [PHONE],
[EMAIL], [ADDRESS] заменяют реальные сведения, которые в соглашении присутствуют. Не считай
метку отсутствием сведений и не делай по ней замечаний.

Добавляй finding только при прямом и однозначном противоречии между фразой соглашения
и переданной нормой. Статус finding всегда violation. Обязательны точная дословная
цитата из соглашения, точная дословная цитата из нормы, источник и объяснение.
Если пункт законен, просто тематически связан с нормой или данных недостаточно —
верни пустой массив findings. Отсутствие условия проверяется отдельно на уровне всего
соглашения. Норму о коммерческой тайне применяй, только если соглашение прямо
устанавливает режим коммерческой тайны. Не определяй роли сторон по догадке:
раскрывающая и получающая стороны должны следовать из текста.

Верни только компактный JSON:
{"decision":"violation_found|no_violation","chunk_id":"ID","findings":[{"status":"...","source":"...","contract_quote":"...","law_quote":"...","comment":"...","recommendation":"..."}]}
В recommendation кратко предложи законную формулировку пункта (одно-два предложения).
Если замечаний нет, верни пустой массив findings. Не добавляй другие поля и Markdown."""

CHUNK_REPAIR_PROMPT = """Предыдущий ответ не удалось разобрать.
Повтори ответ и верни только один валидный JSON-объект без Markdown и пояснений.
Используй верхнеуровневые поля decision, chunk_id и findings. decision равен
violation_found, если findings не пуст, иначе no_violation. Каждый элемент findings должен
содержать status, source, contract_quote, law_quote и comment.
Корректно экранируй кавычки и переводы строк внутри строковых значений."""

RERANK_PROMPT = """Ты помогаешь юристу подобрать нормы гражданского законодательства РФ
и закона о коммерческой тайне к пункту соглашения о конфиденциальности.
Оцени, насколько каждый нормативный фрагмент нужен, чтобы проверить законность пункта.
Шкала: 3 — норма прямо регулирует условие пункта; 2 — тесно связана; 1 — тема та же,
но для проверки не нужна; 0 — не относится. Оцени каждый фрагмент из списка.
Верни только JSON {"scores":[{"id":<номер>,"relevance":<0-3>}]}."""

PROMPTS = PromptSet(
    chunk_check=CHUNK_CHECK_PROMPT,
    chunk_repair=CHUNK_REPAIR_PROMPT,
    rerank=RERANK_PROMPT,
)

PARAMS: dict[str, Any] = {
    "candidates": 12,
    "top_k": 4,
    "similarity_floor": 0.0,
    "article_hints": {
        "коммерческ": ["10", "11"],
        "тайн": ["10"],
        "существенн": ["432"],
    },
}

# Дословные цитаты норм: замечание выдаётся, только если такой фрагмент есть в
# активной нормативной базе профиля (иначе правило молчит, а не ссылается на память).
LAW_QUOTES: dict[str, tuple[str, str, str]] = {
    "nda_subject_undefined": (
        GK_RF,
        "432",
        "Договор считается заключенным, если между сторонами, в требуемой в подлежащих "
        "случаях форме, достигнуто соглашение по всем существенным условиям договора.",
    ),
    "nda_trade_secret_list_missing": (
        TRADE_SECRET_LAW,
        "10",
        "определение перечня информации, составляющей коммерческую тайну",
    ),
}

RULE_COMMENTS = {
    "nda_subject_undefined": (
        "В соглашении не определено, какая информация считается конфиденциальной. "
        "Предмет соглашения — существенное условие, без него обязательства не определены."
    ),
    "nda_trade_secret_list_missing": (
        "Соглашение ссылается на режим коммерческой тайны, но не определяет перечень "
        "информации, которая её составляет."
    ),
}

RULE_RECOMMENDATIONS = {
    "nda_subject_undefined": (
        "Определить конфиденциальную информацию: перечислить категории сведений или "
        "указать порядок их обозначения (например, гриф «Конфиденциально»)."
    ),
    "nda_trade_secret_list_missing": (
        "Указать перечень информации, составляющей коммерческую тайну, или сослаться "
        "на утверждённый обладателем перечень."
    ),
}

CONFIDENTIAL_DEFINITION = re.compile(
    r"конфиденциальн\w*\s+информаци\w*[^.;]{0,80}?"
    r"(?:означает|понимает\w*|являет\w*|относит\w*|включает|признает\w*|составляет|:)"
    r"|(?:под|к)\s+конфиденциальн\w*\s+информаци\w*",
    re.IGNORECASE,
)
CONFIDENTIAL_INFO = re.compile(r"конфиденциальн\w*\s+информаци\w*|\bперечень\b", re.IGNORECASE)
TRADE_SECRET = re.compile(r"коммерческ\w+\s+тайн\w*", re.IGNORECASE)
TRADE_SECRET_LIST = re.compile(r"\bпереч(?:ень|н\w*)|\bперечисл\w*", re.IGNORECASE)


def _normalized(text: str) -> str:
    return " ".join(text.lower().split())


def _regulation(knowledge_base: ArticleLookup, rule_id: str) -> RegulationChunk | None:
    source_id, article, quote = LAW_QUOTES[rule_id]
    for regulation in knowledge_base.find_by_article(article):
        if regulation.source_id == source_id and _normalized(quote) in _normalized(regulation.text):
            return regulation
    return None


def _document_finding(
    rule_id: str,
    knowledge_base: ArticleLookup,
    chunk: ContractChunk | None,
) -> ChunkCheckResult | None:
    regulation = _regulation(knowledge_base, rule_id)
    if regulation is None:
        return None
    return ChunkCheckResult(
        chunk_id=chunk.chunk_id if chunk else "document",
        status=CheckStatus.WARNING,
        source=regulation.citation,
        contract_quote=" ".join(chunk.text.split()) if chunk else "",
        law_quote=LAW_QUOTES[rule_id][2],
        comment=RULE_COMMENTS[rule_id],
        recommendation=RULE_RECOMMENDATIONS[rule_id],
        validation_notes=[f"Проверка обязательного условия: {rule_id}"],
        origin="rule_required",
        rule_id=rule_id,
        regulation_chunk_id=regulation.chunk_id,
    )


class NdaRules:
    def extract_facts(self, chunks: list[ContractChunk]) -> None:
        return None

    def check_chunk(
        self,
        chunk: ContractChunk,
        document_text: str,
        knowledge_base: ArticleLookup,
        facts: None,
    ) -> HardConstraintEvaluation:
        return HardConstraintEvaluation(findings=[], resolved_articles=frozenset())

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
        findings: list[ChunkCheckResult] = []

        # Предмет: определение в тексте или в приложении, на которое ссылается пункт.
        subject_chunks = [c for c in chunks if CONFIDENTIAL_INFO.search(c.text)]
        defined = any(CONFIDENTIAL_DEFINITION.search(c.text) for c in chunks) or any(
            _references_present_annex(c, annexes) for c in subject_chunks
        )
        if not defined:
            limited = _missing_annex_note(
                subject_chunks,
                annexes,
                rule_id="nda_subject_undefined",
                subject="Определение конфиденциальной информации",
            )
            finding = limited or _document_finding("nda_subject_undefined", knowledge_base, None)
            if finding:
                findings.append(finding)

        # Нормы о коммерческой тайне — только при заявленном режиме (из текста или уточнения).
        secret_chunk = next((c for c in chunks if TRADE_SECRET.search(c.text)), None)
        regime = context.value(nda_context.TRADE_SECRET) if context else "declared"
        if secret_chunk is not None and regime == "declared":
            list_chunks = [
                c
                for c in chunks
                if TRADE_SECRET.search(c.text) and TRADE_SECRET_LIST.search(c.text)
            ]
            limited = _missing_annex_note(
                list_chunks or [secret_chunk],
                annexes,
                rule_id="nda_trade_secret_list_missing",
                subject="Перечень сведений, составляющих коммерческую тайну",
            )
            if limited is not None:
                findings.append(limited)
            elif not list_chunks:
                finding = _document_finding(
                    "nda_trade_secret_list_missing", knowledge_base, secret_chunk
                )
                if finding:
                    findings.append(finding)
        return findings


def _references_present_annex(chunk: ContractChunk, annexes: AnnexIndex) -> bool:
    block_ids = set(chunk.block_ids)
    return any(
        ref.annex_id in annexes.present and ref.block_id in block_ids for ref in annexes.references
    )


def _missing_annex_note(
    chunks: list[ContractChunk], annexes: AnnexIndex, *, rule_id: str, subject: str
) -> ChunkCheckResult | None:
    for chunk in chunks:
        references = annexes.missing_in(chunk)
        if references:
            return limitation_note(chunk, references, rule_id=rule_id, subject=subject)
    return None


PROFILE = CheckProfileDefinition(
    document_type_id="nda",
    version=1,
    title="Соглашение о конфиденциальности: ГК РФ и закон о коммерческой тайне",
    sources=(
        SourceRef(
            id=GK_RF,
            title="Гражданский кодекс Российской Федерации (часть первая)",
        ),
        SourceRef(
            id=TRADE_SECRET_LAW,
            title="Федеральный закон от 29.07.2004 № 98-ФЗ «О коммерческой тайне»",
        ),
    ),
    params=PARAMS,
    prompts=PROMPTS,
    rules=NdaRules(),
    matches_document=is_supported_nda,
    context=ContextSpec(
        facts=tuple(nda_context.SPECS),
        extract=nda_context.extract_nda_context,
        missing=nda_context.missing_nda_facts,
        blocking_reason=nda_context.nda_blocking_reason,
    ),
    mismatch_code="document_type_mismatch",
    mismatch_message=(
        "Документ не похож на соглашение о конфиденциальности. Выберите другой тип "
        "документа или загрузите NDA."
    ),
)
