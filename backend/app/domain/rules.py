from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass

from .chunker import NUMBERED_SECTION_PATTERN, SECTION_PATTERN
from .models import (
    CheckStatus,
    ChunkCheckResult,
    ContractChunk,
    RegulationChunk,
    RequiredTerm,
    RequiredTermEvidence,
    RequiredTermState,
)
from .ports import ArticleLookup
from .schedule import NON_WEEKLY_SCHEDULE, ScheduleFacts


@dataclass(frozen=True)
class HardConstraintEvaluation:
    """Deterministic findings and articles fully resolved for this chunk."""

    findings: list[ChunkCheckResult]
    resolved_articles: frozenset[str]


LAW_QUOTES = {
    "91": "Нормальная продолжительность рабочего времени не может превышать 40 часов в неделю.",
    "115": "Ежегодный основной оплачиваемый отпуск предоставляется работникам продолжительностью 28 календарных дней.",
    "136": "Заработная плата выплачивается не реже чем каждые полмесяца.",
    "70": "Срок испытания не может превышать трех месяцев, а для руководителей организаций и их заместителей, главных бухгалтеров и их заместителей, руководителей филиалов, представительств или иных обособленных структурных подразделений организаций - шести месяцев, если иное не установлено федеральным законом.",
    "100": "Режим рабочего времени должен предусматривать продолжительность рабочей недели",
    "108": (
        "В течение рабочего дня (смены) работнику должен быть предоставлен перерыв "
        "для отдыха и питания продолжительностью не более двух часов и не менее 30 минут, "
        "который в рабочее время не включается."
    ),
}

REQUIRED_TERM_QUOTES = {
    "workplace": (
        "57",
        "Обязательными для включения в трудовой договор являются следующие условия: место работы",
    ),
    "job_function": (
        "57",
        "трудовая функция (работа по должности в соответствии со штатным расписанием, профессии, специальности с указанием квалификации; конкретный вид поручаемой работнику работы)",
    ),
    "salary": (
        "57",
        "условия оплаты труда (в том числе размер тарифной ставки или оклада (должностного оклада) работника, доплаты, надбавки и поощрительные выплаты)",
    ),
    "schedule": ("100", LAW_QUOTES["100"]),
}

NUMBER_WORDS = {
    "один": 1,
    "одного": 1,
    "одна": 1,
    "два": 2,
    "двух": 2,
    "две": 2,
    "три": 3,
    "трех": 3,
    "трёх": 3,
    "четыре": 4,
    "четырех": 4,
    "четырёх": 4,
    "пять": 5,
    "пяти": 5,
    "шесть": 6,
    "шести": 6,
    "семь": 7,
    "семи": 7,
    "восемь": 8,
    "восьми": 8,
    "девять": 9,
    "девяти": 9,
    "десять": 10,
    "десяти": 10,
    "одиннадцать": 11,
    "одиннадцати": 11,
    "двенадцать": 12,
    "двенадцати": 12,
}

SMALL_NUM_TOKEN = (
    r"(?:\d{1,2}|один|одного|одна|два|двух|две|три|трех|трёх|"
    r"четыре|четырех|четырёх|пять|пяти|шесть|шести|семь|семи|"
    r"восемь|восьми|девять|девяти|десять|десяти|одиннадцать|одиннадцати|двенадцать|двенадцати)"
)

