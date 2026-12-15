"""Разбор из памяти (parse_bytes) и предобработка при загрузке (preprocess)."""

from __future__ import annotations

import io

import pymupdf
import pytest
from docx import Document as DocxDocument

from app.documents.parser import UnsupportedDocumentError, parse_bytes, parse_document
from app.documents.upload import DocumentRejected, preprocess
from app.domain.anonymizer import contains_personal_data
from tests.paths import REPO_ROOT, TMP_DIR

CORRECT = REPO_ROOT / "data" / "contracts" / "correct" / "correct_01_accountant.docx"
PROBLEMATIC = (
    REPO_ROOT / "data" / "contracts" / "problematic" / "problematic_01_multiple_violations.docx"
)


def _pdf_bytes() -> bytes:
    document = pymupdf.open()
    first = document.new_page()
    first.insert_text((72, 72), "Employment contract\n1.1 The employee is hired.\n\n1.2 Salary")
    second = document.new_page()
    second.insert_text((72, 72), "2.1   Working   time\n2.2 Vacation")
    return document.tobytes()


def _docx_with_table() -> bytes:
    document = DocxDocument()
    document.add_paragraph("Трудовой  договор")
    document.add_paragraph("")
    document.add_paragraph("1.1 Работник принимается на должность.")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Работодатель"
    table.cell(0, 1).text = ""
    table.cell(1, 0).text = "Подпись"
    table.cell(1, 1).text = "Работник"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("path", [CORRECT, PROBLEMATIC])
def test_parse_bytes_matches_parse_document_docx(path):
    assert parse_bytes(path.read_bytes(), ".docx", path.name) == parse_document(path)


def test_parse_bytes_matches_parse_document_docx_with_table():
    path = TMP_DIR / "parser_table.docx"
    path.write_bytes(_docx_with_table())
    parsed = parse_bytes(path.read_bytes(), ".docx", path.name)
    assert parsed == parse_document(path)
    assert [block.block_id for block in parsed.blocks] == [
        "p1",
        "p2",
        "table-1-row-1",
        "table-1-row-2",
    ]
    assert parsed.blocks[1].text == "1.1 Работник принимается на должность."
    assert parsed.blocks[2].text == "Работодатель"
    assert parsed.blocks[3].text == "Подпись | Работник"


def test_parse_bytes_matches_parse_document_pdf():
    path = TMP_DIR / "parser_sample.pdf"
    path.write_bytes(_pdf_bytes())
    parsed = parse_bytes(path.read_bytes(), ".pdf", path.name)
    assert parsed == parse_document(path)
    assert parsed.filename == path.name
    assert [(block.block_id, block.page_number) for block in parsed.blocks] == [
        ("p1", 1),
        ("p2", 1),
        ("p3", 1),
        ("p4", 2),
        ("p5", 2),
    ]
    assert parsed.blocks[3].text == "2.1 Working time"


def test_parse_bytes_rejects_unknown_suffix():
    with pytest.raises(UnsupportedDocumentError):
        parse_bytes(b"hello", ".txt", "a.txt")


def test_preprocess_anonymizes_contract():
    document, page_count, classification = preprocess(CORRECT.read_bytes(), ".docx", CORRECT.name)
    assert classification.document_type_id == "employment-contract"
    texts = [block.text for block in document.blocks]
    assert document.filename == CORRECT.name
    assert page_count is None  # у DOCX нет страниц
    assert len(texts) == len(parse_document(CORRECT).blocks)
    assert not any("Иванова Ивана Ивановича" in text for text in texts)
    assert not any(contains_personal_data(text) for text in texts)


def test_preprocess_classifies_other_documents_without_rejecting():
    document = DocxDocument()
    document.add_paragraph("Счёт на оплату № 15")
    document.add_paragraph("1.1 Поставщик поставляет канцелярские товары.")
    buffer = io.BytesIO()
    document.save(buffer)
    _, _, classification = preprocess(buffer.getvalue(), ".docx", "invoice.docx")
    assert classification.document_type_id is None
    assert classification.kind.value in {"unknown", "unsupported"}


def test_preprocess_rejects_corrupted_file():
    with pytest.raises(DocumentRejected) as error:
        preprocess(b"PK\x03\x04garbage", ".docx", "broken.docx")
    assert error.value.code == "corrupted_file"
