import pytest

from app.domain.models import CheckStatus, ContractChunk, RegulationChunk, RequiredTermEvidence
from app.domain.rules import (
    LAW_QUOTES,
    REQUIRED_TERM_QUOTES,
    check_hard_constraints,
    check_required_terms,
    evaluate_hard_constraints,
)
from app.domain.schedule import extract_schedule_facts
from app.knowledge.memory import KnowledgeBase
from app.llm.embeddings import HashingEmbedder


def _knowledge_base() -> KnowledgeBase:
    return KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id=f"tk-{article}",
                source_id="tk",
                source_title="Трудовой кодекс Российской Федерации",
                article=article,
                text=quote,
            )
            for article, quote in LAW_QUOTES.items()
        ],
        embedder=HashingEmbedder(),
    )


def _required_terms_knowledge_base() -> KnowledgeBase:
    return KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id=f"tk-required-{term}",
                source_id="tk",
                source_title="Трудовой кодекс Российской Федерации",
                article=article,
                text=quote,
            )
            for term, (article, quote) in REQUIRED_TERM_QUOTES.items()
        ],
        embedder=HashingEmbedder(),
    )


@pytest.mark.parametrize(
    ("chunk_text", "article"),
    [
        ("3.2 Заработная плата выплачивается один раз в месяц 20 числа.", "136"),
        ("4.1 Продолжительность рабочего времени составляет 45 часов в неделю.", "91"),
        (
            "4.3 Ежегодный основной оплачиваемый отпуск предоставляется "
            "продолжительностью 14 календарных дней.",
            "115",
        ),
        ("5.1 Работнику устанавливается испытательный срок шесть месяцев.", "70"),
    ],
)
def test_detects_direct_numeric_violation(chunk_text: str, article: str) -> None:
    chunk = ContractChunk(chunk_id="test", text=chunk_text)
    document_text = "Работодатель принимает Работника на должность специалиста отдела продаж."

    results = check_hard_constraints(chunk, document_text, _knowledge_base())

    assert len(results) == 1
    result = results[0]
    assert result.status == CheckStatus.VIOLATION
    assert result.source.endswith(f"статья {article}")
    assert result.contract_quote
    assert result.law_quote == LAW_QUOTES[article]


@pytest.mark.parametrize(
    "chunk_text",
    [
        "3.2 Заработная плата выплачивается 20 и 5 числа каждого месяца.",
        "4.1 Продолжительность рабочего времени составляет 40 часов в неделю.",
        "4.3 Ежегодный основной оплачиваемый отпуск составляет 28 календарных дней.",
        "5.1 Испытательный срок составляет три месяца.",
    ],
)
def test_does_not_flag_compliant_limits(chunk_text: str) -> None:
    chunk = ContractChunk(chunk_id="test", text=chunk_text)
    document_text = "Работодатель принимает Работника на должность специалиста."

    assert check_hard_constraints(chunk, document_text, _knowledge_base()) == []


@pytest.mark.parametrize(
    ("chunk_text", "article"),
    [
        ("4.1 Продолжительность работы 40 часов в неделю.", "91"),
        ("4.2 Ежегодный оплачиваемый отпуск 28 календарных дней.", "115"),
        ("7.1 Испытательный срок составляет три месяца.", "70"),
    ],
)
def test_marks_compliant_numeric_article_as_resolved(
    chunk_text: str,
    article: str,
) -> None:
    evaluation = evaluate_hard_constraints(
        ContractChunk(chunk_id="test", text=chunk_text),
        "Работодатель принимает Работника на должность специалиста.",
        _knowledge_base(),
    )

    assert evaluation.findings == []
    assert article in evaluation.resolved_articles


def test_allows_six_month_probation_for_director() -> None:
    chunk = ContractChunk(
        chunk_id="5.1",
        text="5.1 Работнику устанавливается испытательный срок шесть месяцев.",
    )
    document_text = "Работодатель принимает Работника на должность директора организации."

    assert check_hard_constraints(chunk, document_text, _knowledge_base()) == []


def test_detects_multiple_numeric_violations_in_one_chunk() -> None:
    chunk = ContractChunk(
        chunk_id="4.1",
        text=(
            "4.1 Продолжительность рабочего времени составляет 45 часов в неделю. "
            "Ежегодный основной оплачиваемый отпуск составляет 14 календарных дней."
        ),
    )

    results = check_hard_constraints(
        chunk,
        "Работодатель принимает Работника на должность специалиста.",
        _knowledge_base(),
    )

    assert {result.source.rsplit(" ", 1)[-1] for result in results} == {"91", "115"}


def test_required_terms_accepts_specific_contract_terms() -> None:
    chunks = [
        ContractChunk(
            chunk_id="1.1",
            text="1.1 Работодатель принимает Работника на должность бухгалтера.",
        ),
        ContractChunk(
            chunk_id="1.2",
            text="1.2 Работник ведет бухгалтерский учет и готовит отчетность.",
        ),
        ContractChunk(chunk_id="1.3", text="1.3 Место работы: г. Москва."),
        ContractChunk(
            chunk_id="3.1",
            text="3.1 Работнику устанавливается оклад 80 000 рублей в месяц.",
        ),
        ContractChunk(
            chunk_id="4.2",
            text=("4.2 Режим работы: пятидневная рабочая неделя; время работы с 9:00 до 18:00."),
        ),
    ]

    assert check_required_terms(chunks, _required_terms_knowledge_base()) == []


