"""Промпты выбранного профиля проверки на время одного анализа.

Клиенты LLM — транспорт: собственных промптов у них нет. Анализатор устанавливает
набор промптов профиля, и все вызовы в рамках проверки (включая параллельные задачи,
которые наследуют контекст) берут его отсюда. Вызов без установленного профиля —
ошибка: подставлять промпты другого типа документа нельзя.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.domain.profiles.base import PromptSet

_active: ContextVar[PromptSet | None] = ContextVar("active_prompts", default=None)


class PromptsNotSelected(RuntimeError):
    """Вызов LLM вне проверки с выбранным профилем."""


@contextmanager
def use_prompts(prompts: PromptSet) -> Iterator[PromptSet]:
    token = _active.set(prompts)
    try:
        yield prompts
    finally:
        _active.reset(token)


def active_prompts() -> PromptSet:
    prompts = _active.get()
    if prompts is None:
        raise PromptsNotSelected("Не выбран профиль проверки: промпты не заданы")
    return prompts


def required_terms_prompts() -> tuple[str, str]:
    prompts = active_prompts()
    if not prompts.required_terms:
        raise PromptsNotSelected("Профиль проверки не поддерживает проверку полноты договора")
    return prompts.required_terms, prompts.required_terms_repair or prompts.chunk_repair
