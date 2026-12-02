"""Обезличивание персональных данных до любого обращения к внешней модели (Ф-03, НФТ-6).

Заменяет ФИО, паспортные данные, дату рождения, СНИЛС, ИНН, банковские счета,
телефоны, email и адреса проживания условными метками. Адрес работодателя / место
работы НЕ скрывается: это условие договора (ст. 57 ТК РФ), а не персональные
данные работника.

AnonymizedText — маркер-тип: в LLM и в БД попадает только он.
"""

from __future__ import annotations

import re
from collections.abc import Callable

Replacement = str | Callable[[re.Match[str]], str]


class AnonymizedText(str):
    """Текст, прошедший обезличивание."""


def _keep_prefix(tag: str) -> Callable[[re.Match[str]], str]:
    def replacer(match: re.Match[str]) -> str:
        return f"{match.group(1)}{tag}"

    return replacer


_UPPER = "А-ЯЁ"
_LOWER = "а-яё"
_NAME = rf"[{_UPPER}][{_LOWER}]+(?:-[{_UPPER}][{_LOWER}]+)?"
_UPPER_NAME = rf"[{_UPPER}][{_UPPER}]+(?:-[{_UPPER}][{_UPPER}]+)?"
_PATRONYMIC = rf"[{_UPPER}][{_LOWER}]+(?:вич|вн|ичн|инич|ьич)[{_LOWER}]{{0,3}}"
_UPPER_PATRONYMIC = rf"[{_UPPER}][{_UPPER}]+(?:ВИЧ|ВН|ИЧН|ИНИЧ|ЬИЧ)[{_UPPER}]{{0,3}}"
_INITIALS = rf"[{_UPPER}]\.\s?[{_UPPER}]\."

_ADDRESS_LEAD = (
    r"(?:зарегистрирован\w*(?:\s+по\s+(?:месту\s+жительства\s+)?адресу)?"
    r"|проживающ\w*(?:\s+по\s+адресу)?"
    r"|адрес\s+(?:регистрации|места\s+жительства|проживания)"
    r"|по\s+адресу\s+проживания\s+работника"
    r"|место\s+жительства"
    r"|домашний\s+адрес)"
)

# Порядок важен: сначала обрабатываются более специфичные варианты (ИНН/счета до паспорта).
PATTERNS: tuple[tuple[Replacement, re.Pattern[str]], ...] = (
    ("[EMAIL]", re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)),
    (
        "[PHONE]",
        re.compile(r"(?<!\d)(?:\+?7|8)[\s().-]*\d{3}[\s().-]*\d{3}[\s.-]*\d{2}[\s.-]*\d{2}(?!\d)"),
    ),
    ("[SNILS]", re.compile(r"(?<!\d)\d{3}[ -]?\d{3}[ -]?\d{3}[ -]\d{2}(?!\d)")),
    ("[SNILS]", re.compile(r"(?<!\d)\d{3}-\d{3}-\d{3}-?\d{2}(?!\d)")),
    (
        _keep_prefix("[BANK_ACCOUNT]"),
        re.compile(
            r"(\b(?:р/с|к/с|л/с|расчетный\s+счет|корреспондентский\s+счет)\b[\s:№]*)"
            r"\d{20}(?!\d)",
            re.IGNORECASE,
        ),
    ),
    (
        _keep_prefix("[INN]"),
        re.compile(r"(\bинн\b[\s:№]*)(?:\d{10}|\d{12})(?!\d)", re.IGNORECASE),
    ),
    ("[INN]", re.compile(r"(?<!\d)\d{12}(?!\d)")),
    (
        "[PASSPORT]",
        re.compile(
            r"(?i)(?<!\w)(?:паспорт(?:\s+рф)?\s*:?\s*(?:серия\s*)?\d{2}\s?\d{2}"
            r"\s*[,;]?\s*(?:№|N|номер)?\s*\d{6}|серия\s*\d{2}\s?\d{2}"
            r"\s*[,;]?\s*(?:№|N|номер)?\s*\d{6})(?!\w)"
        ),
    ),
    ("[PASSPORT]", re.compile(r"(?<!\d)\d{2}\s+\d{2}\s*(?:№\s*)?\d{6}(?!\d)")),
    ("[INN]", re.compile(r"(?<!\d)\d{10}(?!\d)")),
    (
        "[PASSPORT_ISSUER]",
        re.compile(r"\bвыдан\s+[^;\n|]{3,140}?\d{2}\.\d{2}\.\d{4}", re.IGNORECASE),
    ),
    (
        "[PASSPORT_CODE]",
        re.compile(r"\bкод\s+подразделения\s*:?\s*\d{3}-\d{3}\b", re.IGNORECASE),
    ),
    (
        "[BIRTH_DATE]",
        re.compile(
            r"(?i)(?<!\w)(?:дата\s+рождения|родил(?:ся|ась))"
            r"\s*[:№-]?\s*\d{1,2}[./-]\d{1,2}[./-]\d{4}(?!\d)"
        ),
    ),
    ("[PERSON]", re.compile(rf"\b{_NAME}\s+{_NAME}\s+{_PATRONYMIC}\b")),
    ("[PERSON]", re.compile(rf"\b{_NAME}\s+{_PATRONYMIC}\s+{_NAME}\b")),
    ("[PERSON]", re.compile(rf"\b{_UPPER_NAME}\s+{_UPPER_NAME}\s+{_UPPER_PATRONYMIC}\b")),
    ("[PERSON]", re.compile(rf"\b{_UPPER_NAME}\s+{_UPPER_PATRONYMIC}\s+{_UPPER_NAME}\b")),
    ("[PERSON]", re.compile(rf"\b{_NAME}\s+{_INITIALS}")),
    ("[PERSON]", re.compile(rf"{_INITIALS}\s?{_NAME}\b")),
    (
        lambda m: f"{m.group(1)}[PERSON]{m.group(2)}",
        re.compile(r"([_/]{3,}\s*/\s*)[А-ЯЁ][а-яё-]{1,30}(\s*/)"),
    ),
)

ADDRESS_PATTERN = re.compile(
    rf"(?P<lead>{_ADDRESS_LEAD}\s*:?\s*)(?P<address>[^;\n|]+?)"
    r"(?=(?:\s+(?:СНИЛС|ИНН|Паспорт|Телефон|Тел\.|E-?mail|Дата\s+рождения|"
    r"\[(?:SNILS|INN|PASSPORT|PHONE|EMAIL|BIRTH_DATE)\]|_{3,})|[;\n|]|$|"
    r",\s*(?:паспорт|СНИЛС|ИНН|тел|дата\s+рождения|родил|именуем)))",
    re.IGNORECASE,
)


def anonymize_text(text: str) -> AnonymizedText:
    if isinstance(text, AnonymizedText):
        return text
    result = ADDRESS_PATTERN.sub(lambda m: f"{m.group('lead')}[ADDRESS]", text)
    for replacement, pattern in PATTERNS:
        result = pattern.sub(replacement, result)
    return AnonymizedText(result)


def contains_personal_data(text: str) -> bool:
    """Для тестов НФТ-6: остались ли в тексте узнаваемые ПДн."""
    for match in ADDRESS_PATTERN.finditer(text):
        if match.group("address").strip() != "[ADDRESS]":
            return True
    return any(pattern.search(text) for _, pattern in PATTERNS)
