"""Приложения к договору: разметка блоков, ссылки из основного текста, отсутствующие.

Приложение начинается с отдельной строки-заголовка «Приложение № 1 (к Соглашению …)».
Все блоки после него до следующего такого заголовка относятся к приложению и
проверяются вместе с основным текстом. Ссылка «… приведён в Приложении № 2» без
самого приложения в файле делает зависимые правила неприменимыми: вместо вывода
«условие не определено» выдаётся пометка об ограничении проверки.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .models import (
    AnnexInfo,
    AnnexReference,
    CheckStatus,
    ChunkCheckResult,
    ContractChunk,
    TextBlock,
)

ANNEX_ID = r"(?-i:\d{1,2}|[А-ЯЁA-Z])"  # буквенный номер — только заглавная буква
ANNEX_HEADING = re.compile(
    rf"^\s*приложени[ея]\s*(?:№\s*)?(?P<id>{ANNEX_ID})\b(?P<rest>.*)$", re.IGNORECASE
)
BOUND_TO_MAIN = re.compile(r"\bк\s+(?:настоящему\s+)?(?:соглашени|договор)\w*", re.IGNORECASE)
REFERENCE = re.compile(
    rf"\bприложени\w*\s*(?:№+\s*)?(?P<ids>{ANNEX_ID}(?:\s*(?:,|и)\s*(?:№\s*)?{ANNEX_ID})*)\b",
    re.IGNORECASE,
)
REFERENCE_ID = re.compile(ANNEX_ID)
REFERENCE_VERBS = re.compile(r"\bявля\w*|\bсодерж\w*|\bприведен\w*|\bуказан\w*", re.IGNORECASE)
SENTENCE = re.compile(r"(?<=[.!?;])\s+")


def _annex_heading(text: str) -> str | None:
    match = ANNEX_HEADING.match(text)
    if match is None or len(text) > 200:
        return None
    rest = match.group("rest").strip()
    # «Приложение № 1 является неотъемлемой частью…» — ссылка, а не заголовок.
    if REFERENCE_VERBS.search(rest) and not BOUND_TO_MAIN.search(rest):
        return None
    if rest.endswith(".") and not BOUND_TO_MAIN.search(rest):
        return None
    return match.group("id").upper()


def mark_annexes(blocks: list[TextBlock]) -> tuple[list[TextBlock], list[AnnexInfo]]:
    """Проставляет блокам номер приложения. Первый блок документа заголовком не считается."""
    marked: list[TextBlock] = []
    annexes: dict[str, AnnexInfo] = {}
    current: str | None = None
    for index, block in enumerate(blocks):
        annex_id = _annex_heading(block.text) if index > 0 else None
        if annex_id is not None and annex_id not in annexes:
            current = annex_id
            annexes[annex_id] = AnnexInfo(
                annex_id=annex_id,
                title=block.text,
                first_block_id=block.block_id,
                blocks=0,
                bound_to_main=bool(BOUND_TO_MAIN.search(block.text)),
            )
        if current is not None:
            annexes[current].blocks += 1
        marked.append(block.model_copy(update={"annex": current}))
    return marked, list(annexes.values())


def _quote(text: str, start: int) -> str:
    offset = 0
    for sentence in SENTENCE.split(text):
        end = offset + len(sentence)
        if offset <= start <= end:
            return sentence.strip()[:200]
        offset = end + 1
    return text[:200]


def find_references(blocks: Iterable[TextBlock]) -> list[AnnexReference]:
    """Ссылки на приложения из основного текста (сами приложения не учитываются)."""
    references: list[AnnexReference] = []
    seen: set[tuple[str, str]] = set()
    for block in blocks:
        if block.annex is not None:
            continue
        for match in REFERENCE.finditer(block.text):
            for annex_id in REFERENCE_ID.findall(match.group("ids")):
                key = (annex_id.upper(), block.block_id)
                if key in seen:
                    continue
                seen.add(key)
                references.append(
                    AnnexReference(
                        annex_id=annex_id.upper(),
                        block_id=block.block_id,
                        quote=_quote(block.text, match.start()),
                    )
                )
    return references


@dataclass(slots=True)
class AnnexIndex:
    """Приложения документа и ссылки на них — для правил профиля."""

    present: set[str] = field(default_factory=set)
    references: list[AnnexReference] = field(default_factory=list)

    @classmethod
    def from_blocks(cls, blocks: list[TextBlock]) -> AnnexIndex:
        return cls(
            present={block.annex for block in blocks if block.annex is not None},
            references=find_references(blocks),
        )

    @property
    def missing(self) -> list[str]:
        return sorted({ref.annex_id for ref in self.references} - self.present)

    def missing_in(self, chunk: ContractChunk) -> list[AnnexReference]:
        """Ссылки из пункта на приложения, которых нет в документе."""
        missing = set(self.missing)
        block_ids = set(chunk.block_ids)
        return [
            ref for ref in self.references if ref.annex_id in missing and ref.block_id in block_ids
        ]


def limitation_note(
    chunk: ContractChunk,
    references: list[AnnexReference],
    *,
    rule_id: str,
    subject: str,
) -> ChunkCheckResult:
    """Пометка: условие вынесено в отсутствующее приложение, правило не применено."""
    ids = ", ".join(f"№ {ref}" for ref in sorted({item.annex_id for item in references}))
    return ChunkCheckResult(
        chunk_id=chunk.chunk_id,
        status=CheckStatus.WARNING,
        contract_quote=references[0].quote,
        comment=(
            f"{subject}: условие вынесено в приложение {ids}, которого нет в загруженном "
            "файле. Проверка этого условия не выполнена."
        ),
        recommendation=f"Загрузите документ вместе с приложением {ids}.",
        validation_notes=[f"Правило {rule_id} ограничено: нет приложения {ids}"],
        origin="rule_required",
        rule_id=f"{rule_id}:annex_missing",
    )


def limit_by_missing_annexes(
    findings: list[ChunkCheckResult],
    chunks: list[ContractChunk],
    annexes: AnnexIndex,
    *,
    dependent_rules: dict[str, str],
) -> list[ChunkCheckResult]:
    """Заменяет выводы зависимых правил пометкой об ограничении, если их пункт
    ссылается на отсутствующее приложение. `dependent_rules`: rule_id → что проверяется."""
    if not annexes.missing:
        return findings
    by_id = {chunk.chunk_id: chunk for chunk in chunks}
    limited: list[ChunkCheckResult] = []
    for finding in findings:
        chunk = by_id.get(finding.chunk_id)
        subject = dependent_rules.get(finding.rule_id or "")
        references = annexes.missing_in(chunk) if chunk is not None and subject else []
        if references:
            limited.append(
                limitation_note(chunk, references, rule_id=finding.rule_id, subject=subject)
            )
        else:
            limited.append(finding)
    return limited
