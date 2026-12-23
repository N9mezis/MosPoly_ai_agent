"""Извлечение: порядок абзацев и таблиц, полнота, отказы с причиной, приложения."""

from __future__ import annotations

import asyncio
import base64
import io

import pymupdf
import pytest
from docx import Document as DocxDocument
from pypdf import PdfReader, PdfWriter

from app.analysis.analyzer import ContractAnalyzer, anonymize_document
from app.documents.parser import (
    EmptyDocumentError,
    EncryptedDocumentError,
    parse_bytes,
)
from app.documents.upload import DocumentRejected, preprocess
from app.domain.chunker import chunk_document
from app.domain.models import BlockKind, RegulationChunk
from app.domain.profiles import employment, nda
from app.knowledge.memory import KnowledgeBase
from app.llm.client import MockLLMClient
from app.llm.embeddings import HashingEmbedder

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _docx(*paragraphs: str, table: list[list[str]] | None = None, after: tuple[str, ...] = ()):
    document = DocxDocument()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        grid = document.add_table(rows=len(table), cols=len(table[0]))
        for row, values in zip(grid.rows, table, strict=True):
            for cell, value in zip(row.cells, values, strict=True):
                cell.text = value
    for text in after:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf(*pages: str) -> bytes:
    document = pymupdf.open()
    for text in pages:
        page = document.new_page()
        if text:
            page.insert_text((72, 72), text)
    return document.tobytes()


NDA_MAIN = (
    "Соглашение о неразглашении",
    "Раскрывающая сторона и Получающая сторона заключили соглашение.",
    "1. Предмет соглашения",
    "1.1 Получающая сторона обязуется не разглашать конфиденциальную информацию.",
    "1.2 Перечень конфиденциальной информации приведён в Приложении № 1.",
    "2. Срок",
    "2.1 Обязательства действуют три года после прекращения соглашения.",
)
NDA_ANNEX = (
    "Приложение № 1 к Соглашению о неразглашении",
    "1.1 Конфиденциальной информацией являются сведения о клиентах и ценах.",
)


def _knowledge_base() -> KnowledgeBase:
    return KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="gk-432",
                source_id=nda.GK_RF,
                source_title="ГК РФ",
                article="432",
                text=nda.LAW_QUOTES["nda_subject_undefined"][2],
            )
        ],
        embedder=HashingEmbedder(),
    )


def test_docx_keeps_order_of_paragraphs_and_tables() -> None:
    parsed = parse_bytes(
        _docx(
            "Соглашение",
            "1.1 Первый пункт.",
            table=[["Сведения", "Срок"], ["Цены", "3 года"]],
            after=("2.1 Пункт после таблицы.",),
        ),
        ".docx",
        "nda.docx",
    )

    assert [block.text for block in parsed.blocks] == [
        "Соглашение",
        "1.1 Первый пункт.",
        "Сведения | Срок",
        "Цены | 3 года",
        "2.1 Пункт после таблицы.",
    ]
    assert [block.kind for block in parsed.blocks][2:4] == [BlockKind.TABLE_ROW] * 2
    report = parsed.extraction
    assert (report.paragraphs, report.tables, report.table_rows) == (3, 1, 2)
    assert report.is_complete


def test_text_pdf_is_read_and_pages_without_text_are_recorded() -> None:
    parsed = parse_bytes(_pdf("1.1 Первая страница", "", "3.1 Третья страница"), ".pdf", "a.pdf")

    assert [block.page_number for block in parsed.blocks] == [1, 3]
    assert parsed.extraction.pages_total == 3
    assert parsed.extraction.pages_without_text == [2]
    assert not parsed.extraction.is_complete
    assert any("Страницы без текстового слоя: 2" in item for item in parsed.extraction.warnings)


def test_fully_scanned_pdf_is_rejected_with_reason() -> None:
    with pytest.raises(DocumentRejected) as error:
        preprocess(_pdf("", ""), ".pdf", "scan.pdf")

    assert error.value.code == "no_text_layer"
    assert "скан" in error.value.message


def test_docx_with_only_images_is_rejected_as_scan() -> None:
    document = DocxDocument()
    document.add_picture(io.BytesIO(PNG_1X1))
    buffer = io.BytesIO()
    document.save(buffer)

    with pytest.raises(EmptyDocumentError):
        parse_bytes(buffer.getvalue(), ".docx", "scan.docx")
    with pytest.raises(DocumentRejected) as error:
        preprocess(buffer.getvalue(), ".docx", "scan.docx")
    assert error.value.code == "no_text_layer"


