"""Профили проверки: изоляция NDA от трудового профиля и отказ от подстановки."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.analysis.analyzer import ContractAnalyzer
from app.documents.parser import parse_document
from app.domain.models import ContractChunk, ParsedDocument, RegulationChunk, TextBlock
from app.domain.profiles import (
    ProfileNotRegistered,
    employment,
    get_profile,
    latest_profile,
    list_profiles,
    nda,
)
from app.domain.rules import LAW_QUOTES
from app.knowledge.memory import KnowledgeBase
from app.knowledge.rerank import LLMListwiseReranker
from app.llm.client import OpenAICompatibleLLMClient
from app.llm.embeddings import HashingEmbedder
from app.llm.prompts import PromptsNotSelected, active_prompts, use_prompts
from tests.paths import REPO_ROOT

LABOR_CONTRACT = REPO_ROOT / "data" / "contracts" / "correct" / "correct_01_accountant.docx"

NDA_PARAGRAPHS = [
    "Соглашение о неразглашении",
    "1. Предмет соглашения",
    "1.1 Раскрывающая сторона передаёт Получающей стороне сведения о проекте, "
    "а Получающая сторона обязуется не разглашать их третьим лицам.",
    "2. Режим сведений",
    "2.1 Переданные сведения составляют коммерческую тайну Раскрывающей стороны.",
    "3. Прочие условия",
    "3.1 Ежегодный оплачиваемый отпуск составляет 14 календарных дней.",
]


def _document(paragraphs: list[str]) -> ParsedDocument:
    return ParsedDocument(
        filename="nda.docx",
        blocks=[
            TextBlock(block_id=f"p{index}", text=text) for index, text in enumerate(paragraphs)
        ],
    )


def _knowledge_base() -> KnowledgeBase:
    """Нормы обоих профилей сразу: правила NDA не должны трогать трудовые."""
    gk_quote = nda.LAW_QUOTES["nda_subject_undefined"][2]
    secret_quote = nda.LAW_QUOTES["nda_trade_secret_list_missing"][2]
    return KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="gk-432",
                source_id=nda.GK_RF,
                source_title="ГК РФ",
                article="432",
                text=f"1. {gk_quote} Существенными являются условия о предмете договора.",
            ),
            RegulationChunk(
                chunk_id="kt-10",
                source_id=nda.TRADE_SECRET_LAW,
                source_title="О коммерческой тайне",
                article="10",
                text=f"1. Меры по охране конфиденциальности информации включают: 1) {secret_quote};",
            ),
            RegulationChunk(
                chunk_id="tk-115",
                source_id="tk_rf",
                source_title="ТК РФ",
                article="115",
                text=LAW_QUOTES["115"],
            ),
        ],
        embedder=HashingEmbedder(),
    )


class RecordingLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.required_terms_calls = 0

    async def check_chunk(self, chunk, regulations):
        self.prompts.append(active_prompts().chunk_check)
        return []

    async def check_required_terms(self, chunks, regulations):
        self.required_terms_calls += 1
        return []


def test_registry_has_isolated_versioned_profiles() -> None:
    keys = {profile.key for profile in list_profiles()}
    assert {("employment-contract", 1), ("nda", 1)} <= keys
    assert get_profile("nda", 1) is nda.PROFILE
    assert latest_profile("employment-contract") is employment.PROFILE

    assert "tk_rf" not in nda.PROFILE.source_ids
    assert nda.PROFILE.rules is not employment.PROFILE.rules
    assert nda.PROFILE.prompts != employment.PROFILE.prompts
    assert "required_articles" not in nda.PROFILE.params
    assert not nda.PROFILE.active_by_default
    assert employment.PROFILE.params["required_articles"] == ["57", "100"]


@pytest.mark.parametrize(("document_type", "version"), [("nda", 99), ("service-contract", 1)])
def test_unknown_profile_is_not_substituted(document_type, version) -> None:
    with pytest.raises(ProfileNotRegistered):
        get_profile(document_type, version)
    if document_type == "service-contract":
        with pytest.raises(ProfileNotRegistered):
            latest_profile(document_type)


def test_nda_runs_only_its_own_rules_and_prompts() -> None:
    llm = RecordingLLM()
    analyzer = ContractAnalyzer(_knowledge_base(), llm, profile=nda.PROFILE, top_k=2)

    report = asyncio.run(analyzer.analyze_document(_document(NDA_PARAGRAPHS)))

    assert report.supported_document
    rule_ids = {result.rule_id for result in report.results if result.rule_id}
    assert rule_ids == {"nda_subject_undefined", "nda_trade_secret_list_missing"}
    assert all(
        result.regulation_chunk_id != "tk-115" for result in report.results if result.rule_id
    )
    assert llm.prompts and set(llm.prompts) == {nda.PROMPTS.chunk_check}
    assert llm.required_terms_calls == 0


def test_nda_rules_stay_silent_without_their_norms() -> None:
    knowledge_base = KnowledgeBase(
        chunks=[
            RegulationChunk(
                chunk_id="tk-115",
                source_id="tk_rf",
                source_title="ТК РФ",
                article="115",
                text=LAW_QUOTES["115"],
            )
        ],
        embedder=HashingEmbedder(),
    )
    analyzer = ContractAnalyzer(knowledge_base, RecordingLLM(), profile=nda.PROFILE, top_k=1)

    report = asyncio.run(analyzer.analyze_document(_document(NDA_PARAGRAPHS)))

    assert not [result for result in report.results if result.rule_id]


def test_defined_nda_has_no_subject_finding() -> None:
    paragraphs = [
        *NDA_PARAGRAPHS[:4],
        "1.2 Под конфиденциальной информацией понимаются сведения о клиентах и ценах.",
        "2.1 Перечень сведений, составляющих коммерческую тайну, приведён в пункте 1.2.",
    ]
    analyzer = ContractAnalyzer(_knowledge_base(), RecordingLLM(), profile=nda.PROFILE, top_k=1)

    report = asyncio.run(analyzer.analyze_document(_document(paragraphs)))

    assert report.supported_document
    assert not [result for result in report.results if result.rule_id]


def test_profiles_reject_documents_of_other_type() -> None:
    labor = parse_document(LABOR_CONTRACT)
    nda_analyzer = ContractAnalyzer(_knowledge_base(), RecordingLLM(), profile=nda.PROFILE, top_k=1)
    labor_analyzer = ContractAnalyzer(
        _knowledge_base(), RecordingLLM(), profile=employment.PROFILE, top_k=1
    )

    nda_report = asyncio.run(nda_analyzer.analyze_document(labor))
    labor_report = asyncio.run(labor_analyzer.analyze_document(_document(NDA_PARAGRAPHS)))

    assert not nda_report.supported_document
    assert nda_report.message == nda.PROFILE.mismatch_message
    assert not labor_report.supported_document
    assert labor_report.message == employment.PROFILE.mismatch_message


def test_llm_client_refuses_to_run_without_selected_profile() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("запрос к модели без профиля")

    client = OpenAICompatibleLLMClient(
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key="secret",
        transport=httpx.MockTransport(handler),
    )
    chunk = ContractChunk(chunk_id="1.1", text="Текст")

    with pytest.raises(PromptsNotSelected):
        asyncio.run(client.check_chunk(chunk, []))
    with use_prompts(nda.PROMPTS), pytest.raises(PromptsNotSelected):
        asyncio.run(client.check_required_terms([chunk], []))


def test_llm_client_sends_selected_profile_prompt() -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["messages"][0]["content"])
        answer = {"decision": "no_violation", "chunk_id": "1.1", "findings": []}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}]})

    client = OpenAICompatibleLLMClient(
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key="secret",
        transport=httpx.MockTransport(handler),
    )
    with use_prompts(nda.PROMPTS):
        asyncio.run(client.check_chunk(ContractChunk(chunk_id="1.1", text="Текст"), []))

    assert sent == [nda.PROMPTS.chunk_check]


def test_reranker_uses_selected_profile_prompt() -> None:
    class Completer:
        def __init__(self) -> None:
            self.system: list[str] = []

        async def complete_json(self, messages, response_format, *, purpose, max_tokens=None):
            self.system.append(messages[0]["content"])
            return '{"scores":[{"id":0,"relevance":3},{"id":1,"relevance":0}]}'

    completer = Completer()
    reranker = LLMListwiseReranker(completer)

    with use_prompts(nda.PROMPTS):
        scores = asyncio.run(reranker.rerank("пункт", ["a", "b"]))

    assert scores == [3.0, 0.0]
    assert completer.system == [nda.PROMPTS.rerank]
    with pytest.raises(PromptsNotSelected):
        asyncio.run(reranker.rerank("пункт", ["a", "b"]))
