"""Контекст NDA: право, даты, стороны, направление обмена, роли, режим коммерческой тайны.

Всё берётся только из текста. Стороны — по обозначениям из преамбулы («именуемое
в дальнейшем «Получающая сторона»»), а не по данным пользователя: сотрудник,
загрузивший документ, стороной не считается, и то, чью сторону он представляет,
остаётся неизвестным, пока он сам это не укажет. Чего нет в тексте — `unknown`.
"""

from __future__ import annotations

import re
from datetime import date

from app.domain.context import (
    UNKNOWN,
    ContextFact,
    DocumentContext,
    FactSource,
    FactSpec,
    Party,
)
from app.domain.models import TextBlock

GOVERNING_LAW, CONTRACT_DATE, EVALUATION_DATE = "governing_law", "contract_date", "evaluation_date"
EXCHANGE, DISCLOSING, RECEIVING = "exchange", "disclosing_party", "receiving_party"
TRADE_SECRET, REPRESENTED = "trade_secret_regime", "represented_party"
BOTH = "каждая из сторон"

SPECS = [
    FactSpec(
        name=GOVERNING_LAW,
        label="Применимое право",
        options={"ru": "право Российской Федерации", "foreign": "иностранное право"},
        required=True,
    ),
    FactSpec(name=CONTRACT_DATE, label="Дата соглашения", is_date=True, required=True),
    FactSpec(name=EVALUATION_DATE, label="Дата, на которую проводится оценка", is_date=True),
    FactSpec(
        name=EXCHANGE,
        label="Направление обмена информацией",
        options={"one_way": "одностороннее раскрытие", "mutual": "взаимный обмен"},
        required=True,
    ),
    FactSpec(name=DISCLOSING, label="Раскрывающая (передающая) сторона"),
    FactSpec(name=RECEIVING, label="Получающая сторона"),
    FactSpec(
        name=TRADE_SECRET,
        label="Режим коммерческой тайны",
        options={"declared": "заявлен", "not_declared": "не заявлен"},
    ),
    FactSpec(name=REPRESENTED, label="Сторона, которую представляет пользователь"),
]
SPEC_BY_NAME = {spec.name: spec for spec in SPECS}

MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6,
    "июл": 7, "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}  # fmt: skip
DATE_WORDS = re.compile(
    r"[«\"]?(?P<day>\d{1,2})[»\"]?\s+(?P<month>января|февраля|марта|апреля|мая|июня|июля|"
    r"августа|сентября|октября|ноября|декабря)\s+(?P<year>\d{4})",
    re.IGNORECASE,
)
DATE_DIGITS = re.compile(r"\b(?P<day>\d{2})\.(?P<month>\d{2})\.(?P<year>\d{4})\b")
CLAUSE = re.compile(r"^\s*\d+(?:\.\d+)+[.)]?\s+")

DESIGNATION = re.compile(
    r"(?:именуем\w*\s+(?:в\s+дальнейшем\s+)?|\(?далее\s*(?:по\s+тексту\s*)?[—–-]?\s*)"
    r"[«\"“](?P<name>[^»\"”]{2,60})[»\"”]",
    re.IGNORECASE,
)
NOT_A_PARTY = re.compile(r"^(?:сторон|соглашени|договор|информаци|конфиденциальн)", re.I)
DISCLOSING_WORDS = re.compile(r"раскрыва|передающ|обладател", re.IGNORECASE)
RECEIVING_WORDS = re.compile(r"получа|принимающ", re.IGNORECASE)
MUTUAL = re.compile(
    r"\bкажд\w+\s+(?:из\s+)?сторон\w*|\bобе\s+стороны\b|\bвзаимн\w+|\bлюб\w+\s+из\s+сторон\w*"
    r"|\bстороны\s+обязуются\s+(?:\S+\s+){0,2}не\s+разглаш",
    re.IGNORECASE,
)
LAW_RU = re.compile(
    r"(?:законодательств\w*|прав\w*)\s+(?:Российской\s+Федерации|РФ)\b"
    r"|российск\w+\s+(?:законодательств|прав)\w*",
    re.IGNORECASE,
)
LAW_FOREIGN = re.compile(
    r"\bприменим\w+\s+прав\w*\s+(?:является\s+)?(?!Российск)(?:прав\w*\s+)?[А-ЯЁA-Z][\w-]+"
    r"|\bправ\w*\s+(?:Англии|Великобритании|штата\s+\w+|Республики\s+(?!Российск)\w+)"
    r"|\bанглийск\w+\s+прав\w*|\bgoverned\s+by\b",
    re.IGNORECASE,
)
TRADE_SECRET_WORDS = re.compile(r"коммерческ\w+\s+тайн\w*", re.IGNORECASE)
SENTENCE = re.compile(r"(?<=[.!?;])\s+")