def test_password_protected_pdf_is_rejected_with_reason() -> None:
    writer = PdfWriter()
    for page in PdfReader(io.BytesIO(_pdf("1.1 Текст"))).pages:
        writer.add_page(page)
    writer.encrypt("secret")
    buffer = io.BytesIO()
    writer.write(buffer)

    with pytest.raises(EncryptedDocumentError):
        parse_bytes(buffer.getvalue(), ".pdf", "locked.pdf")
    with pytest.raises(DocumentRejected) as error:
        preprocess(buffer.getvalue(), ".pdf", "locked.pdf")
    assert error.value.code == "encrypted_file"


@pytest.mark.parametrize(
    ("data", "code"),
    [(b"PK\x03\x04garbage", "corrupted_file"), (_docx(""), "empty_file")],
)
def test_empty_and_corrupted_docx_are_rejected(data, code) -> None:
    with pytest.raises(DocumentRejected) as error:
        preprocess(data, ".docx", "bad.docx")
    assert error.value.code == code


def test_annex_is_bound_to_main_document_and_chunked_separately() -> None:
    parsed = parse_bytes(_docx(*NDA_MAIN, *NDA_ANNEX), ".docx", "nda.docx")
    report = parsed.extraction

    assert [annex.annex_id for annex in report.annexes] == ["1"]
    assert report.annexes[0].bound_to_main
    assert report.missing_annexes == []
    assert {block.annex for block in parsed.blocks[-2:]} == {"1"}
    chunk_ids = [chunk.chunk_id for chunk in chunk_document(parsed)]
    assert "1.1" in chunk_ids and "прил1-1.1" in chunk_ids
    assert len(chunk_ids) == len(set(chunk_ids))


def test_condition_from_annex_is_taken_into_account() -> None:
    parsed = anonymize_document(parse_bytes(_docx(*NDA_MAIN, *NDA_ANNEX), ".docx", "nda.docx"))
    analyzer = ContractAnalyzer(_knowledge_base(), MockLLMClient(), profile=nda.PROFILE, top_k=1)

    report = asyncio.run(analyzer.analyze_document(parsed))

    assert report.supported_document
    assert not [r for r in report.results if (r.rule_id or "").startswith("nda_subject")]
    assert any(chunk.chunk_id.startswith("прил1-") for chunk in report.chunks)


def test_missing_annex_limits_dependent_rule() -> None:
    parsed = anonymize_document(parse_bytes(_docx(*NDA_MAIN), ".docx", "nda.docx"))
    assert parsed.extraction.missing_annexes == ["1"]
    assert not parsed.extraction.is_complete
    analyzer = ContractAnalyzer(_knowledge_base(), MockLLMClient(), profile=nda.PROFILE, top_k=1)

    report = asyncio.run(analyzer.analyze_document(parsed))

    rule_ids = {r.rule_id for r in report.results if r.rule_id}
    assert "nda_subject_undefined" not in rule_ids
    assert "nda_subject_undefined:annex_missing" in rule_ids
    note = next(r for r in report.results if r.rule_id == "nda_subject_undefined:annex_missing")
    assert "№ 1" in note.comment and note.contract_quote


def test_missing_annex_limits_employment_required_terms() -> None:
    parsed = anonymize_document(
        parse_bytes(
            _docx(
                "Трудовой договор",
                "Работодатель и Работник заключили настоящий договор.",
                "1.1 Работодатель принимает Работника на должность инженера.",
                "1.2 Место работы: г. Москва.",
                "2.1 Оплата труда производится в размере, указанном в Приложении № 1.",
                "3.1 Режим рабочего времени: пятидневная рабочая неделя.",
            ),
            ".docx",
            "contract.docx",
        )
    )
    knowledge = KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="tk-57",
                source_id="tk_rf",
                source_title="ТК РФ",
                article="57",
                text="Обязательными для включения в трудовой договор являются следующие "
                "условия: место работы; условия оплаты труда (в том числе размер тарифной "
                "ставки или оклада (должностного оклада) работника, доплаты, надбавки и "
                "поощрительные выплаты).",
            )
        ],
        embedder=HashingEmbedder(),
    )
    analyzer = ContractAnalyzer(knowledge, MockLLMClient(), profile=employment.PROFILE, top_k=1)

    report = asyncio.run(analyzer.analyze_document(parsed))

    rule_ids = {r.rule_id for r in report.results if r.rule_id}
    assert "missing_or_vague_salary_amount" not in rule_ids
    assert "missing_or_vague_salary_amount:annex_missing" in rule_ids


def test_extraction_snippets_are_anonymized() -> None:
    parsed = parse_bytes(
        _docx(
            "Соглашение",
            "1.1 Контакт +7 916 123-45-67 указан в Приложении № 2.",
        ),
        ".docx",
        "nda.docx",
    )
    anonymized = anonymize_document(parsed)

    assert "916" in parsed.extraction.annex_references[0].quote
    assert "916" not in anonymized.extraction.annex_references[0].quote
    assert anonymized.blocks[1].kind is BlockKind.PARAGRAPH
