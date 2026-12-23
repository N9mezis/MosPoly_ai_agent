"""Контекст документа: факты, от которых зависит применимость норм.

Каждый факт хранит значение, источник и цитату. Неизвестное — `unknown`, а не догадка.
Уточнения пользователя хранятся отдельно от извлечённого из текста и накладываются
поверх него только при сборке итогового контекста.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, Field

UNKNOWN = "unknown"


class FactSource(StrEnum):
    TEXT = "text"  # найдено в документе, есть цитата
    USER = "user"  # уточнено пользователем
    SYSTEM = "system"  # задано сервисом (например, дата оценки — дата запуска)
    NONE = "none"  # не найдено


class ContextFact(BaseModel):
    name: str
    label: str
    value: str = UNKNOWN
    source: FactSource = FactSource.NONE
    quote: str = ""
    block_id: str | None = None

    @property
    def known(self) -> bool:
        return self.value != UNKNOWN


class Party(BaseModel):
    """Сторона договора — только по обозначению в тексте («Раскрывающая сторона»)."""

    designation: str
    role: str = UNKNOWN  # disclosing, receiving, both, unknown
    quote: str = ""
    block_id: str | None = None


class FactSpec(BaseModel):
    """Что можно уточнить: допустимые значения (пусто — свободный текст) или дата."""

    name: str
    label: str
    options: dict[str, str] = Field(default_factory=dict)  # значение → подпись
    is_date: bool = False
    required: bool = False

    def validate_value(self, value: str) -> str:
        value = value.strip()
        if self.is_date:
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError as error:
                raise ValueError(f"«{self.label}»: укажите дату в формате ГГГГ-ММ-ДД") from error
        if self.options and value not in self.options:
            allowed = ", ".join(self.options)
            raise ValueError(f"«{self.label}»: допустимые значения — {allowed}")
        if not value or value == UNKNOWN:
            raise ValueError(f"«{self.label}»: значение не указано")
        return value


class DocumentContext(BaseModel):
    facts: dict[str, ContextFact] = Field(default_factory=dict)
    parties: list[Party] = Field(default_factory=list)

    def value(self, name: str) -> str:
        fact = self.facts.get(name)
        return fact.value if fact else UNKNOWN

    def missing(self, specs: list[FactSpec]) -> list[FactSpec]:
        return [spec for spec in specs if spec.required and self.value(spec.name) == UNKNOWN]

    def with_clarifications(self, clarifications: dict[str, str]) -> DocumentContext:
        facts = dict(self.facts)
        for name, value in clarifications.items():
            base = facts.get(name)
            facts[name] = ContextFact(
                name=name,
                label=base.label if base else name,
                value=value,
                source=FactSource.USER,
            )
        return self.model_copy(update={"facts": facts})


def validate_clarifications(
    clarifications: dict[str, str], specs: list[FactSpec]
) -> dict[str, str]:
    """Проверяет уточнения пользователя. Неизвестные поля и значения — ValueError."""
    by_name = {spec.name: spec for spec in specs}
    unknown = sorted(set(clarifications) - set(by_name))
    if unknown:
        raise ValueError("Эти сведения уточнить нельзя: " + ", ".join(unknown))
    return {name: by_name[name].validate_value(value) for name, value in clarifications.items()}