CLAUSE_ID_PATTERN = re.compile(r"^\s*\d+(?:\.\d+)+[.)]?\s*")
HOURS_PATTERN = re.compile(
    r"(?<![\d,.])(?P<value>\d{1,3})\s*(?:-|\s)?час\w*\s+(?:рабоч\w+\s+)?недел\w*|"
    r"(?<![\d,.])(?P<value_alt>\d{1,3})\s+час\w*\s+(?:в|за(?:\s+календарн\w+)?)\s+недел\w*|"
    r"(?:рабоч\w*\s+недел\w*|продолжительност\w*\s+недели|недельн\w*\s+норм\w*)"
    r"[^.\n]{0,40}?(?P<week>\d{1,3})\s+час\w*"
)
COMPOUND_WEEKDAYS_PATTERN = re.compile(
    rf"(?:с\s+понедельника\s+по\s+пятницу[^.\n]{{0,40}}?\sпо\s+(?P<weekday_h>{SMALL_NUM_TOKEN})\s+час\w*"
    rf"(?:[^.\n]{{0,40}}?\sв\s+субботу\s*(?:-|—)?\s*(?P<sat_h>{SMALL_NUM_TOKEN})\s+час\w*)?)",
    re.IGNORECASE,
)
COMPOUND_DAYS_BY_HOURS_PATTERN = re.compile(
    rf"(?P<days>{SMALL_NUM_TOKEN})\s+(?:рабоч\w*\s+)?дн\w*(?:\s+в\s+неделю)?\s+по\s+(?P<hours>{SMALL_NUM_TOKEN})\s+час\w*",
    re.IGNORECASE,
)

LEAVE_DAYS = r"(?<![\d,.])\d{1,3}\s+(?:календарн\w*\s+)?(?:день|дня|дней|дн\w*)"
LEAVE_PATTERN = re.compile(
    rf"(?:ежегод\w*\s+(?:основн\w*\s+)?|основн\w*\s+)оплачиваем\w*\s+отпуск[^.\n]{{0,60}}?(?P<after>{LEAVE_DAYS})|"
    rf"(?P<before>{LEAVE_DAYS})[^.\n]{{0,40}}?(?:ежегод\w*\s+)?(?:основн\w*\s+)?оплачиваем\w*\s+отпуск",
)
NON_FIXED_LEAVE = re.compile(
    r"дополнительн\w*[^.\n]{0,40}\bотпуск|\bчаст\w*\s+отпуск|"
    r"не\s+менее|\bесли\b|\bлибо\b|\bили\b|\d+\s*[–—-]\s*\d+"
)

PAY_CONTEXT_PATTERN = re.compile(
    r"заработн\w*\s+плат|оплат\w*\s+труд|вознагражден|расч[её]т\w*\s+с\s+работник|выплат",
    re.IGNORECASE,
)
MONTHLY_PAY_PATTERN = re.compile(
    r"(?:(?:один|1)\s+раз\s+в\s+месяц"
    r"|(?<!два\s)(?<!2\s)раз\s+в\s+месяц"
    r"|одним\s+платежом"
    r"|каждые\s+(?:30|тридцать)\s+(?:календарн\w*\s+)?дн"
    r"|в\s+последний\s+(?:рабочий\s+)?день\s+каждого\s+месяца"
    r"|за\s+(?:полностью\s+)?отработанный\s+месяц\s+перечисляется\s+"
    r"(?:не\s+позднее\s+)?(?:\d+|одного|десятого|последнего)\s+числа\s+следующего\s+месяца)",
    re.IGNORECASE | re.DOTALL,
)

PROBATION_PATTERN = re.compile(
    rf"(?:испыт\w*|адаптац\w*|оценк\w*\s+пригодност\w*)[^\d.\n]{{0,60}}?"
    rf"(?P<value>{SMALL_NUM_TOKEN})\s+месяц\w*",
    re.IGNORECASE,
)
PROBATION_DAYS_PATTERN = re.compile(
    r"(?:испыт\w*|адаптац\w*|оценк\w*\s+пригодност\w*)[^.\n]{0,80}?"
    r"(?P<days>\d{2,3})\s+(?:календарн\w*\s+)?(?:дн\w*|день)\b",
    re.IGNORECASE,
)

