from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field, field_validator


class CheckStatus(StrEnum):
    OK = "ok"
    WARNING = "warning"
    VIOLATION = "violation"
    NOT_APPLICABLE = "not_applicable"
    ERROR = "error"


class RequiredTerm(StrEnum):
    WORKPLACE = "workplace"
    JOB_FUNCTION = "job_function"
    SALARY = "salary"
    SCHEDULE = "schedule"


class RequiredTermState(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    UNCERTAIN = "uncertain"


class RequiredTermEvidence(BaseModel):
    term: RequiredTerm
    state: RequiredTermState
    chunk_id: str
    quote: str


class BlockKind(StrEnum):
    PARAGRAPH = "paragraph"
    TABLE_ROW = "table_row"


class TextBlock(BaseModel):
    block_id: str
    text: str
    page_number: int | None = None
    kind: BlockKind = BlockKind.PARAGRAPH
    # Номер приложения («1», «А»), к которому относится блок; None — основной текст.
    annex: str | None = None


class AnnexInfo(BaseModel):
    annex_id: str
    title: str
    first_block_id: str
    blocks: int
    # Заголовок приложения прямо называет основной документ («… к Соглашению …»).
    bound_to_main: bool = False


class AnnexReference(BaseModel):
    annex_id: str
    block_id: str
    quote: str


class ExtractionReport(BaseModel):
    """Полнота извлечения текста: что прочитано, что нет и почему."""

    pages_total: int | None = None
    pages_without_text: list[int] = Field(default_factory=list)
    paragraphs: int = 0
    tables: int = 0
    table_rows: int = 0
    images: int = 0
    characters: int = 0
    annexes: list[AnnexInfo] = Field(default_factory=list)
    annex_references: list[AnnexReference] = Field(default_factory=list)
    missing_annexes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return not self.pages_without_text and not self.missing_annexes


class ParsedDocument(BaseModel):
    filename: str
    blocks: list[TextBlock]
    extraction: ExtractionReport | None = None


class ContractChunk(BaseModel):
    chunk_id: str
    text: str
    block_ids: list[str] = Field(default_factory=list)
    page_numbers: list[int] = Field(default_factory=list)


class RegulationChunk(BaseModel):
    chunk_id: str
    source_id: str
    source_title: str
    article: str | None = None
    part: str | None = None
    title: str = ""
    text: str
    db_id: str | None = None
    source_url: str | None = None
    edition_date: str | None = None
    effective_from: str | None = None
    effective_to: str | None = None

    @property
    def citation(self) -> str:
        if self.article:
            return f"{self.source_title}, статья {self.article}"
        return self.source_title


class RetrievedRegulation(BaseModel):
    regulation: RegulationChunk
    similarity_score: float
    # Диагностика поиска: ранги и скоры каналов (dense/lexical/hints), rrf, rerank.
    trace: dict = Field(default_factory=dict)


class LLMChunkResult(BaseModel):
    chunk_id: str
    status: CheckStatus
    source: str = ""
    contract_quote: str = ""
    law_quote: str = ""
    comment: str = ""
    recommendation: str = ""

    @field_validator("source", "contract_quote", "law_quote", "comment", "recommendation")
    @classmethod
    def normalize_text(cls, value: str) -> str:
        return " ".join(value.split())


class RelatedQuote(BaseModel):
    """Цитата одного из пунктов, связанных замечанием (например, противоречием)."""

    chunk_id: str
    block_id: str | None = None
    quote: str


class ChunkCheckResult(LLMChunkResult):
    retrieval_score: float | None = None
    validation_notes: list[str] = Field(default_factory=list)
    # Происхождение: rule | rule_required | llm_chunk | llm_document
    origin: str = "llm_chunk"
    rule_id: str | None = None
    # Нормативный фрагмент, которым подтверждена цитата нормы (chunk_id RegulationChunk).
    regulation_chunk_id: str | None = None
    # Все связанные цитаты — у межпунктовых противоречий их несколько.
    related_quotes: list[RelatedQuote] = Field(default_factory=list)


class AnalysisReport(BaseModel):
    filename: str
    supported_document: bool
    message: str
    chunks_total: int = 0
    results: list[ChunkCheckResult] = Field(default_factory=list)
    markdown: str = ""
    # Для сохранения в БД (заполняется конвейером): обезличенные блоки и пункты,
    # а также поисковая выдача по каждому пункту.
    blocks: list[TextBlock] = Field(default_factory=list)
    chunks: list[ContractChunk] = Field(default_factory=list)
    retrievals: dict[str, list[RetrievedRegulation]] = Field(default_factory=dict)
