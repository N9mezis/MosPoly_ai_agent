"""Межпунктовый анализ: противоречия со всеми цитатами, без смешения событий и единиц."""

from __future__ import annotations

import asyncio

import pytest

from app.analysis.analyzer import ContractAnalyzer
from app.domain.annexes import mark_annexes
from app.domain.chunker import chunk_document
from app.domain.crossclause import extract_facts, find_contradictions
from app.domain.models import ParsedDocument, TextBlock
from app.domain.profiles import nda
from app.knowledge.memory import KnowledgeBase
from app.llm.client import MockLLMClient
from app.llm.embeddings import HashingEmbedder

HEAD = [
    "Соглашение о неразглашении",
    "1. Предмет",
    "1.1 Получающая сторона обязуется не разглашать сведения Раскрывающей стороны.",
]


def _document(*clauses: str) -> ParsedDocument:
    blocks = [TextBlock(block_id=f"p{i}", text=t) for i, t in enumerate([*HEAD, *clauses])]
    marked, _ = mark_annexes(blocks)
    return ParsedDocument(filename="nda.docx", blocks=marked)


def _contradictions(*clauses: str):
    document = _document(*clauses)
    return find_contradictions(document.blocks, chunk_document(document))


def test_term_contradiction_contains_all_related_quotes() -> None:
    results = _contradictions(
        "2.1 Обязательства о неразглашении действуют 3 года после прекращения Соглашения.",
        "6.2 Получающая сторона соблюдает конфиденциальность 5 лет после прекращения Соглашения.",
    )

    assert [r.rule_id for r in results] == ["cross_clause_duration"]
    result = results[0]
    assert [q.chunk_id for q in result.related_quotes] == ["2.1", "6.2"]
    assert "3 года" in result.related_quotes[0].quote
    assert "5 лет" in result.related_quotes[1].quote
    assert "36 мес." in result.comment and "60 мес." in result.comment


def test_equal_terms_in_different_units_are_not_contradictions() -> None:
    assert not _contradictions(
        "2.1 Обязательства о неразглашении действуют 3 (три) года после прекращения Соглашения.",
        "6.2 Получающая сторона соблюдает конфиденциальность 36 месяцев после прекращения Соглашения.",
    )


def test_terms_from_different_events_are_not_compared() -> None:
    assert not _contradictions(
        "2.1 Обязательства о неразглашении действуют 3 года с момента подписания Соглашения.",
        "6.2 Получающая сторона соблюдает конфиденциальность 5 лет после прекращения Соглашения.",
    )


@pytest.mark.parametrize(
    ("first", "second", "conflict"),
    [
        ("10 рабочих дней", "14 календарных дней", False),
        ("10 рабочих дней", "10 дней", False),
        ("2 недели", "14 календарных дней", False),
        ("10 рабочих дней", "15 рабочих дней", True),
    ],
)
def test_working_and_calendar_days_are_not_mixed(first, second, conflict) -> None:
    results = _contradictions(
        f"3.1 Получающая сторона возвращает носители в течение {first} с момента получения "
        "требования.",
        f"3.4 Носители уничтожаются в течение {second} с момента получения требования.",
    )

    assert bool(results) is conflict


def test_penalty_amounts_compared_only_for_same_breach() -> None:
    same = _contradictions(
        "4.1 За разглашение сведений Получающая сторона уплачивает штраф 100 000 рублей.",
        "4.3 Штраф за разглашение сведений составляет 500 000 руб.",
    )
    different = _contradictions(
        "4.1 За разглашение сведений Получающая сторона уплачивает штраф 100 000 рублей.",
        "4.3 За невозврат носителей взыскивается штраф 50 000 рублей.",
    )

    assert [r.rule_id for r in same] == ["cross_clause_amount"]
    assert not different


def test_penalty_rate_formula_is_compared() -> None:
    results = _contradictions(
        "4.1 Неустойка составляет 0,1% от суммы за каждый день просрочки.",
        "7.2 Неустойка начисляется в размере 0,5% в день.",
    )

    assert [r.rule_id for r in results] == ["cross_clause_rate"]
    assert "0.1% за день" in results[0].comment and "0.5% за день" in results[0].comment


def test_right_and_prohibition_of_same_action_conflict_without_reservations() -> None:
    conflict = _contradictions(
        "2.1 Получающая сторона вправе копировать документы для внутренних целей.",
        "2.4 Получающая сторона не вправе копировать документы.",
    )
    reserved = _contradictions(
        "2.1 Получающая сторона вправе копировать документы для внутренних целей.",
        "2.4 Получающая сторона не вправе копировать документы без письменного согласия.",
    )

    assert [r.rule_id for r in conflict] == ["cross_clause_permission"]
    assert len(conflict[0].related_quotes) == 2
    assert not reserved


def test_reference_to_missing_clause_is_reported() -> None:
    results = _contradictions(
        "2.1 Сведения передаются в порядке, указанном в пункте 7.3.",
        "2.2 Исключения перечислены в пункте 1.1.",
        "2.3 Договор считается заключённым по пункту 1 статьи 432 ГК РФ.",
    )

    assert [r.rule_id for r in results] == ["cross_clause_dangling_reference"]
    assert results[0].chunk_id == "2.1"


def test_contradiction_between_main_text_and_annex() -> None:
    results = _contradictions(
        "2.1 Обязательства о неразглашении действуют 3 года после прекращения Соглашения.",
        "Приложение № 1 к Соглашению",
        "1.1 Обязательства о неразглашении действуют 5 лет после прекращения Соглашения.",
    )

    assert [q.chunk_id for q in results[0].related_quotes] == ["2.1", "прил1-1.1"]


def test_facts_reference_their_blocks() -> None:
    document = _document("2.1 Штраф за разглашение составляет 100 000 рублей.")

    facts = extract_facts(document.blocks, chunk_document(document))

    amount = next(fact for fact in facts if fact.kind == "amount")
    assert amount.block_id == "p3" and amount.chunk_id == "2.1" and amount.value == 100000


def test_analyzer_reports_contradictions_and_profile_can_disable_them() -> None:
    document = _document(
        "2.1 Обязательства о неразглашении действуют 3 года после прекращения Соглашения.",
        "6.2 Обязательства о неразглашении действуют 5 лет после прекращения Соглашения.",
    )
    knowledge = KnowledgeBase(chunks=[], embedder=HashingEmbedder())

    def run(params):
        analyzer = ContractAnalyzer(
            knowledge, MockLLMClient(), profile=nda.PROFILE, params=params, top_k=1
        )
        return asyncio.run(analyzer.analyze_document(document))

    enabled = run(None)
    disabled = run({**nda.PROFILE.params, "cross_clause": False})

    found = [r for r in enabled.results if r.rule_id == "cross_clause_duration"]
    assert len(found) == 1 and len(found[0].related_quotes) == 2
    assert not [r for r in disabled.results if (r.rule_id or "").startswith("cross_clause")]
