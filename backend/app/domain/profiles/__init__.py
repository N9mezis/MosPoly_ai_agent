"""Реестр профилей проверки: тип документа и версия → правила, промпты, источники.

Профиль выбирается только по типу документа и номеру принятой версии. Если для
типа нет зарегистрированной версии, проверка не запускается: подстановки другого
профиля (например, трудового) нет.
"""

from __future__ import annotations

from . import employment, nda
from .base import CheckProfileDefinition, PromptSet, SourceRef, required_articles

__all__ = [
    "CheckProfileDefinition",
    "ProfileNotRegistered",
    "PromptSet",
    "SourceRef",
    "get_profile",
    "latest_profile",
    "list_profiles",
    "required_articles",
]

_PROFILES: dict[tuple[str, int], CheckProfileDefinition] = {
    profile.key: profile for profile in (employment.PROFILE, nda.PROFILE)
}


class ProfileNotRegistered(LookupError):
    def __init__(self, document_type_id: str, version: int | None = None) -> None:
        self.document_type_id = document_type_id
        self.version = version
        suffix = f" версии {version}" if version is not None else ""
        super().__init__(f"Профиль проверки «{document_type_id}»{suffix} не зарегистрирован")


def list_profiles() -> list[CheckProfileDefinition]:
    return list(_PROFILES.values())


def get_profile(document_type_id: str, version: int) -> CheckProfileDefinition:
    try:
        return _PROFILES[(document_type_id, version)]
    except KeyError:
        raise ProfileNotRegistered(document_type_id, version) from None


def latest_profile(document_type_id: str) -> CheckProfileDefinition:
    versions = [p for p in _PROFILES.values() if p.document_type_id == document_type_id]
    if not versions:
        raise ProfileNotRegistered(document_type_id)
    return max(versions, key=lambda profile: profile.version)
