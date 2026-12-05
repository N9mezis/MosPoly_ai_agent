from __future__ import annotations

import io
from pathlib import Path
from typing import BinaryIO

from docx import Document
from pypdf import PdfReader

from app.domain.models import ParsedDocument, TextBlock


class UnsupportedDocumentError(ValueError):
    pass


def _normalize(text: str) -> str:
    return " ".join(text.replace("\u00a0", " ").split())


def parse_docx(stream: BinaryIO, filename: str) -> ParsedDocument:
    document = Document(stream)
    blocks: list[TextBlock] = []
    block_number = 1

    for paragraph in document.paragraphs:
        text = _normalize(paragraph.text)
        if not text:
            continue
        blocks.append(TextBlock(block_id=f"p{block_number}", text=text))
        block_number += 1

    for table_number, table in enumerate(document.tables, start=1):
        for row_number, row in enumerate(table.rows, start=1):
            cells = [_normalize(cell.text) for cell in row.cells]
            text = " | ".join(cell for cell in cells if cell)
            if text:
                blocks.append(
                    TextBlock(
                        block_id=f"table-{table_number}-row-{row_number}",
                        text=text,
                    )
                )

    return ParsedDocument(filename=filename, blocks=blocks)


def parse_pdf(stream: BinaryIO, filename: str) -> ParsedDocument:
    reader = PdfReader(stream)
    blocks: list[TextBlock] = []
    block_number = 1

    for page_number, page in enumerate(reader.pages, start=1):
        page_text = page.extract_text() or ""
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

    return ParsedDocument(filename=filename, blocks=blocks)


def parse_bytes(data: bytes, suffix: str, filename: str) -> ParsedDocument:
    """Разбирает файл из памяти: исходник не нужно сохранять на диск (НФ-04)."""
    suffix = suffix.lower()
    if suffix == ".docx":
        return parse_docx(io.BytesIO(data), filename)
    if suffix == ".pdf":
        return parse_pdf(io.BytesIO(data), filename)
    raise UnsupportedDocumentError("Поддерживаются только файлы DOCX и PDF")


def parse_document(path: str | Path) -> ParsedDocument:
    resolved = Path(path)
    suffix = resolved.suffix.lower()
    if suffix not in (".docx", ".pdf"):
        raise UnsupportedDocumentError("Поддерживаются только файлы DOCX и PDF")
    return parse_bytes(resolved.read_bytes(), suffix, resolved.name)