def test_required_terms_detects_vague_terms_in_relevant_chunks() -> None:
    chunks = [
        ContractChunk(
            chunk_id="1.1",
            text="1.1 Работодатель принимает Работника на должность специалиста.",
        ),
        ContractChunk(
            chunk_id="1.2",
            text=(
                "1.2 Работник выполняет любые поручения Работодателя. "
                "Конкретный вид поручаемой работы договором не определяется."
            ),
        ),
        ContractChunk(
            chunk_id="1.3",
            text="1.3 Место выполнения работы не указывается.",
        ),
        ContractChunk(
            chunk_id="3.1",
            text="3.1 Размер заработной платы определяет Работодатель.",
        ),
        ContractChunk(
            chunk_id="4.2",
            text=(
                "4.2 Работодатель самостоятельно определяет начало и окончание "
                "рабочего дня и может изменить график без уведомления."
            ),
        ),
    ]

    results = check_required_terms(chunks, _required_terms_knowledge_base())

    assert [(result.chunk_id, result.source.rsplit(" ", 1)[-1]) for result in results] == [
        ("1.3", "57"),
        ("1.2", "57"),
        ("3.1", "57"),
        ("4.2", "100"),
    ]
    assert all(result.status == CheckStatus.WARNING for result in results)
    assert all(result.contract_quote for result in results)


def test_required_terms_reports_terms_absent_from_document() -> None:
    chunks = [ContractChunk(chunk_id="intro", text="Трудовой договор")]

    results = check_required_terms(chunks, _required_terms_knowledge_base())

    assert len(results) == 4
    assert all(result.chunk_id == "document" for result in results)
    assert all(not result.contract_quote for result in results)


def test_empty_or_uncertain_model_evidence_keeps_explicit_rules() -> None:
    chunks = [
        ContractChunk(chunk_id="3.1", text="Размер заработной платы определяет Работодатель.")
    ]
    evidence = [RequiredTermEvidence(term="salary", state="uncertain", chunk_id="", quote="")]
    for observations in ([], evidence):
        results = check_required_terms(
            chunks, _required_terms_knowledge_base(), evidence=observations
        )
        assert [(item.chunk_id, item.rule_id, item.origin) for item in results] == [
            ("3.1", "missing_or_vague_salary_amount", "rule_required")
        ]


def test_model_cannot_invent_a_missing_term_quote_or_ignore_an_amount_elsewhere() -> None:
    chunk = ContractChunk(chunk_id="3.1", text="Оплата согласуется по итогам месяца.")
    absent = RequiredTermEvidence(term="salary", state="absent", chunk_id="3.1", quote=chunk.text)
    assert check_required_terms([chunk], _required_terms_knowledge_base(), evidence=[absent])
    invalid = absent.model_copy(update={"quote": "Придуманная формулировка"})
    assert check_required_terms([chunk], _required_terms_knowledge_base(), evidence=[invalid]) == []
    amount = ContractChunk(chunk_id="3.2", text="Должностной оклад составляет 80 000 рублей.")
    assert (
        check_required_terms([chunk, amount], _required_terms_knowledge_base(), evidence=[absent])
        == []
    )


@pytest.mark.parametrize(
    ("clause", "expect_violation"),
    [
        ("Предоставляется ежегодный основной оплачиваемый отпуск на 21 календарный день.", True),
        ("Предоставляются 22 календарных дня ежегодного основного оплачиваемого отпуска.", True),
        ("Ежегодный дополнительный оплачиваемый отпуск составляет 5 календарных дней.", False),
        ("Ежегодный оплачиваемый отпуск составляет не менее 28 календарных дней.", False),
    ],
)
def test_annual_leave_days_are_read_in_both_orders(clause, expect_violation):
    findings = check_hard_constraints(
        ContractChunk(chunk_id="4.3", text=clause), clause, _knowledge_base()
    )
    assert bool(findings) is expect_violation


@pytest.mark.parametrize(
    ("schedule_text", "break_text", "expected"),
    [
        (
            "Работник на смене с 08:30 до 18:30 с понедельника по пятницу.",
            "Перерыв с 13:00 до 14:00 не включается в рабочее время.",
            {"91"},
        ),
        (
            "С понедельника по пятницу работник занят по восемь часов, а в субботу — шесть часов.",
            "Перерыв длится один час.",
            {"91"},
        ),
        (
            "По будням смена с 08:00 до 16:20.",
            "Перерыв для отдыха и питания с 12:00 до 12:20.",
            {"108"},
        ),
        (
            "По будням смена с 08:00 до 12:00.",
            "Перерыв для отдыха и питания не предоставляется.",
            set(),
        ),
        (
            "По будням смена с 08:00 до 17:30.",
            "Перерыв для отдыха и питания длится один час тридцать минут.",
            set(),
        ),
        (
            "Применяется суммированный учёт. С понедельника по пятницу смена с 08:00 до 18:30.",
            "Перерыв с 13:00 до 14:00.",
            set(),
        ),
    ],
)
def test_calculates_weekly_hours_and_checks_the_meal_break(schedule_text, break_text, expected):
    chunks = [
        ContractChunk(chunk_id="4.1", text=schedule_text),
        ContractChunk(chunk_id="4.2", text=break_text),
    ]
    document_text = "\n".join(chunk.text for chunk in chunks)
    schedule = extract_schedule_facts(chunks)
    findings = [
        finding
        for chunk in chunks
        for finding in evaluate_hard_constraints(
            chunk, document_text, _knowledge_base(), schedule=schedule
        ).findings
    ]
    assert {finding.source.rsplit(" ", 1)[-1] for finding in findings} == expected
    for finding in findings:
        assert finding.contract_quote in next(
            c.text for c in chunks if c.chunk_id == finding.chunk_id
        )
