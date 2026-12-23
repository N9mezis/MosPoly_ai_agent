from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import OpcError
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.domain.annexes import find_references, mark_annexes
from app.domain.models import BlockKind, ExtractionReport, ParsedDocument, TextBlock

SCAN_HINT = "Распознавание сканов (OCR) не поддерживается в текущей версии."


class UnsupportedDocumentError(ValueError):
    pass


class EmptyDocumentError(ValueError):
    pass


class CorruptedDocumentError(ValueError):
    pass


class EncryptedDocumentError(CorruptedDocumentError):
    """Файл защищён паролем: текст недоступен без него."""


def _normalize(text: str) -> str:
    return " ".join(text.replace(" ", " ").split())


def _iter_body_elements(container: Any) -> Iterator[Any]:
    """Итерирует элементы тела DOCX в порядке следования, раскрывая контент-контролы <w:sdt>."""
    for child in container:
        tag = child.tag.rsplit("}", 1)[-1] if "}" in child.tag else child.tag
        if tag == "sdt":
            for content in child:
                c_tag = content.tag.rsplit("}", 1)[-1] if "}" in content.tag else content.tag
                if c_tag == "sdtContent":
                    yield from _iter_body_elements(content)
        else:
            yield child


def _count_images(body: Any) -> int:
    return sum(1 for element in body.iter() if element.tag.endswith("}drawing"))


def parse_docx(stream: BinaryIO, filename: str) -> ParsedDocument:
    try:
        document = Document(stream)
    except (BadZipFile, OpcError, KeyError, ValueError, ET.ParseError) as error:
        raise CorruptedDocumentError(
            "Файл DOCX повреждён или имеет некорректный формат."
        ) from error

    paragraph_map = {paragraph._element: paragraph for paragraph in document.paragraphs}
    table_map = {table._element: table for table in document.tables}

    blocks: list[TextBlock] = []
    block_number = 1
    table_number = 0

    for child in _iter_body_elements(document.element.body):
        tag = child.tag.rsplit("}", 1)[-1] if "}" in child.tag else child.tag
        if child in paragraph_map or tag == "p":
            paragraph = paragraph_map.get(child) or Paragraph(child, document._body)
            text = _normalize(paragraph.text)
            if not text:
                continue
            blocks.append(
                TextBlock(block_id=f"p{block_number}", text=text, kind=BlockKind.PARAGRAPH)
            )
            block_number += 1
        elif child in table_map or tag == "tbl":
            table = table_map.get(child) or Table(child, document._body)
            table_number += 1
            for row_number, row in enumerate(table.rows, start=1):
                unique_cells: list[str] = []
                seen_tc: set[Any] = set()
                for cell in row.cells:
                    tc = getattr(cell, "_tc", None)
                    if tc is not None:
                        if tc in seen_tc:
                            continue
                        seen_tc.add(tc)
                    norm = _normalize(cell.text)
                    if norm:
                        unique_cells.append(norm)
                text = " | ".join(unique_cells)
                if text:
                    blocks.append(
                        TextBlock(
                            block_id=f"table-{table_number}-row-{row_number}",
                            text=text,
                            kind=BlockKind.TABLE_ROW,
                        )
                    )

    images = _count_images(document.element.body)
    if not blocks:
        if images:
            raise EmptyDocumentError(
                "В документе DOCX нет текстового слоя: он состоит из изображений "
                f"(возможно, это скан). {SCAN_HINT}"
            )
        raise EmptyDocumentError("Документ DOCX пуст и не содержит текста для анализа.")

    report = ExtractionReport(tables=table_number, images=images)
    return ParsedDocument(filename=filename, blocks=blocks, extraction=report)


