"""Приём файла: проверка допустимости (Ф-01), типа документа (Ф-12) и обезличивание (НФ-04).

Исходник не сохраняется: файл разбирается один раз из памяти, сразу проверяются
наличие текста и тип документа, текст обезличивается. В БД попадают только
обезличенные блоки (`documents.blocks`) и служебная информация о файле.
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from pathlib import Path

from fastapi import UploadFile

from app.analysis.analyzer import anonymize_document
from app.core.errors import AppError
from app.domain.classifier import is_supported_employment_contract
from app.domain.models import ParsedDocument, TextBlock

from .parser import EmptyDocumentError, parse_bytes

ALLOWED_SUFFIXES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}
_MAGIC = {".docx": b"PK\x03\x04", ".pdf": b"%PDF"}


class DocumentRejected(AppError):
    status_code = 422
    code = "document_rejected"


@dataclass(slots=True)
class StoredUpload:
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    page_count: int | None
    blocks: list[TextBlock]  # уже обезличенные


async def _read_checked(file: UploadFile, *, max_bytes: int) -> tuple[bytes, str, str]:
    """Проверяет расширение, размер и сигнатуру. Возвращает (данные, расширение, имя файла)."""
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise DocumentRejected(
            "Неподдерживаемый формат файла. Загрузите договор в формате DOCX или PDF.",
            code="unsupported_format",
        )

    data = await file.read(max_bytes + 1)
    if not data:
        raise DocumentRejected("Файл пустой. Загрузите заполненный договор.", code="empty_file")
    if len(data) > max_bytes:
        raise DocumentRejected(
            f"Файл слишком большой. Максимальный размер — {max_bytes // (1024 * 1024)} МБ.",
            code="file_too_large",
        )
    if not data.startswith(_MAGIC[suffix]):
        raise DocumentRejected(
            "Файл повреждён или его содержимое не соответствует расширению.",
            code="corrupted_file",
        )
    return data, suffix, filename


def preprocess(data: bytes, suffix: str, filename: str) -> tuple[ParsedDocument, int | None]:
    """Разбор, проверка текста и типа, обезличивание. Синхронная: вызывать в потоке.

    Возвращает (обезличенный документ, число страниц).
    """
    try:
        parsed = parse_bytes(data, suffix, filename)
    except EmptyDocumentError as error:
        if suffix == ".pdf" or "текстового слоя" in str(error):
            raise DocumentRejected(
                "В файле не найден текст. Возможно, это скан: распознавание пока не поддерживается.",
                code="no_text_layer",
            ) from error
        raise DocumentRejected(
            "Документ пуст и не содержит текста для анализа.",
            code="empty_file",
        ) from error
    except Exception as error:  # CorruptedDocumentError и любые сбои разбора
        raise DocumentRejected(
            "Не удалось прочитать файл: он повреждён или защищён паролем.",
            code="corrupted_file",
        ) from error

    text_length = sum(len(block.text) for block in parsed.blocks)
    if text_length == 0:
        raise DocumentRejected(
            "В файле не найден текст. Возможно, это скан: распознавание пока не поддерживается.",
            code="no_text_layer",
        )

    if not is_supported_employment_contract(parsed):
        raise DocumentRejected(
            "Документ не похож на трудовой договор. В первой версии проверяются только "
            "трудовые договоры.",
            code="not_employment_contract",
        )

    pages = {block.page_number for block in parsed.blocks if block.page_number}
    return anonymize_document(parsed), len(pages) or None


async def store_upload(file: UploadFile, *, max_bytes: int) -> StoredUpload:
    data, suffix, filename = await _read_checked(file, max_bytes=max_bytes)
    anonymized, page_count = await asyncio.to_thread(preprocess, data, suffix, filename)
    return StoredUpload(
        filename=filename,
        mime_type=ALLOWED_SUFFIXES[suffix],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        page_count=page_count,
        blocks=anonymized.blocks,
    )