EMPLOYEE_POSITION_PATTERN = re.compile(
    r"(?:"
    r"принимает(?:ся)?\s+(?:работника\s+)?(?:в\s+[^.\n]{1,60}?\s+)?на\s+должность\s+(?P<position>[^.\n]{1,120})"
    r"|принимается\s+(?:[а-яё-]{3,40}(?:ым|им|ой|ей)\s+)?(?P<position_alt>[а-яё-]{3,40}(?:ом|ем)\b[^.\n]{0,80})"
    r"|поручает\s+работнику\s+трудовую\s+функцию\s+(?P<position_fn>[^.\n]{1,120})"
    r"|поручается\s+работа\s+(?P<position_work>[^.\n]{1,120})"
    r"|предоставляет\s+работнику\s+работу\s+(?P<position_job>[^.\n]{1,120})"
    r")",
    re.IGNORECASE,
)
LEADERSHIP_POSITION_PATTERN = re.compile(
    r"руководител|директор|заместител|главн\w*\s+бухгалтер",
    re.IGNORECASE,
)
WORKPLACE_CONTEXT_PATTERN = re.compile(
    r"мест\w+\s+(?:работы|выполнения\s+работы|исполнения\s+обязанностей)"
    r"|рабочее\s+место\s+(?:расположено|находится)"
    r"|обязанности\s+исполняются\s+в\s+офисе"
    r"|постоянное\s+место\s+работы"
    r"|дистанционно\s+по\s+адресу"
    r"|в\s+любой\s+из\s+своих\s+офисов"
    r"|за\s+любым\s+помещением",
    re.IGNORECASE,
)
WORKPLACE_VAGUE_PATTERN = re.compile(
    r"(?:"
    r"место\s+(?:работы|выполнения\s+работы).*?"
    r"(?:не\s+указывается|определяется\s+работодателем|по\s+мере\s+необходимости)"
    r"|в\s+любой\s+из\s+своих\s+офисов"
    r"|за\s+любым\s+помещением"
    r"|работодател\w*\s+вправе\s+(?:направлять|закрепить)[^.\n]{0,80}?без\s+согласия"
    r")",
    re.IGNORECASE | re.DOTALL,
)
WORKPLACE_LOCATION_PATTERN = re.compile(
    r"(?:\bг\.|город\w*|улиц\w*|ул\.|проспект|пр-т|адрес\w*\s*[: ]|\[ADDRESS\])",
    re.IGNORECASE,
)
JOB_FUNCTION_VAGUE_PATTERN = re.compile(
    r"любые\s+(?:устные\s+)?поручения"
    r"|конкретн\w*\s+вид.*?не\s+определяется"
    r"|не\s+относящиеся\s+к\s+его\s+специальности"
    r"|по\s+усмотрению\s+руководителя",
    re.IGNORECASE | re.DOTALL,
)
SALARY_CONTEXT_PATTERN = re.compile(
    r"заработн\w*\s+плат\w*|оплат\w*\s+труд\w*|оклад\w*|вознагражден\w*",
    re.IGNORECASE,
)
SALARY_AMOUNT_PATTERN = re.compile(r"\b\d[\d\s]{0,12}\s*(?:рубл\w*|₽)", re.IGNORECASE)
BASE_SALARY_PATTERN = re.compile(
    r"оклад\w*|тарифн\w*\s+ставк\w*|фиксированн\w*\s+част|вознагражден\w*", re.I
)
SALARY_VAGUE_PATTERN = re.compile(
    r"конкретн\w*\s+размер\w*.*?не\s+устанавливается|"
    r"размер.*?(?:определяет\w*.*?работодател\w*|работодател\w*.*?определяет\w*)|"
    r"работодател\w*.*?определяет\w*.*?размер|"
    r"по\s+своему\s+усмотрению|"
    r"штатн\w*\s+расписан\w*.*?не\s+устанавливается|"
    r"определяется\s+по\s+[^.\n]{0,50}?грейд\w*|"
    r"сумма\s+грейда[^.\n]{0,40}?не\s+приводится",
    re.IGNORECASE | re.DOTALL,
)
SCHEDULE_CONTEXT_PATTERN = re.compile(
    r"режим\w*\s+работ\w*|рабоч\w*\s+(?:день|дни|недел\w*)|"
    r"врем\w*\s+работ\w*|график\w*|правил\w*\s+внутренн\w*\s+трудов\w*\s+распорядк\w*|"
    r"пятидневн\w*\s+режим|с\s+\d{1,2}[:.]\d{2}\s+до\s+\d{1,2}[:.]\d{2}",
    re.IGNORECASE,
)
SCHEDULE_VAGUE_PATTERN = re.compile(
    r"работодател\w*\s+самостоятельно\s+определяет.*?"
    r"начал\w*\s+и\s+окончан\w*\s+рабоч\w*\s+дн|"
    r"изменит\w*\s+график.*?без\s+уведомления|"
    r"конкретное\s+время[^.\n]{0,50}?определяет\s+руководитель|"
    r"устанавливается\s+приказами\s+работодателя|"
    r"индивидуальн\w*\s+режим[^.;]*[.;]?[^.]*?(?:не\s+установлен\w*|сообща\w*\s+устно)",
    re.IGNORECASE | re.DOTALL,
)


