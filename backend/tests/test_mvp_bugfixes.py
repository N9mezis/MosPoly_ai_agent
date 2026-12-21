from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import httpx
import pytest
from docx import Document
from docx.oxml import OxmlElement
from pypdf import PdfWriter

from app.analysis.analyzer import ContractAnalyzer
from app.documents.parser import (
    CorruptedDocumentError,
    EmptyDocumentError,
    parse_document,
)
from app.domain.anonymizer import anonymize_text
from app.domain.chunker import chunk_document
from app.domain.models import (
    CheckStatus,
    ContractChunk,
    LLMChunkResult,
    RegulationChunk,
    RetrievedRegulation,
)
from app.domain.profiles import employment
from app.domain.rules import (
    LAW_QUOTES,
    REQUIRED_TERM_QUOTES,
    check_hard_constraints,
    check_required_terms,
    evaluate_hard_constraints,
)
from app.domain.validation import validate_chunk_result
from app.knowledge.memory import KnowledgeBase
from app.llm.client import MockLLMClient, OpenAICompatibleLLMClient
from app.llm.embeddings import HashingEmbedder
from app.llm.prompts import use_prompts
from tests.paths import REPO_ROOT, TMP_DIR


@pytest.fixture(autouse=True)
def _employment_prompts():
    """Клиенты LLM берут промпты выбранного профиля; здесь — трудового."""
    with use_prompts(employment.PROMPTS):
        yield


def _temp_path(suffix: str) -> Path:
    return TMP_DIR / f".tmp_bugfix_{uuid.uuid4().hex}{suffix}"


def _kb() -> KnowledgeBase:
    chunks = [
        RegulationChunk(
            chunk_id=f"tk-{article}",
            source_id="tk",
            source_title="Трудовой кодекс Российской Федерации",
            article=article,
            text=quote,
        )
        for article, quote in LAW_QUOTES.items()
    ]
    for term, (article, quote) in REQUIRED_TERM_QUOTES.items():
        chunks.append(
            RegulationChunk(
                chunk_id=f"tk-req-{term}",
                source_id="tk",
                source_title="Трудовой кодекс Российской Федерации",
                article=article,
                text=quote,
            )
        )
    return KnowledgeBase(chunks=chunks, embedder=HashingEmbedder())


def test_anonymizer_distinguishes_inn_and_passport_and_masks_fio_address() -> None:
    sample = (
        "ООО «Северный Контур» ИНН 7700000011 ОГРН 1267700000011 р/с 40702810900000012345 | "
        "Работник Романова Дарья Евгеньевна Паспорт: 45 18 631204, "
        "выдан ОМВД России по г. Архангельску 16.03.2018 "
        "Адрес регистрации: Архангельск, ул. Молодёжная, д. 14, кв. 18, "
        "именуемая в дальнейшем «Работник», "
        "СНИЛС 112-011-456 02 ________________ / Романова /"
    )

    masked = anonymize_text(sample)

    assert "ИНН [INN]" in masked
    assert "ИНН [PASSPORT]" not in masked
    assert "ОГРН 1267700000011" in masked
    assert "р/с [BANK_ACCOUNT]" in masked
    assert "ООО «Северный Контур»" in masked
    assert "Романова Дарья Евгеньевна" not in masked
    assert "45 18 631204" not in masked
    assert "ОМВД России" not in masked
    assert "Молодёжная" not in masked
    assert "именуемая в дальнейшем «Работник»" in masked
    assert "/ [PERSON] /" in masked
    assert "[SNILS]" in masked