def _quote(text: str, pattern: re.Pattern[str]) -> str:
    for sentence in SENTENCE.split(text):
        if pattern.search(sentence):
            return CLAUSE.sub("", sentence.strip())[:200]
    return text[:200]


def _fact(name: str, value: str = UNKNOWN, block: TextBlock | None = None, quote: str = ""):
    return ContextFact(
        name=name,
        label=SPEC_BY_NAME[name].label,
        value=value,
        source=FactSource.TEXT if value != UNKNOWN and block is not None else FactSource.NONE,
        quote=quote,
        block_id=block.block_id if block else None,
    )


def _preamble(blocks: list[TextBlock]) -> list[TextBlock]:
    first_clause = next((i for i, b in enumerate(blocks) if CLAUSE.match(b.text)), len(blocks))
    return blocks[: max(first_clause, 1)][:12]


def _contract_date(preamble: list[TextBlock]) -> ContextFact:
    for block in preamble:
        match = DATE_WORDS.search(block.text)
        if match:
            month_word = match.group("month").lower()
            month = next(n for stem, n in MONTHS.items() if month_word.startswith(stem))
            value = (int(match.group("year")), month, int(match.group("day")))
        else:
            match = DATE_DIGITS.search(block.text)
            if not match:
                continue
            value = (int(match.group("year")), int(match.group("month")), int(match.group("day")))
        try:
            parsed = date(*value)
        except ValueError:
            continue
        return _fact(CONTRACT_DATE, parsed.isoformat(), block, match.group(0))
    return _fact(CONTRACT_DATE)


def _governing_law(blocks: list[TextBlock]) -> ContextFact:
    ru = next((b for b in blocks if LAW_RU.search(b.text)), None)
    foreign = next((b for b in blocks if LAW_FOREIGN.search(b.text)), None)
    if ru is not None and foreign is None:
        return _fact(GOVERNING_LAW, "ru", ru, _quote(ru.text, LAW_RU))
    if foreign is not None and ru is None:
        return _fact(GOVERNING_LAW, "foreign", foreign, _quote(foreign.text, LAW_FOREIGN))
    # Нет указания или указания противоречат друг другу — право не угадывается.
    return _fact(GOVERNING_LAW)


def _stem(designation: str) -> str:
    words = designation.split()
    head = words[0]
    stem = re.escape(head[:-2] if len(head) > 4 else head) + r"\w*"
    rest = "".join(
        r"\s+" + re.escape(word[:-2] if len(word) > 4 else word) + r"\w*" for word in words[1:]
    )
    return stem + rest


def _parties(blocks: list[TextBlock], preamble: list[TextBlock]) -> list[Party]:
    parties: list[Party] = []
    for block in preamble:
        for match in DESIGNATION.finditer(block.text):
            name = " ".join(match.group("name").split())
            if NOT_A_PARTY.match(name) or any(p.designation == name for p in parties):
                continue
            role = UNKNOWN
            if DISCLOSING_WORDS.search(name):
                role = "disclosing"
            elif RECEIVING_WORDS.search(name):
                role = "receiving"
            else:
                stem = _stem(name)
                discloses = re.compile(
                    rf"\b{stem}\s+(?:\S+\s+){{0,2}}(?:переда\w*|раскрыва\w*|предоставля\w*)", re.I
                )
                keeps = re.compile(
                    rf"\b{stem}\s+обязу\w*\s+(?:\S+\s+){{0,2}}(?:не\s+разглаш\w*|сохран\w*|"
                    r"обеспеч\w*\s+конфиденциальн\w*)",
                    re.I,
                )
                body = " ".join(b.text for b in blocks)
                gives, takes = bool(discloses.search(body)), bool(keeps.search(body))
                role = (
                    "both"
                    if gives and takes
                    else "disclosing"
                    if gives
                    else ("receiving" if takes else UNKNOWN)
                )
            parties.append(
                Party(designation=name, role=role, quote=match.group(0), block_id=block.block_id)
            )
    return parties


