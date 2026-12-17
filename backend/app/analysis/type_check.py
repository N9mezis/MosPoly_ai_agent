"""Сверка выбранного пользователем типа документа с видом, определённым по тексту.

Совпало — проверка запускается. Не совпало, вид не определён, документ смешанный
или неподдерживаемый — проверка не создаётся, пока пользователь не уточнит тип
(выберет другой) или явно не подтвердит выбранный. Подтверждённая вручную проверка
выполняется, но отчёт по ней не бывает «чистым»: в нём всегда есть предупреждение,
что вид документа автоматически не подтверждён.
"""

from __future__ import annotations

from typing import Any

from app.core.errors import ConflictError
from app.domain.classifier import DocumentKind, classify_document
from app.domain.models import ParsedDocument, TextBlock

MATCHED = "matched"
CONFIRMED_BY_USER = "confirmed_by_user"


class TypeClarificationRequired(ConflictError):
    code = "document_type_clarification_required"


def classify_blocks(filename: str, blocks: list[dict]) -> dict[str, Any]:
    document = ParsedDocument(filename=filename, blocks=[TextBlock(**block) for block in blocks])
    return classify_document(document).to_dict()


def _mismatch_message(detected: dict[str, Any], selected_title: str) -> str:
    kind = detected.get("kind")
    if kind == DocumentKind.MIXED:
        return (
            "Документ содержит и условия трудового договора, и обязательства о "
            "конфиденциальности как самостоятельный предмет. Уточните, по какому типу "
            "его проверять, или подтвердите выбранный."
        )
    if kind == DocumentKind.UNKNOWN:
        return (
            f"Не удалось определить вид документа по его предмету и ролям сторон. "
            f"Подтвердите, что это «{selected_title}», или выберите другой тип."
        )
    if kind == DocumentKind.UNSUPPORTED:
        return (
            f"Документ похож на договор другого вида, проверка которого не поддерживается. "
            f"Подтвердите, что это «{selected_title}», только если уверены."
        )
    return (
        f"Документ похож на {detected.get('label', 'документ другого типа')}, а выбран тип "
        f"«{selected_title}». Выберите подходящий тип или подтвердите выбранный."
    )


def resolve_type_check(
    detected: dict[str, Any],
    *,
    selected_type_id: str,
    selected_title: str,
    confirmed: bool,
) -> dict[str, Any]:
    """Результат сверки для analyses.snapshot или TypeClarificationRequired."""
    check = {"selected_type_id": selected_type_id, "detected": detected}
    if detected.get("document_type_id") == selected_type_id:
        return {**check, "status": MATCHED}
    if not confirmed:
        suggested = detected.get("document_type_id")
        raise TypeClarificationRequired(
            _mismatch_message(detected, selected_title),
            details={
                "selected_type_id": selected_type_id,
                "detected_kind": detected.get("kind"),
                "detected_label": detected.get("label"),
                "suggested_type_id": suggested,
                "candidates": detected.get("candidates", []),
                "evidence": detected.get("evidence", []),
            },
        )
    return {**check, "status": CONFIRMED_BY_USER}


def is_confirmed_by_user(type_check: dict[str, Any] | None) -> bool:
    return bool(type_check) and type_check.get("status") == CONFIRMED_BY_USER


def unverified_notice(type_check: dict[str, Any] | None) -> str | None:
    """Предупреждение для отчёта, если тип подтверждён пользователем, а не по тексту."""
    if not is_confirmed_by_user(type_check):
        return None
    label = (type_check.get("detected") or {}).get("label") or "вид документа не определён"
    return (
        f"Вид документа автоматически не подтверждён (по тексту: {label}). Проверка "
        "выполнена по типу, выбранному пользователем; замечания могут быть неполными "
        "или неприменимыми, отсутствие замечаний не означает соответствия требованиям."
    )