def test_docx_preserves_table_order_and_section_headings() -> None:
    path = _temp_path(".docx")
    doc = Document()
    doc.add_paragraph("Трудовой договор")
    meta = doc.add_table(rows=1, cols=2)
    meta.cell(0, 0).text = "г. Москва"
    meta.cell(0, 1).text = "01 октября 2026 года"
    doc.add_paragraph("1 Предмет договора")
    doc.add_paragraph("1.1 Работодатель принимает Работника на должность аналитика.")
    doc.add_paragraph("2 Оплата труда")
    doc.add_paragraph("2.1 Оклад составляет 90 000 рублей в месяц.")
    doc.add_paragraph("3 Реквизиты и подписи сторон")
    sign = doc.add_table(rows=1, cols=1)
    sign.cell(0, 0).text = "Работодатель ООО Тест ИНН 7701234567"
    doc.save(path)

    try:
        parsed = parse_document(path)
        chunks = chunk_document(parsed)
        by_id = {chunk.chunk_id: chunk.text for chunk in chunks}

        assert "г. Москва | 01 октября 2026 года" in by_id["intro"]
        assert "1 Предмет договора" not in by_id["intro"]
        assert "1 Предмет договора" in by_id["1.1"]
        assert "2 Оплата труда" not in by_id["1.1"]
        assert "2 Оплата труда" in by_id["2.1"]
        assert "3 Реквизиты и подписи сторон" not in by_id["2.1"]
        assert "ИНН [INN]" in by_id["3"]
    finally:
        path.unlink(missing_ok=True)


def test_parser_rejects_empty_corrupted_and_scan_pdf() -> None:
    empty_docx = _temp_path(".docx")
    broken_docx = _temp_path(".docx")
    scan_pdf = _temp_path(".pdf")

    Document().save(empty_docx)
    broken_docx.write_bytes(b"not-a-valid-docx")
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with scan_pdf.open("wb") as handle:
        writer.write(handle)

    try:
        with pytest.raises(EmptyDocumentError):
            parse_document(empty_docx)
        with pytest.raises(CorruptedDocumentError):
            parse_document(broken_docx)
        with pytest.raises(EmptyDocumentError, match="текстового слоя"):
            parse_document(scan_pdf)
    finally:
        empty_docx.unlink(missing_ok=True)
        broken_docx.unlink(missing_ok=True)
        scan_pdf.unlink(missing_ok=True)


def test_analyzer_rejects_unsupported_document_before_analysis() -> None:
    non_contract = _temp_path(".docx")
    doc = Document()
    doc.add_paragraph("Техническое задание на разработку информационной системы")
    doc.add_paragraph("1.1 Настоящее ТЗ определяет требования к программному модулю.")
    doc.save(non_contract)

    try:
        analyzer = ContractAnalyzer(_kb(), MockLLMClient(), profile=employment.PROFILE, top_k=1)
        report = asyncio.run(analyzer.analyze(non_contract))
        assert report.supported_document is False
        assert report.chunks_total == 0
        assert report.results == []
        assert "не похож на трудовой договор" in report.markdown
    finally:
        non_contract.unlink(missing_ok=True)


def test_rules_catch_previously_missed_phrasings() -> None:
    kb = _kb()
    cases = [
        ("4.3 Ежегодный основной оплачиваемый отпуск составляет 21 календарный день.", "115"),
        ("4.1 Рабочая неделя составляет 44 часа.", "91"),
        (
            "3.1 С понедельника по пятницу Работник занят по восемь часов, а в субботу - шесть часов.",
            "91",
        ),
        ("3.2 Расчет с Работником производится каждые 30 календарных дней.", "136"),
        (
            "2.2 Вознаграждение за полностью отработанный месяц перечисляется не позднее десятого числа следующего месяца.",
            "136",
        ),
        (
            "4.1 Для оценки результатов работы устанавливается период адаптации продолжительностью 120 календарных дней, в течение которого действует условие об испытании.",
            "70",
        ),
        (
            "5.1 Испытательный срок, устанавливаемый Работнику при приеме, — 5 месяцев.",
            "70",
        ),
    ]
    for text, expected_article in cases:
        res = check_hard_constraints(ContractChunk(chunk_id="test", text=text), "", kb)
        assert len(res) == 1, text
        assert res[0].source.endswith(f"статья {expected_article}")


