"""Начальные данные: организация, сид-администратор, типы документов, профили проверки.

Идемпотентно: повторный запуск ничего не дублирует. Вызывается при старте api-контейнера.
Версии профилей и их источники берутся из реестра профилей. Активной сразу становится
только версия, чья нормативная база поставляется с сервисом (трудовой договор); остальные
создаются неактивными и принимаются администратором командой activate-profile.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.passwords import hash_password
from app.domain.document_types import DOCUMENT_TYPES
from app.domain.profiles import CheckProfileDefinition, list_profiles

from .config import get_settings
from .models import (
    CheckProfile,
    DocumentType,
    Organization,
    ProfileSource,
    RegulationSource,
    User,
    UserRole,
)

logger = logging.getLogger(__name__)


async def seed(session: AsyncSession) -> None:
    settings = get_settings()

    org = await session.scalar(
        select(Organization).where(Organization.name == settings.seed_org_name)
    )
    if org is None:
        org = Organization(name=settings.seed_org_name)
        session.add(org)
        await session.flush()
        logger.info("Создана организация «%s»", org.name)

    admin_email = settings.seed_admin_email.lower()
    admin = await session.scalar(select(User).where(User.email == admin_email))
    if admin is None:
        session.add(
            User(
                organization_id=org.id,
                email=admin_email,
                password_hash=hash_password(settings.seed_admin_password.get_secret_value()),
                full_name="Администратор сервиса",
                role=UserRole.SERVICE_ADMIN,
            )
        )
        logger.info("Создан сид-администратор %s", admin_email)

    for order, item in enumerate(DOCUMENT_TYPES):
        if await session.get(DocumentType, item.id) is None:
            session.add(
                DocumentType(
                    id=item.id,
                    title=item.title,
                    description=item.description,
                    scope=item.scope,
                    allowed_extensions=item.allowed_extensions,
                    is_enabled=item.enabled,
                    sort_order=order,
                )
            )
    await session.flush()

    for definition in list_profiles():
        await _seed_profile(session, definition)

    await session.commit()


async def _seed_profile(session: AsyncSession, definition: CheckProfileDefinition) -> None:
    for source in definition.sources:
        if await session.get(RegulationSource, source.id) is None:
            session.add(RegulationSource(id=source.id, title=source.title, source_url=source.url))
    await session.flush()

    profile = await session.scalar(
        select(CheckProfile).where(
            CheckProfile.document_type_id == definition.document_type_id,
            CheckProfile.version == definition.version,
        )
    )
    if profile is not None:
        return
    has_active = await session.scalar(
        select(CheckProfile.id).where(
            CheckProfile.document_type_id == definition.document_type_id, CheckProfile.is_active
        )
    )
    profile = CheckProfile(
        document_type_id=definition.document_type_id,
        version=definition.version,
        params=dict(definition.params),
        is_active=definition.active_by_default and has_active is None,
    )
    session.add(profile)
    await session.flush()
    for source_id in definition.source_ids:
        session.add(ProfileSource(profile_id=profile.id, source_id=source_id))
    logger.info(
        "Создан профиль проверки «%s» v%s (%s)",
        definition.document_type_id,
        definition.version,
        "активен" if profile.is_active else "ожидает принятия",
    )
