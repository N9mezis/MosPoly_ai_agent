"""Принятие версии профиля проверки.

Версия становится активной, только если она есть в реестре профилей, создана в БД
(seed) и у каждого её нормативного источника есть активная версия. Вместе с профилем
включается тип документа: без активного профиля тип недоступен для проверки.
"""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, NotFoundError
from app.core.models import (
    CheckProfile,
    DocumentType,
    ProfileSource,
    RegulationVersion,
    RegulationVersionStatus,
)
from app.domain.profiles import ProfileNotRegistered, get_profile, latest_profile


async def activate_profile(
    session: AsyncSession, document_type_id: str, version: int | None = None
) -> CheckProfile:
    try:
        definition = (
            latest_profile(document_type_id)
            if version is None
            else get_profile(document_type_id, version)
        )
    except ProfileNotRegistered as error:
        raise NotFoundError(str(error)) from error

    profile = await session.scalar(
        select(CheckProfile).where(
            CheckProfile.document_type_id == definition.document_type_id,
            CheckProfile.version == definition.version,
        )
    )
    if profile is None:
        raise NotFoundError(
            f"Версия {definition.version} профиля «{document_type_id}» не создана. Выполните seed."
        )

    linked = set(
        await session.scalars(
            select(ProfileSource.source_id).where(ProfileSource.profile_id == profile.id)
        )
    )
    if linked != set(definition.source_ids):
        raise ConflictError(
            "Источники профиля в БД не совпадают с реестром.",
            code="profile_sources_mismatch",
            details={"expected": sorted(definition.source_ids), "actual": sorted(linked)},
        )
    active_sources = set(
        await session.scalars(
            select(RegulationVersion.source_id).where(
                RegulationVersion.source_id.in_(definition.source_ids),
                RegulationVersion.status == RegulationVersionStatus.ACTIVE,
            )
        )
    )
    missing = sorted(set(definition.source_ids) - active_sources)
    if missing:
        raise ConflictError(
            "Нет активных версий нормативных источников профиля: " + ", ".join(missing),
            code="profile_sources_inactive",
            details={"missing": missing},
        )

    await session.execute(
        update(CheckProfile)
        .where(
            CheckProfile.document_type_id == definition.document_type_id,
            CheckProfile.id != profile.id,
        )
        .values(is_active=False)
    )
    await session.flush()
    profile.is_active = True
    document_type = await session.get(DocumentType, definition.document_type_id)
    if document_type is not None:
        document_type.is_enabled = True
    await session.flush()
    return profile
