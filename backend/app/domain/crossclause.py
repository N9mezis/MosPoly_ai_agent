"""Межпунктовый анализ: факты со ссылками на блоки и детерминированные сверки.

Из каждого предложения извлекаются факты: сроки (число, единица, событие отсчёта),
суммы и ставки (с предметом и основанием), права и запреты, ссылки на пункты.
Затем факты сравниваются между пунктами (и приложениями):

- сроки — только одного предмета, от одного события и в одном виде единиц:
  годы и месяцы переводятся друг в друга, недели — в календарные дни, а рабочие,
  календарные, банковские и «просто дни» между собой не сравниваются;
- суммы и ставки — только одного предмета, одного основания и одной валюты/базы;
- «вправе X» и «не вправе X» — для одной стороны, действия и объекта, если ни одно
  из положений не содержит оговорок («без согласия», «за исключением», «если» …);
- ссылки «в соответствии с пунктом N.N» — на существующий пункт.

Каждое противоречие содержит цитаты всех связанных пунктов.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from .models import CheckStatus, ChunkCheckResult, ContractChunk, RelatedQuote, TextBlock

SENTENCE = re.compile(r"(?<=[.!?;])\s+")
CLAUSE_NUMBER = re.compile(r"^\s*(?P<id>\d+(?:\.\d+)+)[.)]?\s+")
NUMBER_WORDS = {
    "один": 1, "одного": 1, "одна": 1, "одну": 1, "два": 2, "двух": 2, "две": 2,
    "три": 3, "трех": 3, "трёх": 3, "четыре": 4, "четырех": 4, "пять": 5, "пяти": 5,
    "шесть": 6, "шести": 6, "семь": 7, "семи": 7, "десять": 10, "десяти": 10,
    "пятнадцать": 15, "пятнадцати": 15, "тридцать": 30, "тридцати": 30,
}  # fmt: skip
NUMBER = r"(?P<num>\d+(?:[.,]\d+)?|" + "|".join(NUMBER_WORDS) + r")"
PAREN = r"(?:\s*\([^)]{1,30}\))?"

DURATION = re.compile(
    NUMBER + PAREN + r"\s+(?P<qual>рабоч\w+\s+|календарн\w+\s+|банковск\w+\s+)?"
    r"(?P<unit>дн(?:я|ей|ь)\b|день\b|недел\w*|месяц\w*|год(?:а|у)?\b|лет\b)",
    re.IGNORECASE,
)
AMOUNT = re.compile(
    r"(?P<num>\d{1,3}(?:[\s ]\d{3})+|\d+)(?:[.,](?P<frac>\d{1,2}))?" + PAREN
    + r"\s*(?P<cur>руб\w*|₽|долл\w*|USD|евро|EUR)",
    re.IGNORECASE,
)  # fmt: skip
RATE = re.compile(
    r"(?P<num>\d+(?:[.,]\d+)?)\s*(?:%|процент\w*)"
    r"(?P<tail>[^.;]{0,80}?(?:за\s+каждый\s+(?:день|календарный\s+день|месяц)|в\s+день|"
    r"в\s+месяц|годовых))?",
    re.IGNORECASE,
)

TOPICS = (
    ("срок конфиденциальности", re.compile(r"конфиденциальн|неразглаш|не\s+разглаш|тайн", re.I)),
    ("возврат или уничтожение носителей", re.compile(r"возвра\w*|уничтож\w*", re.I)),
    ("срок уведомления", re.compile(r"уведом\w*|извещ\w*|сообщ\w*", re.I)),
    ("срок оплаты", re.compile(r"оплат\w*|выплат\w*|перечисл\w*", re.I)),
    ("срок действия документа", re.compile(r"срок\w*\s+действия|вступа\w*\s+в\s+силу", re.I)),
    ("испытательный срок", re.compile(r"испытани\w*|испытательн\w*", re.I)),
    ("отпуск", re.compile(r"отпуск\w*", re.I)),
)
AMOUNT_TOPICS = (
    ("штраф или неустойка", re.compile(r"штраф\w*|неустойк\w*|пен[ия]\w*", re.I)),
    ("оплата труда", re.compile(r"оклад\w*|заработн\w*\s+плат\w*", re.I)),
    ("цена", re.compile(r"стоимост\w*|цен[аеуы]\b|вознагражден\w*", re.I)),
    ("компенсация", re.compile(r"компенсац\w*|возмещ\w*", re.I)),
)
EVENTS = (
    ("подписание", re.compile(r"(?:с|со)\s+(?:момента|даты|дня)\s+(?:его\s+)?(?:подписания|заключения)", re.I)),
    (
        "прекращение",
        re.compile(
            r"(?:после|с\s+(?:момента|даты|дня))\s+(?:его\s+)?(?:прекращения|расторжения|"
            r"истечения\s+срока|окончания\s+срока)",
            re.I,
        ),
    ),
    (
        "получение информации",
        re.compile(r"(?:с|со)\s+(?:момента|даты|дня)\s+(?:получения(?!\s+(?:требования|запроса))|раскрытия|передачи)", re.I),
    ),
    ("требование", re.compile(r"(?:с|со)\s+(?:момента|даты|дня)\s+(?:получения\s+)?(?:требования|запроса)|по\s+(?:первому\s+)?требованию", re.I)),
    ("выявление нарушения", re.compile(r"(?:с|со)\s+(?:момента|даты|дня)\s+(?:обнаружения|выявления|нарушения)", re.I)),
)  # fmt: skip
QUALIFIER = re.compile(
    r"\bза\s+(?:каждый\s+(?:случай|факт)\s+)?(?P<q>разглашени|нарушени|невозврат|просрочк|"
    r"неуведомлени|использовани)\w*",
    re.IGNORECASE,
)
CONDITIONAL = re.compile(
    r"\bбез\s+(?:\S+\s+){0,2}согласи\w*|\bза\s+исключением\b|\bкроме\b|\bесли\b|"
    r"\bпри\s+условии\b|\bв\s+случа\w*|\bс\s+(?:\S+\s+){0,2}согласи\w*",
    re.IGNORECASE,
)
RIGHT = re.compile(
    r"(?P<subj>[А-ЯЁ][а-яё-]+(?:\s+[а-яё]+)?)\s+(?P<neg>не\s+)?вправе\s+(?P<act>[а-яё]+)\s+"
    r"(?P<obj>[а-яё]+)"
)
FORBIDDEN = re.compile(r"\bзапреща\w*\s+(?P<act>[а-яё]+)\s+(?P<obj>[а-яё]+)", re.IGNORECASE)
CLAUSE_REF = re.compile(
    r"(?:пункт\w*|п\.)\s*(?P<id>\d+(?:\.\d+)+)(?P<tail>[^.;]{0,25})", re.IGNORECASE
)
EXTERNAL_REF = re.compile(r"^\s*(?:,\s*)?(?:стать|ст\.|закон|кодекс|ГК|ТК|приложени)", re.I)


@dataclass(frozen=True, slots=True)
class Fact:
    kind: str  # duration, amount, rate, permission, reference
    key: tuple  # что сравнивается: факты с одинаковым ключом сопоставимы
    value: float | str
    display: str
    block_id: str
    chunk_id: str
    quote: str


def _number(raw: str) -> float:
    raw = raw.strip().lower()
    if raw in NUMBER_WORDS:
        return float(NUMBER_WORDS[raw])
    return float(re.sub(r"[\s ]", "", raw).replace(",", "."))


def _stem(word: str, size: int = 5) -> str:
    return word.lower()[:size]


def _unit(match: re.Match[str]) -> tuple[str, float, str] | None:
    """(вид единиц, множитель, подпись). Разные виды дней не приводятся друг к другу."""
    unit, qual = match.group("unit").lower(), (match.group("qual") or "").lower()
    if unit.startswith(("год", "лет")):
        return "months", 12.0, "мес."
    if unit.startswith("месяц"):
        return "months", 1.0, "мес."
    if unit.startswith("недел"):
        return "calendar_days", 7.0, "календ. дн."
    if qual.startswith("рабоч"):
        return "working_days", 1.0, "раб. дн."
    if qual.startswith("календарн"):
        return "calendar_days", 1.0, "календ. дн."
    if qual.startswith("банковск"):
        return "banking_days", 1.0, "банк. дн."
    return "days", 1.0, "дн. (вид не указан)"


def _single(patterns, text: str) -> str | None:
    found = [name for name, pattern in patterns if pattern.search(text)]
    return found[0] if len(found) == 1 else None


def _event(text: str) -> str:
    found = [name for name, pattern in EVENTS if pattern.search(text)]
    if len(found) > 1:
        return "несколько событий"
    return found[0] if found else "не указано"


def _qualifier(text: str) -> str:
    match = QUALIFIER.search(text)
    return _stem(match.group("q"), 6) if match else ""


def _sentence_facts(sentence: str, block_id: str, chunk_id: str) -> list[Fact]:
    facts: list[Fact] = []
    quote = sentence.strip()

    topic = _single(TOPICS, sentence)
    durations = list(DURATION.finditer(sentence))
    if topic and len(durations) == 1:
        match = durations[0]
        unit = _unit(match)
        if unit is not None:
            kind, factor, label = unit
            value = _number(match.group("num")) * factor
            facts.append(
                Fact(
                    "duration",
                    (topic, _event(sentence), kind),
                    value,
                    f"{value:g} {label}",
                    block_id,
                    chunk_id,
                    quote,
                )
            )

    amount_topic = _single(AMOUNT_TOPICS, sentence)
    amounts = list(AMOUNT.finditer(sentence))
    if amount_topic and len(amounts) == 1:
        match = amounts[0]
        value = _number(match.group("num")) + (
            float(f"0.{match.group('frac')}") if match.group("frac") else 0.0
        )
        currency = _stem(match.group("cur"), 3).replace("₽", "руб")
        facts.append(
            Fact(
                "amount",
                (amount_topic, _qualifier(sentence), currency),
                value,
                f"{value:,.2f} {match.group('cur')}".replace(",", " "),
                block_id,
                chunk_id,
                quote,
            )
        )
    rates = [m for m in RATE.finditer(sentence) if m.group("tail")]
    if amount_topic and len(rates) == 1:
        match = rates[0]
        period = (
            "день"
            if "день" in match.group("tail").lower()
            else ("месяц" if "месяц" in match.group("tail").lower() else "год")
        )
        value = _number(match.group("num"))
        facts.append(
            Fact(
                "rate",
                (amount_topic, _qualifier(sentence), period),
                value,
                f"{value:g}% за {period}",
                block_id,
                chunk_id,
                quote,
            )
        )

    if not CONDITIONAL.search(sentence):
        for match in RIGHT.finditer(sentence):
            facts.append(
                Fact(
                    "permission",
                    (
                        _stem(match.group("subj")),
                        _stem(match.group("act"), 6),
                        _stem(match.group("obj")),
                    ),
                    "запрещено" if match.group("neg") else "разрешено",
                    ("не вправе " if match.group("neg") else "вправе ")
                    + f"{match.group('act')} {match.group('obj')}",
                    block_id,
                    chunk_id,
                    quote,
                )
            )
        for match in FORBIDDEN.finditer(sentence):
            facts.append(
                Fact(
                    "permission",
                    ("*", _stem(match.group("act"), 6), _stem(match.group("obj"))),
                    "запрещено",
                    f"запрещается {match.group('act')} {match.group('obj')}",
                    block_id,
                    chunk_id,
                    quote,
                )
            )

    for match in CLAUSE_REF.finditer(sentence):
        if EXTERNAL_REF.match(match.group("tail")):
            continue
        facts.append(
            Fact("reference", ("пункт", match.group("id")), match.group("id"),
                 f"п. {match.group('id')}", block_id, chunk_id, quote)
        )  # fmt: skip
    return facts


def extract_facts(blocks: list[TextBlock], chunks: list[ContractChunk]) -> list[Fact]:
    chunk_of = {block_id: chunk.chunk_id for chunk in chunks for block_id in chunk.block_ids}
    facts: list[Fact] = []
    for block in blocks:
        chunk_id = chunk_of.get(block.block_id)
        if chunk_id is None:
            continue
        text = CLAUSE_NUMBER.sub("", block.text)
        for sentence in SENTENCE.split(text):
            if sentence.strip():
                facts.extend(_sentence_facts(sentence, block.block_id, chunk_id))
    return facts


def _related(facts: list[Fact]) -> list[RelatedQuote]:
    seen: set[tuple[str, str]] = set()
    related: list[RelatedQuote] = []
    for fact in facts:
        if (fact.block_id, fact.quote) in seen:
            continue
        seen.add((fact.block_id, fact.quote))
        related.append(
            RelatedQuote(chunk_id=fact.chunk_id, block_id=fact.block_id, quote=fact.quote)
        )
    return related


def _contradiction(rule_id: str, facts: list[Fact], comment: str, recommendation: str):
    related = _related(facts)
    return ChunkCheckResult(
        chunk_id=facts[0].chunk_id,
        status=CheckStatus.WARNING,
        contract_quote=related[0].quote,
        comment=comment,
        recommendation=recommendation,
        validation_notes=[f"Межпунктовая сверка: {rule_id}"],
        origin="rule",
        rule_id=rule_id,
        related_quotes=related,
    )


def _places(facts: list[Fact]) -> str:
    parts: list[str] = []
    for fact in facts:
        part = f"п. {fact.chunk_id} — {fact.display}"
        if part not in parts:
            parts.append(part)
    return "; ".join(parts)


def find_contradictions(
    blocks: list[TextBlock], chunks: list[ContractChunk]
) -> list[ChunkCheckResult]:
    facts = extract_facts(blocks, chunks)
    results: list[ChunkCheckResult] = []

    groups: dict[tuple, list[Fact]] = defaultdict(list)
    for fact in facts:
        if fact.kind in {"duration", "amount", "rate"}:
            groups[(fact.kind, *fact.key)].append(fact)
    # Запрет без указания стороны («запрещается …») относится к каждой стороне.
    permissions: dict[tuple, dict[str, list[Fact]]] = defaultdict(lambda: defaultdict(list))
    for fact in facts:
        if fact.kind == "permission":
            subject, *action = fact.key
            permissions[tuple(action)][subject].append(fact)
    for action, by_subject in permissions.items():
        general = by_subject.pop("*", [])
        for subject, items in by_subject.items() or [("*", [])]:
            groups[("permission", subject, *action)] = items + general
    for (kind, *key), items in groups.items():
        if len({item.chunk_id for item in items}) < 2 or len({item.value for item in items}) < 2:
            continue
        if kind == "duration":
            topic, event = key[0], key[1]
            if event == "несколько событий":
                continue
            results.append(
                _contradiction(
                    "cross_clause_duration",
                    items,
                    f"Пункты по-разному устанавливают {topic} (отсчёт: {event}): {_places(items)}.",
                    "Привести сроки к одному значению или явно указать, к каким случаям "
                    "относится каждый из них.",
                )
            )
        elif kind in {"amount", "rate"}:
            topic = key[0]
            results.append(
                _contradiction(
                    f"cross_clause_{kind}",
                    items,
                    f"Пункты по-разному определяют {topic}: {_places(items)}.",
                    "Оставить одно значение или указать, за какое нарушение применяется каждое.",
                )
            )
        else:
            results.append(
                _contradiction(
                    "cross_clause_permission",
                    items,
                    f"Одно и то же действие в одних пунктах разрешено, в других запрещено: "
                    f"{_places(items)}.",
                    "Согласовать положения: указать исключения из запрета или убрать "
                    "противоречащее право.",
                )
            )

    main_clauses = {
        match.group("id")
        for block in blocks
        if block.annex is None and (match := CLAUSE_NUMBER.match(block.text))
    }
    if len(main_clauses) >= 3:
        annex_chunks = {c.chunk_id for c in chunks if c.chunk_id.startswith("прил")}
        for fact in facts:
            if (
                fact.kind == "reference"
                and fact.chunk_id not in annex_chunks
                and fact.value not in main_clauses
            ):
                results.append(
                    _contradiction(
                        "cross_clause_dangling_reference",
                        [fact],
                        f"Пункт ссылается на {fact.display}, которого в документе нет.",
                        "Исправить номер пункта в ссылке.",
                    )
                )
    return results
