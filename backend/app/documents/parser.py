from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import OpcError
from docx.table import Table
from docx.text.paragraph import Paragraph
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.domain.models import ParsedDocument, TextBlock


class UnsupportedDocumentError(ValueError):
    pass


class EmptyDocumentError(ValueError):
    pass


class CorruptedDocumentError(ValueError):
    pass


def _normalize(text: str) -> str:
    return " ".join(text.replace("\u00a0", " ").split())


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


def parse_docx(path: Path) -> ParsedDocument:
    if not path.is_file():
        raise CorruptedDocumentError("Файл DOCX не найден или недоступен.")
    if path.stat().st_size == 0:
        raise EmptyDocumentError("Файл DOCX пуст и не содержит данных.")

    try:
        document = Document(path)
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
            blocks.append(TextBlock(block_id=f"p{block_number}", text=text))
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
                        )
                    )

    if not blocks:
        raise EmptyDocumentError("Документ DOCX пуст и не содержит текста для анализа.")

    return ParsedDocument(filename=path.name, blocks=blocks)


def parse_pdf(path: Path) -> ParsedDocument:
    if not path.is_file():
        raise CorruptedDocumentError("Файл PDF не найден или недоступен.")
    if path.stat().st_size == 0:
        raise EmptyDocumentError("Файл PDF пуст и не содержит данных.")

    try:
        reader = PdfReader(path)
        pages = list(reader.pages)
    except (PdfReadError, OSError, ValueError, KeyError, TypeError) as error:
        raise CorruptedDocumentError("Файл PDF повреждён или защищён от чтения.") from error

    blocks: list[TextBlock] = []
    block_number = 1

    for page_number, page in enumerate(pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except (PdfReadError, ValueError, KeyError, TypeError) as error:
            raise CorruptedDocumentError(
                "Не удалось извлечь текст из повреждённого PDF."
            ) from error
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
                "PDF-файл не содержит текстового слоя (возможно, это скан). "
                "Распознавание сканов (OCR) не поддерживается в текущей версии."
            )
        raise EmptyDocumentError("Документ PDF пуст и не содержит текста для анализа.")

    return ParsedDocument(filename=path.name, blocks=blocks)


def parse_document(path: str | Path) -> ParsedDocument:
    resolved = Path(path)
    suffix = resolved.suffix.lower()
    if suffix == ".docx":
        return parse_docx(resolved)
    if suffix == ".pdf":
        return parse_pdf(resolved)
    raise UnsupportedDocumentError("Поддерживаются только файлы DOCX и PDF")