RULE_RECOMMENDATIONS = {
    "weekly_hours_over_40": "Установить продолжительность рабочего времени не более 40 часов в неделю.",
    "annual_paid_leave_under_28_days": (
        "Указать продолжительность ежегодного основного оплачиваемого отпуска "
        "не менее 28 календарных дней."
    ),
    "meal_break_outside_limits": (
        "Установить перерыв для отдыха и питания продолжительностью от 30 минут до двух часов."
    ),
    "salary_once_per_month": (
        "Указать не менее двух дат выплаты заработной платы в месяц с интервалом "
        "не более полумесяца (например, 25-го числа текущего и 10-го числа следующего месяца)."
    ),
    "probation_over_3_months": (
        "Сократить срок испытания до трёх месяцев либо указать, что должность относится "
        "к категориям, для которых допускается срок до шести месяцев."
    ),
    "probation_over_92_days": (
        "Сократить срок испытания до трёх месяцев либо указать, что должность относится "
        "к категориям, для которых допускается срок до шести месяцев."
    ),
    "missing_or_vague_workplace": (
        "Указать место работы: наименование работодателя или обособленного подразделения "
        "и его местонахождение."
    ),
    "missing_or_vague_job_function": (
        "Указать трудовую функцию: должность по штатному расписанию с указанием "
        "квалификации или конкретный вид поручаемой работы."
    ),
    "missing_or_vague_salary_amount": (
        "Указать конкретный размер тарифной ставки или оклада, а также доплаты, "
        "надбавки и поощрительные выплаты."
    ),
    "missing_or_unilateral_work_schedule": (
        "Указать режим рабочего времени и времени отдыха либо сослаться на правила "
        "внутреннего трудового распорядка; изменение графика — с уведомлением работника."
    ),
}


def _normalized_contains(container: str, quote: str) -> bool:
    normalized_container = " ".join(container.lower().split())
    normalized_quote = " ".join(quote.lower().split())
    return normalized_quote in normalized_container


def _regulation_for_quote(
    knowledge_base: ArticleLookup,
    article: str,
    law_quote: str,
) -> RegulationChunk | None:
    for regulation in knowledge_base.find_by_article(article):
        if _normalized_contains(regulation.text, law_quote):
            return regulation
    return None


def _is_section_heading_line(line: str) -> bool:
    stripped = line.strip()
    if not stripped or CLAUSE_ID_PATTERN.match(stripped):
        return False
    if SECTION_PATTERN.match(stripped):
        return True
    return bool(
        NUMBERED_SECTION_PATTERN.match(stripped)
        and len(stripped) <= 120
        and not stripped.endswith((".", ";"))
    )


def _clean_chunk_quote(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) > 1 and _is_section_heading_line(lines[0]):
        lines = lines[1:]
    cleaned = [CLAUSE_ID_PATTERN.sub("", line).strip() for line in lines]
    return " ".join(line for line in cleaned if line).strip()