def test_required_terms_accepts_diverse_legitimate_wordings_and_strips_section_headers() -> None:
    kb = _kb()
    chunks = [
        ContractChunk(chunk_id="1.1", text="Работник принимается специалистом по закупкам."),
        ContractChunk(
            chunk_id="1.3",
            text="Обязанности исполняются в офисе Работодателя по адресу: г. Тула.",
        ),
        ContractChunk(chunk_id="2.1", text="Ежемесячное вознаграждение составляет 98 500 рублей."),
        ContractChunk(chunk_id="3.1", text="Сотрудник работает с 8:45 до 17:45."),
    ]
    assert check_required_terms(chunks, kb) == []

    vague_chunks = [
        ContractChunk(
            chunk_id="3.1",
            text="3 Оплата труда\n3.1 Размер заработной платы определяет Работодатель.",
        )
    ]
    findings = check_required_terms(vague_chunks, kb)
    salary_finding = next(f for f in findings if f.rule_id == "missing_or_vague_salary_amount")
    assert salary_finding.contract_quote == "Размер заработной платы определяет Работодатель."


def test_validation_accepts_article_prefix_and_ellipsis_and_conflict_comment() -> None:
    reg = RetrievedRegulation(
        regulation=RegulationChunk(
            chunk_id="tk-115",
            source_id="tk",
            source_title="Трудовой кодекс Российской Федерации",
            article="115",
            text="Ежегодный основной оплачиваемый отпуск предоставляется работникам продолжительностью 28 календарных дней.",
        ),
        similarity_score=0.9,
    )
    chunk = ContractChunk(
        chunk_id="4.3",
        text="Ежегодный основной оплачиваемый отпуск составляет 21 календарный день.",
    )
    result = LLMChunkResult(
        chunk_id="4.3",
        status=CheckStatus.VIOLATION,
        source="Трудовой кодекс Российской Федерации",
        contract_quote="Ежегодный основной оплачиваемый отпуск составляет 21 календарный день",
        law_quote="Статья 115 ТК РФ: Ежегодный основной оплачиваемый отпуск... продолжительностью 28 календарных дней.",
        comment="В пункте не указан минимальный отпуск 28 дней, что нарушает норму ТК РФ.",
    )

    validated = validate_chunk_result(result, chunk, [reg])

    assert validated.status == CheckStatus.VIOLATION
    assert validated.source.endswith("статья 115")

    false_missing_claim = LLMChunkResult(
        chunk_id="4.3",
        status=CheckStatus.VIOLATION,
        source="Трудовой кодекс Российской Федерации",
        contract_quote="Ежегодный основной оплачиваемый отпуск составляет 21 календарный день",
        law_quote="Ежегодный основной оплачиваемый отпуск предоставляется работникам продолжительностью 28 календарных дней.",
        comment="В данном пункте не указаны условия труда на рабочем месте, что нарушает ст. 57 ТК РФ.",
    )
    hidden = validate_chunk_result(false_missing_claim, chunk, [reg])
    assert hidden.status == CheckStatus.NOT_APPLICABLE


def test_knowledge_base_top3_retrieval_meets_tz_threshold() -> None:
    kb = KnowledgeBase.from_directory(
        REPO_ROOT / "data" / "regulations" / "legacy", HashingEmbedder()
    )
    queries = [
        ("Место работы и трудовая функция являются обязательными условиями.", "57"),
        ("Размер должностного оклада и условия оплаты труда работника.", "57"),
        ("Испытательный срок при приеме на работу не более трех месяцев.", "70"),
        ("Нормальная продолжительность рабочего времени 40 часов в неделю.", "91"),
        ("Режим рабочего времени, время начала и окончания работы, перерыв.", "100"),
        ("Ежегодный основной оплачиваемый отпуск 28 календарных дней.", "115"),
        ("Заработная плата выплачивается не реже чем каждые полмесяца.", "136"),
        ("Работник вправе заменить кредитную организацию для получения зарплаты.", "136"),
    ]
    recall_at_3 = kb.evaluate_top_k(queries, top_k=3)
    assert recall_at_3 >= 0.85