def parse_pdf(stream: BinaryIO, filename: str) -> ParsedDocument:
    try:
        reader = PdfReader(stream)
        if reader.is_encrypted and not reader.decrypt(""):
            raise EncryptedDocumentError("Файл PDF защищён паролем.")
        pages = list(reader.pages)
    except EncryptedDocumentError:
        raise
    except (PdfReadError, OSError, ValueError, KeyError, TypeError) as error:
        if "decrypt" in str(error).lower() or "encrypt" in str(error).lower():
            raise EncryptedDocumentError("Файл PDF защищён паролем.") from error
        raise CorruptedDocumentError("Файл PDF повреждён или защищён от чтения.") from error

    blocks: list[TextBlock] = []
    block_number = 1
    pages_without_text: list[int] = []

    for page_number, page in enumerate(pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except (PdfReadError, ValueError, KeyError, TypeError) as error:
            raise CorruptedDocumentError(
                "Не удалось извлечь текст из повреждённого PDF."
            ) from error
        if not _normalize(page_text):
            pages_without_text.append(page_number)
            continue
        for raw_paragraph in page_text.splitlines():
            text = _normalize(raw_paragraph)
            if not text:
                continue
            blocks.append(
                TextBlock(
                    block_id=f"p{block_number}",
                    text=text,
                    page_number=page_number,
                )
            )
            block_number += 1

    if not blocks:
        if pages:
            raise EmptyDocumentError(
                f"PDF-файл не содержит текстового слоя (возможно, это скан). {SCAN_HINT}"
            )
        raise EmptyDocumentError("Документ PDF пуст и не содержит текста для анализа.")

    report = ExtractionReport(pages_total=len(pages), pages_without_text=pages_without_text)
    return ParsedDocument(filename=filename, blocks=blocks, extraction=report)


def _complete_report(document: ParsedDocument) -> ParsedDocument:
    """Размечает приложения и дополняет отчёт о полноте извлечения."""
    blocks, annexes = mark_annexes(document.blocks)
    references = find_references(blocks)
    present = {annex.annex_id for annex in annexes}
    missing = sorted({ref.annex_id for ref in references} - present)
    report = (document.extraction or ExtractionReport()).model_copy(
        update={
            "paragraphs": sum(1 for b in blocks if b.kind is BlockKind.PARAGRAPH),
            "table_rows": sum(1 for b in blocks if b.kind is BlockKind.TABLE_ROW),
            "characters": sum(len(b.text) for b in blocks),
            "annexes": annexes,
            "annex_references": references,
            "missing_annexes": missing,
        }
    )
    warnings: list[str] = []
    if report.pages_without_text:
        pages = ", ".join(str(page) for page in report.pages_without_text)
        warnings.append(
            f"Страницы без текстового слоя: {pages}. Их содержимое не извлечено и не проверяется."
        )
    if missing:
        ids = ", ".join(f"№ {item}" for item in missing)
        warnings.append(
            f"В тексте есть ссылки на приложения {ids}, но самих приложений в файле нет. "
            "Условия из них не проверяются."
        )
    if report.images:
        warnings.append(
            f"В документе есть изображения ({report.images}); текст на них не распознаётся."
        )
    report.warnings = warnings
    return document.model_copy(update={"blocks": blocks, "extraction": report})


def parse_bytes(data: bytes, suffix: str, filename: str) -> ParsedDocument:
    """Разбирает файл из памяти: исходник не нужно сохранять на диск (НФ-04)."""
    suffix = suffix.lower()
    if suffix not in (".docx", ".pdf"):
        raise UnsupportedDocumentError("Поддерживаются только файлы DOCX и PDF")
    if not data:
        kind = "DOCX" if suffix == ".docx" else "PDF"
        raise EmptyDocumentError(f"Файл {kind} пуст и не содержит данных.")
    if suffix == ".docx":
        return _complete_report(parse_docx(io.BytesIO(data), filename))
    return _complete_report(parse_pdf(io.BytesIO(data), filename))


def parse_document(path: str | Path) -> ParsedDocument:
    resolved = Path(path)
    suffix = resolved.suffix.lower()
    if suffix not in (".docx", ".pdf"):
        raise UnsupportedDocumentError("Поддерживаются только файлы DOCX и PDF")
    if not resolved.is_file():
        kind = "DOCX" if suffix == ".docx" else "PDF"
        raise CorruptedDocumentError(f"Файл {kind} не найден или недоступен.")
    return parse_bytes(resolved.read_bytes(), suffix, resolved.name)
