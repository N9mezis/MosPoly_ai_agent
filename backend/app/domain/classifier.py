"""Определение вида документа по предмету, ролям сторон и характерным условиям.

Заголовок и отдельные слова («конфиденциальность») решающими не являются: трудовой
договор с пунктом о неразглашении остаётся трудовым договором, а соглашение о
конфиденциальности с нетиповым заголовком распознаётся по предмету и ролям сторон.

Признаки делятся на три семьи: трудовой договор, NDA и другие договоры (услуги,
подряд, поставка, аренда и т. п.). Решение:
- ни одна семья не набрала минимального веса → unknown;
- ведут «другие договоры» → unsupported;
- трудовая семья и NDA обе сильны и близки по весу, либо предмет договора
  описывает и то и другое → mixed;
- иначе — победившая семья, если её отрыв достаточен; при малом отрыве → unknown.
  Без признака предмета договора нужны минимум два сильных признака (заголовок,
  обе роли сторон, большинство пунктов по теме): один заголовок ничего не решает.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from .models import ParsedDocument, TextBlock


class DocumentKind(StrEnum):
    NDA = "nda"
    EMPLOYMENT = "employment"
    MIXED = "mixed"
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"


KIND_LABELS = {
    DocumentKind.NDA: "соглашение о конфиденциальности (NDA)",
    DocumentKind.EMPLOYMENT: "трудовой договор",
    DocumentKind.MIXED: "смешанный документ (трудовой договор и NDA)",
    DocumentKind.UNKNOWN: "вид документа не определён",
    DocumentKind.UNSUPPORTED: "договор неподдерживаемого вида",
}

# Вид документа → тип документа каталога (document_types.id).
KIND_TO_TYPE = {
    DocumentKind.NDA: "nda",
    DocumentKind.EMPLOYMENT: "employment-contract",
}

EMPLOYMENT, NDA, OTHER = "employment", "nda", "other"
FAMILY_KIND = {EMPLOYMENT: DocumentKind.EMPLOYMENT, NDA: DocumentKind.NDA}

MIN_SCORE = 4.0  # ниже — вид не определён
STRONG_SCORE = 6.0  # обе семьи не ниже — кандидат в смешанный документ
CLOSE_RATIO = 0.75  # вторая семья набрала не меньше этой доли от первой — «близко»
LEAD_RATIO = 1.5  # отрыв победителя от второй семьи, при котором решение уверенное

WEIGHT_SUBJECT = 4.0
WEIGHT_ROLES = 3.0
WEIGHT_ONE_ROLE = 1.5
WEIGHT_HEADER = 2.0
WEIGHT_TERM = 0.5
MAX_TERMS = 3.0
WEIGHT_SHARE = 2.0  # больше половины пунктов посвящено теме семьи


def _p(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


HEADERS = {
    EMPLOYMENT: _p(r"\bтрудов\w*\s+договор\w*\b|\bконтракт\w*\s+с\s+работник\w*"),
    NDA: _p(
        r"\b(?:соглашени\w*|договор\w*)\s+(?:о\s+)?"
        r"(?:конфиденциальност\w*|неразглашени\w*|сохранени\w+\s+(?:конфиденциальн|тайн))"
        r"|\bnda\b|\bnon[-\s]?disclosure\b"
    ),
    OTHER: _p(
        r"\bдоговор\w*\s+(?:возмездного\s+)?(?:оказани\w*\s+услуг|подряд\w*|поставк\w*|"
        r"аренд\w*|купли[-\s]продажи|займ\w*|лицензионн\w*|агентск\w*|хранени\w*)"
    ),
}

# Роли сторон: для уверенного признака нужны обе стороны пары.
ROLE_PAIRS = {
    EMPLOYMENT: [(_p(r"\bработодател\w*"), _p(r"\bработник\w*"))],
    NDA: [
        (
            _p(
                r"\b(?:раскрывающ|передающ)\w*\s+сторон\w*|\bсторон\w*,\s+раскрывающ\w*"
                r"|\bобладател\w*\s+(?:конфиденциальн\w*\s+)?информаци\w*"
            ),
            _p(
                r"\b(?:получающ|принимающ)\w*\s+сторон\w*|\bсторон\w*,\s+получающ\w*"
                r"|\bполучател\w*\s+(?:конфиденциальн\w*\s+)?информаци\w*"
            ),
        )
    ],
    OTHER: [
        (_p(r"\bзаказчик\w*"), _p(r"\bисполнител\w*|\bподрядчик\w*")),
        (_p(r"\bпоставщик\w*"), _p(r"\bпокупател\w*")),
        (_p(r"\bпродав\w*"), _p(r"\bпокупател\w*")),
        (_p(r"\bарендодател\w*"), _p(r"\bарендатор\w*")),
        (_p(r"\bзаймодав\w*"), _p(r"\bзаемщик\w*|\bзаёмщик\w*")),
        (_p(r"\bлицензиар\w*"), _p(r"\bлицензиат\w*")),
    ],
}

# Предмет: что стороны обязуются сделать по договору.
SUBJECT = {
    EMPLOYMENT: _p(
        r"\bтрудов\w+\s+функци\w*|\bприним\w*\s+(?:работник\w*|на\s+работу|на\s+должность)"
        r"|\bлично\s+выполнять\b|\bпредостав\w*\s+работ\w*\s+по\s+обусловленн\w*"
        r"|\bтрудов\w+\s+отношени\w*"
    ),
    NDA: _p(
        r"\bне\s+разглаш\w*|\bнеразглашени\w*|\bсохран\w*\s+(?:в\s+тайне|конфиденциальн\w*)"
        r"|\bобеспеч\w*\s+конфиденциальност\w*|\bохран\w*\s+конфиденциальност\w*"
        r"|\bконфиденциальн\w+\s+информаци\w*|\bкоммерческ\w+\s+тайн\w*"
    ),
    # Только глагольные формы обязательства: «договор оказания услуг» в тексте NDA
    # предметом договора услуг не является.
    OTHER: _p(
        r"\bоказ(?:ать|ывать|ывает|ывают)\s+(?:\S+\s+){0,3}услуг\w*"
        r"|\bвыполн(?:ить|ять|яет|яют)\s+(?:\S+\s+){0,3}работ\w*\s+по\s+заданию"
        r"|\bпостав(?:ить|лять|ляет|ляют)\s+(?:\S+\s+){0,2}товар\w*"
        r"|\bпереда(?:ть|ёт|ет|вать)\s+(?:\S+\s+){0,4}"
        r"(?:в\s+аренду|во\s+временное\s+(?:владение|пользование)|в\s+собственность)"
        r"|\bпредостав(?:ить|ляет|лять)\s+(?:\S+\s+){0,2}за[её]м\w*"
    ),
}

# Характерные условия: каждое отдельное засчитывается один раз.
TERMS = {
    EMPLOYMENT: [
        _p(r"\bоплат\w+\s+труда|\bдолжностн\w+\s+оклад\w*|\bзаработн\w+\s+плат\w*"),
        _p(r"\bрежим\w*\s+рабочего\s+времени|\bрабоч\w+\s+недел\w*"),
        _p(r"\bоплачиваем\w+\s+отпуск\w*|\bежегодн\w+\s+отпуск\w*"),
        _p(r"\bиспытани\w*|\bиспытательн\w+\s+срок\w*"),
        _p(r"\bмест\w*\s+работы\b"),
        _p(r"\bправил\w*\s+внутреннего\s+трудового\s+распорядка"),
    ],
    NDA: [
        _p(r"\bсрок\w*\s+(?:\S+\s+){0,3}конфиденциальн\w*|\bпосле\s+(?:прекращени|истечени)\w*"),
        _p(r"\bвозвра\w*\s+(?:\S+\s+){0,3}(?:носител|материал|документ)\w*|\bуничтож\w*"),
        _p(r"\bобщедоступн\w*|\bстал\w*\s+известн\w*\s+(?:из\s+других|правомерно)"),
        _p(r"\bпо\s+(?:требованию|запросу)\s+(?:\S+\s+){0,3}(?:орган|суд)\w*|\bв\s+силу\s+закона"),
        _p(r"\bразглашени\w*\b"),
        _p(r"\bгриф\w*|\bпомет\w*\s+[«\"]?конфиденциальн"),
    ],
    OTHER: [
        _p(r"\bакт\w*\s+(?:сдачи[-\s]приемки|приема[-\s]передачи|оказанных\s+услуг)"),
        _p(r"\bстоимост\w*\s+(?:услуг|работ|товар)\w*|\bцен\w*\s+договор\w*"),
        _p(r"\bспецификаци\w*|\bтехническ\w+\s+задани\w*"),
        _p(r"\bарендн\w+\s+плат\w*"),
    ],
}

CLAUSE_ID = re.compile(r"^\s*(?P<id>\d+(?:\.\d+)+)[.)]?\s+")
TOP_HEADING = re.compile(r"^\s*(?:раздел\s+)?(?:\d+|[IVX]+)[.)]?\s+\D", re.IGNORECASE)
SUBJECT_HEADING = re.compile(
    r"^\s*(?:раздел\s+)?(?:\d+|[IVX]+)?[.)]?\s*(?:общие\s+положения\s+и\s+)?предмет\b",
    re.IGNORECASE,
)
STRONG_LABELS = {"заголовок", "роли сторон", "большинство пунктов"}
SENTENCE = re.compile(r"(?<=[.!?;])\s+")


@dataclass(frozen=True, slots=True)
class Evidence:
    family: str
    label: str
    quote: str
    block_id: str | None = None
    weight: float = 0.0

    def to_dict(self) -> dict:
        return {
            "family": self.family,
            "label": self.label,
            "quote": self.quote,
            "block_id": self.block_id,
        }


@dataclass(frozen=True, slots=True)
class Classification:
    kind: DocumentKind
    scores: dict[str, float]
    evidence: tuple[Evidence, ...] = field(default_factory=tuple)
    candidates: tuple[str, ...] = ()

    @property
    def document_type_id(self) -> str | None:
        return KIND_TO_TYPE.get(self.kind)

    @property
    def label(self) -> str:
        return KIND_LABELS[self.kind]

    def matches(self, document_type_id: str) -> bool:
        return self.document_type_id == document_type_id

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value,
            "label": self.label,
            "document_type_id": self.document_type_id,
            "candidates": list(self.candidates),
            "scores": {key: round(value, 2) for key, value in self.scores.items()},
            "evidence": [item.to_dict() for item in self.evidence],
        }


def _is_heading(block: TextBlock) -> bool:
    text = block.text.strip()
    return (
        bool(text)
        and len(text) <= 100
        and not CLAUSE_ID.match(text)
        and not text.endswith((".", ";", ","))
    )


def _subject_blocks(blocks: list[TextBlock]) -> list[TextBlock]:
    """Пункты раздела «Предмет»; без такого раздела — первые пункты договора."""
    for index, block in enumerate(blocks):
        if _is_heading(block) and SUBJECT_HEADING.match(block.text):
            zone = []
            for item in blocks[index + 1 :]:
                if _is_heading(item) and TOP_HEADING.match(item.text):
                    break
                zone.append(item)
            if zone:
                return zone
    clauses = [block for block in blocks if CLAUSE_ID.match(block.text)]
    return clauses[:3]


def _quote(text: str, pattern: re.Pattern[str]) -> str:
    for sentence in SENTENCE.split(text):
        if pattern.search(sentence):
            sentence = CLAUSE_ID.sub("", sentence.strip())
            return sentence if len(sentence) <= 200 else sentence[:197].rstrip() + "…"
    return ""


def _first(blocks: list[TextBlock], pattern: re.Pattern[str]) -> TextBlock | None:
    return next((block for block in blocks if pattern.search(block.text)), None)


def _family_signals(
    family: str,
    blocks: list[TextBlock],
    subject: list[TextBlock],
    preamble: list[TextBlock],
) -> list[Evidence]:
    signals: list[Evidence] = []

    header = _first(preamble, HEADERS[family])
    if header is not None:
        signals.append(
            Evidence(
                family,
                "заголовок",
                _quote(header.text, HEADERS[family]),
                header.block_id,
                WEIGHT_HEADER,
            )
        )

    subject_block = _first(subject, SUBJECT[family])
    if subject_block is not None:
        signals.append(
            Evidence(
                family,
                "предмет договора",
                _quote(subject_block.text, SUBJECT[family]),
                subject_block.block_id,
                WEIGHT_SUBJECT,
            )
        )

    best_roles: Evidence | None = None
    for first, second in ROLE_PAIRS[family]:
        a, b = _first(blocks, first), _first(blocks, second)
        if a is not None and b is not None:
            best_roles = Evidence(
                family, "роли сторон", _quote(a.text, first), a.block_id, WEIGHT_ROLES
            )
            break
        found = a or b
        if found is not None and best_roles is None:
            pattern = first if a is not None else second
            best_roles = Evidence(
                family,
                "роль стороны",
                _quote(found.text, pattern),
                found.block_id,
                WEIGHT_ONE_ROLE,
            )
    if best_roles is not None:
        signals.append(best_roles)

    terms = 0.0
    for pattern in TERMS[family]:
        block = _first(blocks, pattern)
        if block is None or terms >= MAX_TERMS:
            continue
        terms += WEIGHT_TERM
        signals.append(
            Evidence(
                family,
                "характерное условие",
                _quote(block.text, pattern),
                block.block_id,
                WEIGHT_TERM,
            )
        )

    clauses = [block for block in blocks if CLAUSE_ID.match(block.text)]
    if clauses:
        topical = [block for block in clauses if SUBJECT[family].search(block.text)]
        if len(topical) * 2 > len(clauses):
            signals.append(
                Evidence(
                    family,
                    "большинство пунктов",
                    f"{len(topical)} из {len(clauses)} пунктов",
                    None,
                    WEIGHT_SHARE,
                )
            )
    return signals


def classify_document(document: ParsedDocument) -> Classification:
    blocks = [block for block in document.blocks if block.text.strip()]
    if not blocks:
        return Classification(DocumentKind.UNKNOWN, {EMPLOYMENT: 0.0, NDA: 0.0, OTHER: 0.0})

    first_clause = next(
        (index for index, block in enumerate(blocks) if CLAUSE_ID.match(block.text)), len(blocks)
    )
    preamble = blocks[: max(first_clause, 1)][:8]
    subject = _subject_blocks(blocks)

    signals = {
        family: _family_signals(family, blocks, subject, preamble)
        for family in (EMPLOYMENT, NDA, OTHER)
    }
    scores = {family: sum(item.weight for item in items) for family, items in signals.items()}
    ranked = sorted(scores, key=scores.get, reverse=True)
    top, second = ranked[0], ranked[1]
    subject_families = {
        family
        for family, items in signals.items()
        if any(i.label == "предмет договора" for i in items)
    }

    def result(kind: DocumentKind, families: tuple[str, ...]) -> Classification:
        evidence = sorted(
            (item for family in families for item in signals[family]),
            key=lambda item: item.weight,
            reverse=True,
        )
        candidates = tuple(
            KIND_TO_TYPE[FAMILY_KIND[family]] for family in families if family in FAMILY_KIND
        )
        return Classification(kind, scores, tuple(evidence[:6]), candidates)

    if scores[top] < MIN_SCORE:
        return result(DocumentKind.UNKNOWN, tuple(f for f in ranked if scores[f] > 0)[:2])

    pair = {EMPLOYMENT, NDA}
    if (
        {top, second} == pair
        and scores[second] >= STRONG_SCORE
        and (scores[second] >= CLOSE_RATIO * scores[top] or pair <= subject_families)
    ):
        return result(DocumentKind.MIXED, (EMPLOYMENT, NDA))

    if top == OTHER:
        if top in subject_families or scores[top] >= LEAD_RATIO * scores[second]:
            return result(DocumentKind.UNSUPPORTED, (OTHER,))
        return result(DocumentKind.UNKNOWN, (top, second))

    if scores[second] >= MIN_SCORE and scores[top] < LEAD_RATIO * scores[second]:
        return result(DocumentKind.UNKNOWN, (top, second))
    strong = {item.label for item in signals[top]} & STRONG_LABELS
    if top not in subject_families and len(strong) < 2:
        return result(DocumentKind.UNKNOWN, (top,))
    return result(FAMILY_KIND[top], (top,))


def is_supported_employment_contract(document: ParsedDocument) -> bool:
    return classify_document(document).kind is DocumentKind.EMPLOYMENT


def is_supported_nda(document: ParsedDocument) -> bool:
    return classify_document(document).kind is DocumentKind.NDA
