from __future__ import annotations

import re

from .anonymizer import AnonymizedText, anonymize_text
from .models import ContractChunk, ParsedDocument, TextBlock

CLAUSE_PATTERN = re.compile(r"^\s*(?P<id>\d+(?:\.\d+)+)[.)]?\s+")
SECTION_PATTERN = re.compile(r"^\s*(?:раздел|глава)\s+(?P<id>[IVXLC\d]+)\b", re.IGNORECASE)
NUMBERED_SECTION_PATTERN = re.compile(r"^\s*(?P<id>\d{1,2})[.)]?\s+(?=[А-ЯЁA-Z])(?P<rest>.+)$")


def _split_long_text(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]

    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + max_chars)
        if end < len(text):
            sentence_end = max(text.rfind(". ", start, end), text.rfind("; ", start, end))
            if sentence_end > start + max_chars // 2:
                end = sentence_end + 1
        pieces.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap_chars, start + 1)
    return [piece for piece in pieces if piece]


def _chunk_from_blocks(
    chunk_id: str,
    blocks: list[TextBlock],
    max_chars: int,
    overlap_chars: int,
) -> list[ContractChunk]:
    joined = "\n".join(block.text for block in blocks)
    if all(isinstance(block.text, AnonymizedText) for block in blocks):
        text: str = AnonymizedText(joined)
    else:
        text = anonymize_text(joined)
    parts = _split_long_text(text, max_chars=max_chars, overlap_chars=overlap_chars)
    page_numbers = sorted({block.page_number for block in blocks if block.page_number is not None})
    return [
        ContractChunk(
            chunk_id=chunk_id if len(parts) == 1 else f"{chunk_id}-{index}",
            text=part,
            block_ids=[block.block_id for block in blocks],
            page_numbers=page_numbers,
        )
        for index, part in enumerate(parts, start=1)
    ]


def _match_section(text: str) -> str | None:
    match = SECTION_PATTERN.match(text)
    if match:
        return match.group("id")
    numbered = NUMBERED_SECTION_PATTERN.match(text)
    if numbered and len(text.strip()) <= 120:
        return numbered.group("id")
    return None


def annex_chunk_id(annex: str | None, local_id: str) -> str:
    """Пункты приложения нумеруются заново, поэтому их ID получают префикс: «прил1-1.1»."""
    return local_id if annex is None else f"прил{annex}-{local_id}"


def chunk_document(
    document: ParsedDocument,
    max_chars: int = 4000,
    overlap_chars: int = 300,
) -> list[ContractChunk]:
    chunks: list[ContractChunk] = []
    current_blocks: list[TextBlock] = []
    current_id = "intro"
    current_is_section = False
    current_annex: str | None = None
    generated_id = 1

    def flush(*, keep_lone_heading: bool = False) -> None:
        nonlocal current_blocks, current_is_section
        if current_blocks:
            is_lone_heading = current_is_section and len(current_blocks) == 1
            if not is_lone_heading or keep_lone_heading:
                chunks.extend(
                    _chunk_from_blocks(
                        current_id,
                        current_blocks,
                        max_chars=max_chars,
                        overlap_chars=overlap_chars,
                    )
                )
            current_blocks = []
            current_is_section = False

    for block in document.blocks:
        if block.annex != current_annex:
            # Приложение — отдельная часть: его пункты не сливаются с основным текстом.
            flush(keep_lone_heading=True)
            current_annex = block.annex
            current_id = annex_chunk_id(current_annex, "заголовок")
            current_is_section = True
            current_blocks.append(block)
            continue
        clause_match = CLAUSE_PATTERN.match(block.text)
        if clause_match:
            clause_id = annex_chunk_id(current_annex, clause_match.group("id"))
            can_merge_heading = (
                current_is_section
                and len(current_blocks) == 1
                and (
                    bool(SECTION_PATTERN.match(current_blocks[0].text))
                    or not current_blocks[0].text.rstrip().endswith((".", ";"))
                    or current_id == clause_id.split(".", 1)[0]
                    or current_id == annex_chunk_id(current_annex, "заголовок")
                )
            )
            if can_merge_heading:
                current_id = clause_id
                current_is_section = False
                current_blocks.append(block)
            else:
                flush()
                current_id = clause_id
                current_is_section = False
                current_blocks.append(block)
            continue

        section_id = _match_section(block.text)
        if section_id is not None:
            flush()
            current_id = annex_chunk_id(current_annex, section_id)
            current_is_section = True
            current_blocks.append(block)
            continue

        if (
            current_blocks
            and sum(len(item.text) for item in current_blocks) + len(block.text) > max_chars
        ):
            flush()
            current_id = annex_chunk_id(current_annex, f"chunk-{generated_id}")
            generated_id += 1
        current_blocks.append(block)

    flush(keep_lone_heading=not chunks)
    return chunks
