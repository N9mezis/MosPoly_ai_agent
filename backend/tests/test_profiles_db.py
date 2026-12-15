"""Профили проверки на настоящей БД: запуск без принятой версии профиля блокируется."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, update

from app.analysis.profiles import activate_profile
from app.core.errors import ConflictError
from app.core.models import Analysis, CheckProfile, DocumentType, ProfileSource
from app.domain.profiles import nda
from app.knowledge.retrieval import load_scope
from tests.test_pipeline_db import (
    CORRECT,
    SpyLLM,
    _ensure_kb,
    _run,
    _sessionmaker,
    _upload_and_start,
)

pytestmark = pytest.mark.db


async def _nda_profile() -> CheckProfile:
    async with _sessionmaker()() as session:
        return await session.scalar(
            select(CheckProfile).where(
                CheckProfile.document_type_id == "nda", CheckProfile.version == 1
            )
        )


def _set_nda_type_enabled(enabled: bool) -> None:
    async def go():
        async with _sessionmaker()() as session:
            await session.execute(
                update(DocumentType).where(DocumentType.id == "nda").values(is_enabled=enabled)
            )
            await session.commit()

    asyncio.run(go())


def test_nda_profile_is_seeded_inactive_with_own_sources():
    async def go():
        profile = await _nda_profile()
        async with _sessionmaker()() as session:
            sources = set(
                await session.scalars(
                    select(ProfileSource.source_id).where(ProfileSource.profile_id == profile.id)
                )
            )
        return profile, sources

    profile, sources = asyncio.run(go())
    assert profile is not None
    assert not profile.is_active
    assert sources == set(nda.PROFILE.source_ids)
    assert "tk_rf" not in sources


def test_nda_scope_does_not_fall_back_to_labor_norms():
    # Нормы трудового профиля активны, но в область поиска NDA они не попадают:
    # у профиля только свои источники.
    async def go():
        await _ensure_kb(_sessionmaker())
        profile = await _nda_profile()
        async with _sessionmaker()() as session:
            return await load_scope(session, profile_id=profile.id)

    assert asyncio.run(go()) == []


def test_nda_cannot_be_accepted_without_active_norms():
    async def go():
        async with _sessionmaker()() as session:
            with pytest.raises(ConflictError) as error:
                await activate_profile(session, "nda")
            await session.rollback()
        return error.value

    error = asyncio.run(go())
    assert error.code == "profile_sources_inactive"
    assert set(error.details["missing"]) == set(nda.PROFILE.source_ids)


def test_analysis_without_active_profile_version_is_blocked(client, monkeypatch):
    queued: list[uuid.UUID] = []

    async def fake_enqueue(analysis_id):
        queued.append(analysis_id)

    monkeypatch.setattr("app.api.v1.analyses.enqueue_analysis", fake_enqueue)
    document_id = client.post(
        "/api/v1/documents", files={"file": (CORRECT.name, CORRECT.read_bytes())}
    ).json()["document_id"]

    _set_nda_type_enabled(True)
    try:
        response = client.post(
            "/api/v1/analyses", json={"document_id": document_id, "document_type_id": "nda"}
        )
    finally:
        _set_nda_type_enabled(False)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "profile_not_configured"
    assert queued == []


def test_worker_fails_analysis_without_profile_instead_of_fallback(client, monkeypatch):
    analysis_id = _upload_and_start(client, monkeypatch, CORRECT)

    async def drop_profile():
        async with _sessionmaker()() as session:
            await session.execute(
                update(Analysis).where(Analysis.id == analysis_id).values(profile_id=None)
            )
            await session.commit()

    asyncio.run(drop_profile())
    llm = SpyLLM()
    _run(analysis_id, llm)

    status = client.get(f"/api/v1/analyses/{analysis_id}").json()
    assert status["status"] == "failed", status
    assert status["error_code"] == "profile_not_configured"
    assert llm.sent == []
