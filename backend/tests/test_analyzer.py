import asyncio

import pytest
from docx import Document

from app.analysis.analyzer import ContractAnalyzer
from app.domain.models import CheckStatus, LLMChunkResult, RegulationChunk
from app.domain.profiles import employment
from app.knowledge.memory import KnowledgeBase
from app.llm.client import LLMResponseFormatError, MockLLMClient
from app.llm.embeddings import HashingEmbedder
from tests.paths import TMP_DIR


class BrokenLLMClient:
    async def check_chunk(self, chunk, regulations):
        raise LLMResponseFormatError("Некорректный JSON")


class RecordingLLMClient:
    def __init__(self) -> None:
        self.calls = 0
        self.seen_articles: list[tuple[str, str | None]] = []

    async def check_chunk(self, chunk, regulations):
        self.calls += 1
        self.seen_articles.extend((chunk.chunk_id, item.regulation.article) for item in regulations)
        return [
            LLMChunkResult(
                chunk_id=chunk.chunk_id,
                status=CheckStatus.WARNING,
                source=regulations[0].regulation.citation,
                comment="Семантическая проверка выполнена.",
            )
        ]


class SemanticRequirementsLLMClient:
    async def check_chunk(self, chunk, regulations):
        return []

    async def check_required_terms(self, chunks, regulations):
        return []


def test_end_to_end_analysis_in_mock_mode() -> None:
    path = TMP_DIR / ".temporary_contract.docx"
    document = Document()
    document.add_paragraph("Трудовой договор")
    document.add_paragraph("1.1 Работодатель принимает Работника на должность аналитика.")
    document.add_paragraph("2.1 Место работы: город Москва.")
    document.add_paragraph("3.1 Трудовая функция определяется должностной инструкцией.")
    document.add_paragraph("4.1 Оплата труда составляет 80000 рублей в месяц.")
    document.add_paragraph("5.1 Режим рабочего времени составляет 40 часов в неделю.")
    document.save(path)

    try:
        knowledge_base = KnowledgeBase(
            chunks=[
                RegulationChunk(
                    chunk_id="tk-57",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="57",
                    text="Обязательными являются условия оплаты труда.",
                )
            ],
            embedder=HashingEmbedder(),
        )
        analyzer = ContractAnalyzer(
            knowledge_base, MockLLMClient(), profile=employment.PROFILE, top_k=1
        )

        report = asyncio.run(analyzer.analyze(path))

        assert report.supported_document
        assert report.chunks_total >= 5
        assert all(result.status == "not_applicable" for result in report.results)
        assert "не является юридическим заключением" in report.markdown
    finally:
        path.unlink(missing_ok=True)


def test_llm_format_failure_is_not_reported_as_legal_warning() -> None:
    path = TMP_DIR / ".temporary_broken_llm_contract.docx"
    document = Document()
    document.add_paragraph("Трудовой договор")
    document.add_paragraph("1.1 Работник принимается на должность аналитика.")
    document.add_paragraph("2.1 Место работы: город Москва.")
    document.add_paragraph("3.1 Трудовая функция: анализ данных.")
    document.add_paragraph("4.1 Оклад составляет 80000 рублей в месяц.")
    document.add_paragraph("5.1 Рабочее время составляет 40 часов в неделю.")
    document.save(path)

    try:
        knowledge_base = KnowledgeBase(
            chunks=[
                RegulationChunk(
                    chunk_id="tk-57",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="57",
                    text="Обязательными являются условия оплаты труда.",
                )
            ],
            embedder=HashingEmbedder(),
        )
        analyzer = ContractAnalyzer(
            knowledge_base, BrokenLLMClient(), profile=employment.PROFILE, top_k=1
        )

        report = asyncio.run(analyzer.analyze(path))
        errors = [result for result in report.results if result.status == CheckStatus.ERROR]

        assert errors
        assert all(not result.source for result in errors)
        assert "Ошибка обработки" in report.markdown
        assert "JSONDecodeError" not in report.markdown
    finally:
        path.unlink(missing_ok=True)


