"""Контекст документа перед проверкой: извлечение, уточнения пользователя, блокировки.

Снимок хранит три части раздельно: `extracted` — что найдено в тексте (с цитатами),
`clarifications` — что указал пользователь, `effective` — итог, по которому идёт
проверка. Если обязательных сведений нет, проверка не создаётся (409), пока
пользователь их не уточнит. Если нормы профиля неприменимы (например, иностранное
право), проверка не создаётся вовсе.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.core.errors import AppError, ConflictError
from app.domain.context import DocumentContext, validate_clarifications
from app.domain.models import TextBlock
from app.domain.profiles.base import ContextSpec


class ContextClarificationRequired(ConflictError):
    code = "context_clarification_required"


def resolve_context(
    spec: ContextSpec | None,
    blocks: list[TextBlock],
    clarifications: dict[str, str],
    *,
    today: date,
) -> dict[str, Any] | None:
    if spec is None:
        if clarifications:
            raise AppError(
                "Для этого типа документа уточнения не требуются.",
                code="invalid_clarification",
                status_code=422,
            )
        return None
    try:
        clarified = validate_clarifications(clarifications, list(spec.facts))
    except ValueError as error:
        raise AppError(str(error), code="invalid_clarification", status_code=422) from error

    extracted = spec.extract(blocks, evaluation_date=today)
    effective = extracted.with_clarifications(clarified)
    reason = spec.blocking_reason(effective)
    if reason:
        raise AppError(reason, code="norms_not_applicable", status_code=422)
    missing = spec.missing(effective)
    if missing:
        labels = ", ".join(item.label.lower() for item in missing)
        raise ContextClarificationRequired(
            f"Из текста не удалось установить: {labels}. Уточните эти сведения, чтобы "
            "определить, какие нормы применимы.",
            details={
                "missing": [item.model_dump() for item in missing],
                "context": extracted.model_dump(mode="json"),
            },
        )
    return {
        "extracted": extracted.model_dump(mode="json"),
        "clarifications": clarified,
        "effective": effective.model_dump(mode="json"),
    }


def effective_context(snapshot_context: dict[str, Any] | None) -> DocumentContext | None:
    if not snapshot_context:
        return None
    return DocumentContext.model_validate(snapshot_context["effective"])


def evaluation_date(context: DocumentContext | None, spec: ContextSpec | None) -> date:
    if context is not None and spec is not None:
        value = context.value(spec.evaluation_date_fact)
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    return date.today()