def test_openai_compatible_client_retries_on_503_and_repairs_json() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, json={"error": "temporary unavailable"})
        if calls == 2:
            return httpx.Response(200, json={"choices": [{"message": {"content": "not-a-json"}}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "no_violation",
                                    "chunk_id": "1.1",
                                    "findings": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    llm = OpenAICompatibleLLMClient(
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key="secret",
        transport=httpx.MockTransport(handler),
    )
    res = asyncio.run(llm.check_chunk(ContractChunk(chunk_id="1.1", text="Текст"), []))
    assert res == []
    assert calls == 3


def test_special_categories_and_bank_clause_do_not_hide_articles_from_llm() -> None:
    kb = _kb()
    minor_eval = evaluate_hard_constraints(
        ContractChunk(chunk_id="5.1", text="5.1 Испытательный срок составляет 2 месяца."),
        "Работник является несовершеннолетним (17 лет).",
        kb,
    )
    assert "70" not in minor_eval.resolved_articles

    bank_eval = evaluate_hard_constraints(
        ContractChunk(
            chunk_id="3.2",
            text="3.2 Заработная плата выплачивается один раз в месяц только в банке Работодателя без права смены кредитной организации.",
        ),
        "Трудовой договор",
        kb,
    )
    assert len(bank_eval.findings) == 1
    assert "136" not in bank_eval.resolved_articles


def test_docx_reads_sdt_controls_and_drops_lone_section_headings() -> None:
    path = _temp_path(".docx")
    doc = Document()
    doc.add_paragraph("Трудовой договор")
    doc.add_paragraph("1 Предмет договора")
    doc.add_paragraph("2 Оплата труда")
    doc.add_paragraph("2.1 Оклад составляет 80 000 рублей.")
    doc.add_paragraph("3 Заключительные положения")

    sdt = OxmlElement("w:sdt")
    sdt_content = OxmlElement("w:sdtContent")
    p = OxmlElement("w:p")
    r = OxmlElement("w:r")
    t = OxmlElement("w:t")
    t.text = "4.1 Текст внутри контент-контрола SDT."
    r.append(t)
    p.append(r)
    sdt_content.append(p)
    sdt.append(sdt_content)
    doc.element.body.append(sdt)
    doc.save(path)

    try:
        parsed = parse_document(path)
        assert any("Текст внутри контент-контрола SDT." in b.text for b in parsed.blocks)
        chunks = chunk_document(parsed)
        ids = [c.chunk_id for c in chunks]
        assert "1" not in ids
        assert "3" not in ids
        assert "4.1" in ids
    finally:
        path.unlink(missing_ok=True)


def test_validation_accepts_quoted_contract_and_law_quotes() -> None:
    reg = RetrievedRegulation(
        regulation=RegulationChunk(
            chunk_id="tk-91",
            source_id="tk",
            source_title="Трудовой кодекс Российской Федерации",
            article="91",
            text="Нормальная продолжительность рабочего времени не может превышать 40 часов в неделю.",
        ),
        similarity_score=0.95,
    )
    chunk = ContractChunk(chunk_id="4.1", text="Рабочая неделя составляет 45 часов.")
    result = LLMChunkResult(
        chunk_id="4.1",
        status=CheckStatus.VIOLATION,
        source="ТК РФ, ст. 91",
        contract_quote="«Рабочая неделя составляет 45 часов.»",
        law_quote="ч. 2 ст. 91 ТК РФ: «Нормальная продолжительность рабочего времени... 40 часов в неделю.»",
        comment="Установлено 45 часов вместо 40.",
    )
    validated = validate_chunk_result(result, chunk, [reg])
    assert validated.status == CheckStatus.VIOLATION


def test_gigachat_http_reuses_client_within_loop_and_switches_across_loops() -> None:
    from app.llm.gigachat import GigaChatAuth, GigaChatHTTP

    seen_client_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/oauth":
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(200, json={"data": [{"id": "GigaChat-2"}]})

    http = GigaChatHTTP(
        GigaChatAuth("basic-key"),
        transport=httpx.MockTransport(handler),
    )

    async def two_calls() -> None:
        await http.list_models()
        seen_client_ids.append(id(http._client))
        await http.list_models()
        seen_client_ids.append(id(http._client))
        await http.aclose()

    asyncio.run(two_calls())
    assert seen_client_ids[0] == seen_client_ids[1]

    asyncio.run(two_calls())
    assert seen_client_ids[2] == seen_client_ids[3]


def test_contains_personal_data_detects_second_unmasked_address() -> None:
    from app.domain.anonymizer import contains_personal_data

    text = "Адрес регистрации: [ADDRESS]; место жительства: г. Казань, ул. Мира, д. 5"
    assert contains_personal_data(text)