def test_rule_finding_keeps_the_same_article_available_to_llm() -> None:
    path = TMP_DIR / ".temporary_rule_and_llm_contract.docx"
    document = Document()
    document.add_paragraph("Трудовой договор")
    document.add_paragraph(
        "1.1 Работодатель принимает Работника на должность специалиста. Место работы: г. Москва."
    )
    document.add_paragraph("4.1 Продолжительность рабочего времени составляет 45 часов в неделю.")
    document.save(path)

    try:
        law_quote = (
            "Нормальная продолжительность рабочего времени не может превышать 40 часов в неделю."
        )
        knowledge_base = KnowledgeBase(
            chunks=[
                RegulationChunk(
                    chunk_id="tk-91",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="91",
                    text=law_quote,
                ),
                RegulationChunk(
                    chunk_id="tk-115",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="115",
                    text=(
                        "Ежегодный основной оплачиваемый отпуск "
                        "предоставляется продолжительностью 28 календарных дней."
                    ),
                ),
            ],
            embedder=HashingEmbedder(),
        )
        llm = RecordingLLMClient()
        analyzer = ContractAnalyzer(knowledge_base, llm, profile=employment.PROFILE, top_k=2)

        report = asyncio.run(analyzer.analyze(path))

        assert llm.calls > 0
        chunk_articles = {article for chunk_id, article in llm.seen_articles if chunk_id == "4.1"}
        assert "91" in chunk_articles
        assert "115" in chunk_articles
        assert any(result.status == CheckStatus.VIOLATION for result in report.results)
        semantic_result = next(
            result
            for result in report.results
            if result.comment == "Семантическая проверка выполнена."
        )
        assert semantic_result.status == CheckStatus.NOT_APPLICABLE
    finally:
        path.unlink(missing_ok=True)


def test_semantic_required_terms_can_override_regex_candidates() -> None:
    path = TMP_DIR / ".temporary_semantic_requirements_contract.docx"
    document = Document()
    document.add_paragraph("Трудовой договор между Работодателем и Работником")
    document.add_paragraph("1.1 Профессиональная роль специалиста — аналитик данных.")
    document.add_paragraph("2.1 Основная площадка исполнения обязанностей — город Москва.")
    document.add_paragraph("3.1 Фиксированная ежемесячная выплата — 80 000 рублей.")
    document.add_paragraph("4.1 Обязанности выполняются с понедельника по пятницу с 9 до 18.")
    document.save(path)

    try:
        knowledge_base = KnowledgeBase(
            chunks=[
                RegulationChunk(
                    chunk_id="tk-57",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="57",
                    text="Обязательными являются условия оплаты труда.",
                ),
                RegulationChunk(
                    chunk_id="tk-100",
                    source_id="tk",
                    source_title="ТК РФ",
                    article="100",
                    text="Режим рабочего времени должен быть определён.",
                ),
            ],
            embedder=HashingEmbedder(),
        )
        analyzer = ContractAnalyzer(
            knowledge_base,
            SemanticRequirementsLLMClient(),
            profile=employment.PROFILE,
            top_k=1,
        )

        report = asyncio.run(analyzer.analyze(path))

        assert report.supported_document
        assert not any(
            result.chunk_id == "document" and result.status == CheckStatus.WARNING
            for result in report.results
        )
    finally:
        path.unlink(missing_ok=True)


@pytest.mark.parametrize("hours", [40, 45])
def test_distinct_violation_of_same_article_survives_overlapping_quote(hours) -> None:
    from app.domain.models import ParsedDocument, TextBlock

    hours_law = (
        "Нормальная продолжительность рабочего времени не может превышать 40 часов в неделю."
    )
    accounting_law = (
        "Работодатель обязан вести учет времени, фактически отработанного каждым работником."
    )
    knowledge = KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="tk-91",
                source_id="tk",
                source_title="ТК РФ",
                article="91",
                text=hours_law + " " + accounting_law,
            ),
        ],
        embedder=HashingEmbedder(),
    )

    class AccountingLLM:
        async def check_chunk(self, chunk, regulations):
            assert any(item.regulation.article == "91" for item in regulations)
            return [
                LLMChunkResult(
                    chunk_id=chunk.chunk_id,
                    status=CheckStatus.VIOLATION,
                    contract_quote=chunk.text,
                    law_quote=accounting_law,
                    comment="Работодатель прямо отказывается вести учет рабочего времени.",
                )
            ]

    document = ParsedDocument(
        filename="contract.docx",
        blocks=[
            TextBlock(
                block_id="p1",
                text=f"4.1 Продолжительность рабочего времени составляет {hours} часов в неделю. "
                "Работодатель не ведет учет фактически отработанного времени. "
                # Анализатор отклоняет текст, не похожий на трудовой договор (Ф-12).
                "Настоящий трудовой договор устанавливает работнику режим рабочего времени.",
            )
        ],
    )
    report = asyncio.run(
        ContractAnalyzer(knowledge, AccountingLLM(), profile=employment.PROFILE).analyze_document(
            document
        )
    )
    findings = [item for item in report.results if item.status == CheckStatus.VIOLATION]
    assert any(item.origin == "llm_chunk" and item.law_quote == accounting_law for item in findings)
    if hours == 45:
        assert any(item.origin == "rule" for item in findings)
        assert len(findings) == 2
