"""DTO API v1 — контракт между бэкендом и фронтендом.

ОБЩИЙ ФАЙЛ двух команд: изменения только аддитивные (новые поля с умолчаниями,
новые модели), отдельным маленьким PR. Удаление и переименование полей — только
по договорённости. См. docs/CONTRACTS.md.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import Enum
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from app.core.models import (
    AnalysisStatus,
    FindingCategory,
    FindingOrigin,
    FindingStatus,
    RegulationVersionStatus,
    UserRole,
)

T = TypeVar("T")

DISCLAIMER = (
    "Результат проверки носит рекомендательный характер и не является юридическим "
    "заключением. Спорные случаи требуют оценки специалиста."
)

CATEGORY_LABELS: dict[FindingCategory, str] = {
    FindingCategory.CRITICAL: "Критическая",
    FindingCategory.RECOMMENDED: "Рекомендательная",
    FindingCategory.INFO: "Информационная",
}

ANALYSIS_STATUS_LABELS: dict[AnalysisStatus, str] = {
    AnalysisStatus.QUEUED: "Ожидает обработки",
    AnalysisStatus.EXTRACTING: "Извлечение текста",
    AnalysisStatus.ANALYZING: "Выполняется",
    AnalysisStatus.COMPLETED: "Завершена",
    AnalysisStatus.FAILED: "Ошибка обработки",
    AnalysisStatus.CANCELLED: "Отменена",
}


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, use_enum_values=False)


# ============================================================ общие


class ErrorBody(ApiModel):
    code: str = Field(examples=["unsupported_document"])
    message: str = Field(examples=["Поддерживаются только файлы DOCX и PDF"])
    details: dict = Field(default_factory=dict)


class ErrorResponse(ApiModel):
    """Единый формат любой ошибки API."""

    error: ErrorBody


class Page(ApiModel, Generic[T]):
    items: list[T]
    total: int
    page: int
    page_size: int


# ============================================================ auth / пользователи (агент B)


class LoginRequest(ApiModel):
    email: str = Field(examples=["admin@example.com"])
    password: str = Field(examples=["admin12345"])


class RefreshRequest(ApiModel):
    refresh_token: str


class TokenPair(ApiModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Срок жизни access-токена, секунды")


class OrganizationOut(ApiModel):
    id: uuid.UUID
    name: str
    inn: str | None = None
    is_active: bool = True
    created_at: datetime


class OrganizationCreate(ApiModel):
    name: str
    inn: str | None = None


class UserOut(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    full_name: str
    role: UserRole
    is_active: bool = True
    created_at: datetime


class UserCreate(ApiModel):
    email: str
    full_name: str
    password: str = Field(min_length=8)
    role: UserRole = UserRole.USER
    organization_id: uuid.UUID | None = Field(
        default=None, description="Только для service_admin; иначе — организация создателя"
    )


class UserUpdate(ApiModel):
    full_name: str | None = None
    role: UserRole | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=8)


class MeOut(UserOut):
    organization: OrganizationOut
    permissions: list[str] = Field(
        default_factory=list,
        description="Список разрешений для UI: analyses:create, analyses:read_org, "
        "users:manage, regulations:manage, organizations:manage",
    )


# ============================================================ типы документов


class DocumentTypeOut(ApiModel):
    id: str = Field(examples=["employment-contract"])
    title: str
    description: str
    scope: str
    allowed_extensions: list[str]
    is_enabled: bool


# ============================================================ документы и проверки


class ClassificationEvidenceOut(ApiModel):
    family: str = Field(description="employment, nda или other")
    label: str = Field(description="Вид признака: предмет договора, роли сторон и т. п.")
    quote: str
    block_id: str | None = None


class DocumentClassificationOut(ApiModel):
    """Вид документа, определённый по предмету, ролям сторон и характерным условиям."""

    kind: str = Field(description="nda, employment, mixed, unknown или unsupported")
    label: str
    document_type_id: str | None = Field(None, description="Тип каталога, если вид поддерживается")
    candidates: list[str] = Field(default_factory=list)
    evidence: list[ClassificationEvidenceOut] = Field(default_factory=list)


class AnnexOut(ApiModel):
    annex_id: str
    title: str
    blocks: int
    bound_to_main: bool = False


class ExtractionOut(ApiModel):
    """Полнота извлечения текста."""

    is_complete: bool = Field(description="Весь текст извлечён и все упомянутые приложения есть")
    pages_total: int | None = None
    pages_without_text: list[int] = Field(default_factory=list)
    paragraphs: int = 0
    tables: int = 0
    table_rows: int = 0
    images: int = 0
    annexes: list[AnnexOut] = Field(default_factory=list)
    missing_annexes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @classmethod
    def from_report(cls, report) -> ExtractionOut:
        data = report if isinstance(report, dict) else report.model_dump(mode="json")
        return cls(
            is_complete=not data.get("pages_without_text") and not data.get("missing_annexes"),
            **{key: data[key] for key in cls.model_fields if key != "is_complete" and key in data},
        )


class DocumentUploaded(ApiModel):
    """Результат загрузки: файл принят и прошёл проверку допустимости."""

    document_id: uuid.UUID
    filename: str
    size_bytes: int
    page_count: int | None = None
    detected_type: DocumentClassificationOut | None = None
    extraction: ExtractionOut | None = None


class AnalysisCreate(ApiModel):
    document_id: uuid.UUID
    document_type_id: str = "employment-contract"
    confirm_document_type: bool = Field(
        False,
        description=(
            "Подтвердить выбранный тип, если он не совпал с видом документа по тексту "
            "(ответ 409 document_type_clarification_required)"
        ),
    )
    clarifications: dict[str, str] = Field(
        default_factory=dict,
        description=(
            "Уточнения контекста (ответ 409 context_clarification_required): имя сведения → "
            'значение, например {"governing_law": "ru", "contract_date": "2026-09-01"}'
        ),
    )


class AnalysisCreated(ApiModel):
    analysis_id: uuid.UUID
    status: AnalysisStatus


class AnalysisStatusOut(ApiModel):
    id: uuid.UUID
    status: AnalysisStatus
    status_label: str
    stage: str = Field("", description="Текущий этап на русском, для показа пользователю")
    progress: float = Field(0.0, ge=0, le=1)
    chunks_done: int = 0
    chunks_total: int = 0
    error_code: str | None = None
    error_message: str = ""
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None


class AnalysisSummary(ApiModel):
    critical: int = 0
    recommended: int = 0
    info: int = 0
    technical_errors: int = 0
    chunks_total: int = 0


class AnalysisListItem(ApiModel):
    id: uuid.UUID
    filename: str
    document_type_id: str
    status: AnalysisStatus
    status_label: str
    summary: AnalysisSummary
    created_by_name: str = ""
    created_at: datetime
    finished_at: datetime | None = None
    is_partial: bool = False
    has_regulation_updates: bool = False


class DocumentBlock(ApiModel):
    """Абзац исходного документа (обезличенный) — основа отображения и подсветки."""

    block_id: str = Field(examples=["p12"])
    text: str
    page: int | None = None
    clause: str | None = Field(None, description="Номер пункта, если блок его начинает: '3.2'")


class Highlight(ApiModel):
    """Фрагмент для подсветки: символы [start, end) в тексте блока block_id."""

    block_id: str
    start: int
    end: int
    page: int | None = None


class RegulationRef(ApiModel):
    source_title: str = Field(examples=["Трудовой кодекс Российской Федерации"])
    article: str | None = Field(None, examples=["136"])
    part: str | None = None
    edition_date: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    url: str | None = None
    version_id: uuid.UUID | None = None
    full_text: str | None = None
    update_status: Literal["unchanged", "changed", "not_in_active", "unknown"] = "unknown"
    active_edition_date: date | None = None


class RelatedQuoteOut(ApiModel):
    chunk_key: str
    quote: str


class FindingOut(ApiModel):
    id: uuid.UUID
    chunk_key: str = Field(examples=["3.2"], description="Номер пункта договора или 'document'")
    category: FindingCategory
    category_label: str = Field(examples=["Критическая"])
    status: FindingStatus
    origin: FindingOrigin
    title: str = Field("", description="Короткий заголовок замечания")
    contract_quote: str
    regulation: RegulationRef
    law_quote: str
    explanation: str
    recommendation: str = ""
    highlights: list[Highlight] = Field(default_factory=list)
    related_quotes: list[RelatedQuoteOut] = Field(
        default_factory=list, description="Цитаты всех связанных пунктов (противоречия)"
    )


class TechnicalIssue(ApiModel):
    """Технический сбой при проверке пункта. Отделён от юридических замечаний."""

    chunk_key: str
    message: str


class AnalysisSnapshotOut(ApiModel):
    """Public metadata of the stored run, not a replay request."""

    profile_id: uuid.UUID | None = None
    regulation_version_ids: list[uuid.UUID] = Field(default_factory=list)
    llm_provider: str = ""
    llm_model: str = ""
    embedding_model: str = ""
    reranker: str = ""
    prompt_hashes: dict[str, str] = Field(default_factory=dict)


class DocumentTypeCheckOut(ApiModel):
    """Сверка выбранного типа с видом документа по тексту."""

    status: str = Field(description="matched или confirmed_by_user")
    verified: bool = Field(description="Вид документа подтверждён по тексту")
    selected_type_id: str
    detected_kind: str | None = None
    detected_label: str = ""
    notice: str = Field("", description="Предупреждение для отчёта, если вид не подтверждён")


class ContextFactOut(ApiModel):
    name: str
    label: str
    value: str = Field(description="Значение или unknown")
    value_label: str = Field("", description="Подпись значения для показа")
    source: str = Field(description="text — из документа, user — уточнено, system — сервисом")
    quote: str = ""
    block_id: str | None = None


class PartyOut(ApiModel):
    designation: str
    role: str = Field(description="disclosing, receiving, both или unknown")
    quote: str = ""


class DocumentContextOut(ApiModel):
    """Контекст, по которому определялась применимость норм."""

    facts: list[ContextFactOut]
    parties: list[PartyOut] = Field(default_factory=list)
    clarifications: dict[str, str] = Field(
        default_factory=dict, description="Что указал пользователь — отдельно от найденного"
    )


class AnalysisResult(ApiModel):
    id: uuid.UUID
    status: AnalysisStatus
    filename: str
    document_type_id: str
    created_at: datetime
    finished_at: datetime | None = None
    is_partial: bool = Field(False, description="Проверены не все пункты (сбой модели)")
    summary: AnalysisSummary
    blocks: list[DocumentBlock]
    findings: list[FindingOut] = Field(description="Отсортированы: критические первыми")
    technical_issues: list[TechnicalIssue] = Field(default_factory=list)
    disclaimer: str = DISCLAIMER
    snapshot: AnalysisSnapshotOut | None = None
    type_check: DocumentTypeCheckOut | None = None
    extraction: ExtractionOut | None = None
    context: DocumentContextOut | None = None


class ReportFormat(str, Enum):
    PDF = "pdf"
    DOCX = "docx"


# ============================================================ нормативная база


class RegulationVersionOut(ApiModel):
    id: uuid.UUID
    source_id: str
    label: str = ""
    status: RegulationVersionStatus
    edition_date: date | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    chunks_count: int = 0
    embedding_model: str = ""
    error_message: str = ""
    uploaded_by_name: str = ""
    activated_at: datetime | None = None
    created_at: datetime


class RegulationSourceOut(ApiModel):
    id: str
    title: str
    source_url: str | None = None
    active_version_id: uuid.UUID | None = None
    versions: list[RegulationVersionOut] = Field(default_factory=list)


class RegulationChunkOut(ApiModel):
    id: uuid.UUID
    chunk_key: str
    article: str | None = None
    part: str | None = None
    title: str = ""
    text: str


# ============================================================ служебное


class HealthOut(ApiModel):
    status: Literal["ok"] = "ok"


class ReadyOut(ApiModel):
    status: Literal["ok", "degraded"]
    database: bool
    redis: bool
    llm_provider: str
    embedding_provider: str
    reranker: str
