"""Сверка выбранного типа с видом документа: уточнение до анализа, без «чистого» отчёта."""

from __future__ import annotations

import asyncio

import pytest

from app.analysis.analyzer import ContractAnalyzer
from app.analysis.type_check import (
    CONFIRMED_BY_USER,
    MATCHED,
    TypeClarificationRequired,
    classify_blocks,
    resolve_type_check,
    unverified_notice,
)
from app.domain.models import ParsedDocument, TextBlock
from app.domain.profiles import employment, nda
from app.knowledge.memory import KnowledgeBase
from app.llm.client import MockLLMClient
from app.llm.embeddings import HashingEmbedder
from tests.test_classifier import (
    EMPLOYMENT_AND_NDA_IN_ONE,
    LABOR_WITH_NDA_SECTION,
    NDA_WITH_UNUSUAL_HEADER,
)


def _blocks(document: ParsedDocument) -> list[dict]:
    return [block.model_dump() for block in document.blocks]


def test_matching_type_passes() -> None:
    detected = classify_blocks("nda.docx", _blocks(NDA_WITH_UNUSUAL_HEADER))

    check = resolve_type_check(
        detected, selected_type_id="nda", selected_title="NDA", confirmed=False
    )

    assert check["status"] == MATCHED
    assert unverified_notice(check) is None


def test_mismatch_asks_to_clarify_and_suggests_detected_type() -> None:
    detected = classify_blocks("contract.docx", _blocks(LABOR_WITH_NDA_SECTION))

    with pytest.raises(TypeClarificationRequired) as error:
        resolve_type_check(detected, selected_type_id="nda", selected_title="NDA", confirmed=False)

    assert error.value.status_code == 409
    assert error.value.code == "document_type_clarification_required"
    assert error.value.details["suggested_type_id"] == "employment-contract"
    assert error.value.details["evidence"]


@pytest.mark.parametrize(
    ("blocks", "kind"),
    [
        (_blocks(EMPLOYMENT_AND_NDA_IN_ONE), "mixed"),
        ([TextBlock(block_id="p0", text="Счёт на оплату").model_dump()], "unknown"),
    ],
)
def test_mixed_and_unknown_require_clarification(blocks, kind) -> None:
    detected = classify_blocks("document.docx", blocks)

    with pytest.raises(TypeClarificationRequired) as error:
        resolve_type_check(
            detected, selected_type_id="employment-contract", selected_title="ТД", confirmed=False
        )

    assert error.value.details["detected_kind"] == kind
    assert error.value.details["suggested_type_id"] is None


def test_confirmed_mismatch_runs_but_is_marked_unverified() -> None:
    detected = classify_blocks(
        "document.docx", [TextBlock(block_id="p0", text="Текст").model_dump()]
    )

    check = resolve_type_check(
        detected, selected_type_id="employment-contract", selected_title="ТД", confirmed=True
    )

    assert check["status"] == CONFIRMED_BY_USER
    assert "не подтверждён" in unverified_notice(check)


def test_analyzer_skips_type_gate_only_when_type_confirmed() -> None:
    knowledge = KnowledgeBase(chunks=[], embedder=HashingEmbedder())
    analyzer = ContractAnalyzer(knowledge, MockLLMClient(), profile=nda.PROFILE, top_k=1)

    rejected = asyncio.run(analyzer.analyze_document(LABOR_WITH_NDA_SECTION))
    confirmed = asyncio.run(analyzer.analyze_document(LABOR_WITH_NDA_SECTION, type_confirmed=True))

    assert not rejected.supported_document
    assert confirmed.supported_document
    assert employment.PROFILE.matches_document(LABOR_WITH_NDA_SECTION)