def _sentence_with_match(text: str, pattern: re.Pattern[str]) -> str:
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if pattern.search(sentence.lower()):
            return CLAUSE_ID_PATTERN.sub("", sentence).strip()
    return _clean_chunk_quote(text)


def _finding(
    chunk: ContractChunk,
    knowledge_base: ArticleLookup,
    article: str,
    rule_name: str,
    comment: str,
    pattern: re.Pattern[str] | None = None,
    *,
    quote: str = "",
) -> ChunkCheckResult | None:
    law_quote = LAW_QUOTES[article]
    regulation = _regulation_for_quote(knowledge_base, article, law_quote)
    if regulation is None:
        return None
    return ChunkCheckResult(
        chunk_id=chunk.chunk_id,
        status=CheckStatus.VIOLATION,
        source=regulation.citation,
        contract_quote=(
            quote
            or (
                _sentence_with_match(chunk.text, pattern)
                if pattern
                else _clean_chunk_quote(chunk.text)
            )
        ),
        law_quote=law_quote,
        comment=comment,
        recommendation=RULE_RECOMMENDATIONS.get(rule_name, ""),
        validation_notes=[f"Детерминированное правило: {rule_name}"],
        origin="rule",
        rule_id=rule_name,
        regulation_chunk_id=regulation.chunk_id,
    )


def _number(value: str) -> int:
    normalized = value.strip().lower()
    return int(normalized) if normalized.isdigit() else NUMBER_WORDS[normalized]


def _extract_weekly_hours(text: str) -> tuple[int | None, re.Pattern[str]]:
    direct = HOURS_PATTERN.search(text)
    if direct:
        raw = direct.group("value") or direct.group("value_alt") or direct.group("week")
        return int(raw), HOURS_PATTERN

    weekdays = COMPOUND_WEEKDAYS_PATTERN.search(text)
    if weekdays:
        weekday_h = _number(weekdays.group("weekday_h"))
        sat_h = _number(weekdays.group("sat_h")) if weekdays.group("sat_h") else 0
        return 5 * weekday_h + sat_h, COMPOUND_WEEKDAYS_PATTERN

    days_by_hours = COMPOUND_DAYS_BY_HOURS_PATTERN.search(text)
    if days_by_hours:
        days = _number(days_by_hours.group("days"))
        hours = _number(days_by_hours.group("hours"))
        return days * hours, COMPOUND_DAYS_BY_HOURS_PATTERN

    return None, HOURS_PATTERN


def _extract_position(document_text: str) -> str:
    match = EMPLOYEE_POSITION_PATTERN.search(document_text)
    if not match:
        return ""
    for group in ("position", "position_alt", "position_fn", "position_work", "position_job"):
        value = match.group(group)
        if value:
            return value
    return ""


def _required_term_finding(
    chunk: ContractChunk | None,
    knowledge_base: ArticleLookup,
    term: str,
    rule_name: str,
    comment: str,
    *,
    evidence_quote: str | None = None,
) -> ChunkCheckResult | None:
    article, law_quote = REQUIRED_TERM_QUOTES[term]
    regulation = _regulation_for_quote(knowledge_base, article, law_quote)
    if regulation is None:
        return None
    return ChunkCheckResult(
        chunk_id=chunk.chunk_id if chunk else "document",
        status=CheckStatus.WARNING,
        source=regulation.citation,
        contract_quote=(
            evidence_quote
            if evidence_quote is not None
            else _clean_chunk_quote(chunk.text)
            if chunk
            else ""
        ),
        law_quote=law_quote,
        comment=comment,
        recommendation=RULE_RECOMMENDATIONS.get(rule_name, ""),
        validation_notes=[f"Проверка обязательного условия: {rule_name}"],
        origin="llm_document" if evidence_quote is not None else "rule_required",
        rule_id=rule_name,
        regulation_chunk_id=regulation.chunk_id,
    )