def _exchange(blocks: list[TextBlock], parties: list[Party]) -> list[ContextFact]:
    mutual_block = next((b for b in blocks if MUTUAL.search(b.text)), None)
    disclosing = [p for p in parties if p.role == "disclosing"]
    receiving = [p for p in parties if p.role == "receiving"]
    fixed_roles = len(disclosing) == 1 and len(receiving) == 1
    if mutual_block is not None and not fixed_roles:
        quote = _quote(mutual_block.text, MUTUAL)
        return [
            _fact(EXCHANGE, "mutual", mutual_block, quote),
            _fact(DISCLOSING, BOTH, mutual_block, quote),
            _fact(RECEIVING, BOTH, mutual_block, quote),
        ]
    if fixed_roles and mutual_block is None:
        giver, taker = disclosing[0], receiving[0]
        giver_block = next((b for b in blocks if b.block_id == giver.block_id), None)
        taker_block = next((b for b in blocks if b.block_id == taker.block_id), None)
        return [
            _fact(EXCHANGE, "one_way", giver_block, f"{giver.quote}; {taker.quote}"),
            _fact(DISCLOSING, giver.designation, giver_block, giver.quote),
            _fact(RECEIVING, taker.designation, taker_block, taker.quote),
        ]
    # Нет признаков или они противоречат: закреплённые роли при словах о взаимности.
    return [_fact(EXCHANGE), _fact(DISCLOSING), _fact(RECEIVING)]


def _trade_secret(blocks: list[TextBlock]) -> ContextFact:
    block = next((b for b in blocks if TRADE_SECRET_WORDS.search(b.text)), None)
    if block is None:
        fact = _fact(TRADE_SECRET)
        return fact.model_copy(update={"value": "not_declared"})
    return _fact(TRADE_SECRET, "declared", block, _quote(block.text, TRADE_SECRET_WORDS))


def extract_nda_context(blocks: list[TextBlock], *, evaluation_date: date) -> DocumentContext:
    blocks = [block for block in blocks if block.text.strip()]
    preamble = _preamble(blocks)
    parties = _parties(blocks, preamble)
    facts = [
        _governing_law(blocks),
        _contract_date(preamble),
        ContextFact(
            name=EVALUATION_DATE,
            label=SPEC_BY_NAME[EVALUATION_DATE].label,
            value=evaluation_date.isoformat(),
            source=FactSource.SYSTEM,
        ),
        *_exchange(blocks, parties),
        _trade_secret(blocks),
        _fact(REPRESENTED),
    ]
    if any(fact.name == EXCHANGE and fact.value == "mutual" for fact in facts):
        parties = [
            party.model_copy(update={"role": "both"}) if party.role == UNKNOWN else party
            for party in parties
        ]
    return DocumentContext(facts={fact.name: fact for fact in facts}, parties=parties)


def missing_nda_facts(context: DocumentContext) -> list[FactSpec]:
    """Без этих сведений применимость норм не определить: нужен запрос уточнения."""
    missing = context.missing(SPECS)
    if context.value(EXCHANGE) == "one_way":
        missing += [
            SPEC_BY_NAME[name] for name in (DISCLOSING, RECEIVING) if context.value(name) == UNKNOWN
        ]
    return missing


def nda_blocking_reason(context: DocumentContext) -> str | None:
    if context.value(GOVERNING_LAW) == "foreign":
        return (
            "Соглашение подчинено иностранному праву. Проверка по нормам Российской "
            "Федерации к нему неприменима."
        )
    return None