def _first_matching_chunk(
    chunks: list[ContractChunk],
    pattern: re.Pattern[str],
) -> ContractChunk | None:
    return next((chunk for chunk in chunks if pattern.search(chunk.text)), None)


def check_required_terms(
    chunks: list[ContractChunk],
    knowledge_base: ArticleLookup,
    *,
    evidence: list[RequiredTermEvidence] | None = None,
    articles: tuple[str, ...] = ("57", "100"),
) -> list[ChunkCheckResult]:
    """Keep explicit rule findings and require evidence for semantic findings."""
    workplace_chunk = _first_matching_chunk(chunks, WORKPLACE_CONTEXT_PATTERN)
    vague_workplace = _first_matching_chunk(chunks, WORKPLACE_VAGUE_PATTERN)
    has_location = any(
        WORKPLACE_CONTEXT_PATTERN.search(chunk.text)
        and WORKPLACE_LOCATION_PATTERN.search(chunk.text)
        for chunk in chunks
    )
    vague_function_chunk = _first_matching_chunk(chunks, JOB_FUNCTION_VAGUE_PATTERN)
    has_position = any(EMPLOYEE_POSITION_PATTERN.search(chunk.text) for chunk in chunks)
    salary_chunks = [chunk for chunk in chunks if SALARY_CONTEXT_PATTERN.search(chunk.text)]
    vague_salary_chunk = next(
        (chunk for chunk in salary_chunks if SALARY_VAGUE_PATTERN.search(chunk.text)),
        None,
    )
    has_salary_amount = any(SALARY_AMOUNT_PATTERN.search(chunk.text) for chunk in salary_chunks)
    has_base_amount = any(
        BASE_SALARY_PATTERN.search(chunk.text) and SALARY_AMOUNT_PATTERN.search(chunk.text)
        for chunk in salary_chunks
    )
    schedule_chunks = [chunk for chunk in chunks if SCHEDULE_CONTEXT_PATTERN.search(chunk.text)]
    vague_schedule_chunk = next(
        (chunk for chunk in schedule_chunks if SCHEDULE_VAGUE_PATTERN.search(chunk.text)),
        None,
    )
    checks = (
        (
            RequiredTerm.WORKPLACE,
            vague_workplace,
            None,
            workplace_chunk is None,
            has_location,
            "missing_or_vague_workplace",
            "Место работы не указано или оставлено на усмотрение Работодателя. "
            "Это обязательное условие трудового договора.",
        ),
        (
            RequiredTerm.JOB_FUNCTION,
            vague_function_chunk,
            None,
            not has_position,
            has_position,
            "missing_or_vague_job_function",
            "Трудовая функция не определена достаточно конкретно. Нужно указать должность, "
            "профессию, специальность или конкретный вид поручаемой работы.",
        ),
        (
            RequiredTerm.SALARY,
            vague_salary_chunk,
            salary_chunks[0] if salary_chunks else None,
            not has_salary_amount,
            has_base_amount,
            "missing_or_vague_salary_amount",
            "В договоре не указан конкретный размер тарифной ставки или оклада. "
            "Ссылки только на штатное расписание или будущее решение Работодателя недостаточно.",
        ),
        (
            RequiredTerm.SCHEDULE,
            vague_schedule_chunk,
            None,
            not schedule_chunks,
            False,
            "missing_or_unilateral_work_schedule",
            "Режим работы не определён или может односторонне изменяться Работодателем. "
            "Нужно уточнить график или применимые правила внутреннего трудового распорядка.",
        ),
    )
    counts = Counter(item.term for item in evidence or [])
    observations = {item.term: item for item in evidence or [] if counts[item.term] == 1}
    chunks_by_id = {chunk.chunk_id: chunk for chunk in chunks}
    findings: list[ChunkCheckResult] = []
    for term, explicit, fallback, missing, present, rule_name, comment in checks:
        if REQUIRED_TERM_QUOTES[term][0] not in articles:
            continue
        quote: str | None = None
        anchor = explicit
        if explicit is None and evidence is None:
            if not missing:
                continue
            anchor = fallback
        elif explicit is None:
            observation = observations.get(term)
            if observation is None or observation.state != RequiredTermState.ABSENT or present:
                continue
            quote = observation.quote.strip()
            anchor = chunks_by_id.get(observation.chunk_id)
            if quote:
                if anchor is None or not re.search(r"[а-яё]{3,}", quote, re.I):
                    continue
                if not _normalized_contains(anchor.text, quote):
                    continue
            elif not missing or term == RequiredTerm.SCHEDULE:
                continue
            elif observation.chunk_id in {"", "document"}:
                anchor = fallback
            elif anchor is None:
                continue
            if term == RequiredTerm.SCHEDULE and (
                anchor is None
                or not re.search(r"индивидуальн|отлича\w*\s+от\s+общ", anchor.text, re.I)
            ):
                continue
        finding = _required_term_finding(
            anchor, knowledge_base, term, rule_name, comment, evidence_quote=quote
        )
        if finding:
            findings.append(finding)

    return findings


def check_hard_constraints(
    chunk: ContractChunk,
    document_text: str,
    knowledge_base: ArticleLookup,
) -> list[ChunkCheckResult]:
    """Return deterministic violations (backward-compatible public helper)."""
    return evaluate_hard_constraints(chunk, document_text, knowledge_base).findings


def evaluate_hard_constraints(
    chunk: ContractChunk,
    document_text: str,
    knowledge_base: ArticleLookup,
    *,
    schedule: ScheduleFacts | None = None,
) -> HardConstraintEvaluation:
    """Check exact limits and record articles that no longer need an LLM pass."""
    text = chunk.text.lower()
    findings: list[ChunkCheckResult] = []
    resolved_articles: set[str] = set()

    has_bank_clause = bool(re.search(r"банк|кредитн\w*\s+организац", text))
    has_special_category = bool(
        re.search(
            r"несовершеннолет|не\s+достигш|\b1[4567]\s*лет|инвалид|срочн\w*\s+трудов\w*\s+договор|на\s+срок\s+до",
            f"{document_text}\n{text}",
            re.IGNORECASE,
        )
    )

    if PAY_CONTEXT_PATTERN.search(text) and MONTHLY_PAY_PATTERN.search(text):
        if not has_bank_clause:
            resolved_articles.add("136")
        finding = _finding(
            chunk,
            knowledge_base,
            article="136",
            rule_name="salary_once_per_month",
            comment=(
                "Договор устанавливает выплату заработной платы один раз в месяц, "
                "хотя она должна выплачиваться не реже чем каждые полмесяца."
            ),
            pattern=MONTHLY_PAY_PATTERN,
        )
        if finding:
            findings.append(finding)

    hours, hours_pattern = (
        _extract_weekly_hours(text)
        if not NON_WEEKLY_SCHEDULE.search(document_text)
        else (None, HOURS_PATTERN)
    )
    if hours is not None:
        if hours > 40 or not has_special_category:
            resolved_articles.add("91")
        if hours > 40:
            finding = _finding(
                chunk,
                knowledge_base,
                article="91",
                rule_name="weekly_hours_over_40",
                comment=(
                    f"Договор устанавливает {hours} часов работы в неделю, "
                    "что превышает нормальную продолжительность 40 часов."
                ),
                pattern=hours_pattern,
            )
            if finding:
                findings.append(finding)

    leave_match = LEAVE_PATTERN.search(text)
    leave_quote = _sentence_with_match(chunk.text, LEAVE_PATTERN) if leave_match else ""
    if leave_match and not NON_FIXED_LEAVE.search(leave_quote.lower()):
        days = int((leave_match["after"] or leave_match["before"]).split()[0])
        if days < 28 or not has_special_category:
            resolved_articles.add("115")
        if days < 28:
            finding = _finding(
                chunk,
                knowledge_base,
                article="115",
                rule_name="annual_paid_leave_under_28_days",
                comment=(
                    f"Договор устанавливает ежегодный основной оплачиваемый отпуск "
                    f"продолжительностью {days} календарных дней вместо минимум 28 дней."
                ),
                pattern=LEAVE_PATTERN,
            )
            if finding:
                findings.append(finding)

    if schedule is not None:
        weekly = schedule.weekly_work
        if weekly and chunk.chunk_id in schedule.work_chunks:
            if weekly.minutes > 40 * 60 or not has_special_category:
                resolved_articles.add("91")
            already_found_91 = any(f.rule_id == "weekly_hours_over_40" for f in findings)
            explicit_excess = any(
                int(match["value"] or match["value_alt"] or match["week"]) > 40
                for match in HOURS_PATTERN.finditer(document_text.lower())
            )
            if (
                not already_found_91
                and weekly.chunk.chunk_id == chunk.chunk_id
                and weekly.minutes > 40 * 60
                and not explicit_excess
            ):
                hours_val, minutes = divmod(weekly.minutes, 60)
                duration = f"{hours_val} ч {minutes} мин" if minutes else f"{hours_val} ч"
                finding = _finding(
                    chunk,
                    knowledge_base,
                    "91",
                    "weekly_hours_over_40",
                    f"По указанному графику рабочая неделя составляет {duration} "
                    "за вычетом перерывов. Нормальная продолжительность не превышает 40 часов.",
                    quote=weekly.quote,
                )
                if finding:
                    findings.append(finding)

        meal_break = schedule.meal_break
        if meal_break and chunk.chunk_id in schedule.break_chunks:
            if schedule.shortest_shift is not None and schedule.shortest_shift > 4 * 60:
                resolved_articles.add("108")
                if (
                    meal_break.chunk.chunk_id == chunk.chunk_id
                    and not 30 <= meal_break.minutes <= 120
                ):
                    finding = _finding(
                        chunk,
                        knowledge_base,
                        "108",
                        "meal_break_outside_limits",
                        f"Указанная длительность перерыва составляет {meal_break.minutes} мин "
                        "при смене дольше четырёх часов. Допустимый диапазон — от 30 до 120 мин.",
                        quote=meal_break.quote,
                    )
                    if finding:
                        findings.append(finding)

    probation_match = PROBATION_PATTERN.search(text)
    probation_days = PROBATION_DAYS_PATTERN.search(text)
    if probation_match or probation_days:
        position = _extract_position(document_text)
        leadership_exception = bool(LEADERSHIP_POSITION_PATTERN.search(position))
        max_months = 6 if leadership_exception else 3
        max_days = 183 if leadership_exception else 92
        if not has_special_category:
            resolved_articles.add("70")
        if probation_match:
            months = _number(probation_match.group("value"))
            if months > max_months:
                resolved_articles.add("70")
                finding = _finding(
                    chunk,
                    knowledge_base,
                    article="70",
                    rule_name="probation_over_3_months",
                    comment=(
                        f"Для указанной должности установлен испытательный срок {months} месяцев, "
                        f"хотя предельный срок составляет {max_months} месяца(ев)."
                    ),
                    pattern=PROBATION_PATTERN,
                )
                if finding:
                    findings.append(finding)
        elif probation_days:
            days = int(probation_days.group("days"))
            if days > max_days:
                resolved_articles.add("70")
                finding = _finding(
                    chunk,
                    knowledge_base,
                    article="70",
                    rule_name="probation_over_92_days",
                    comment=(
                        f"Для указанной должности установлен испытательный срок {days} дней, "
                        "что превышает предельный установленный законом срок."
                    ),
                    pattern=PROBATION_DAYS_PATTERN,
                )
                if finding:
                    findings.append(finding)

    return HardConstraintEvaluation(
        findings=findings,
        resolved_articles=frozenset(resolved_articles),
    )
