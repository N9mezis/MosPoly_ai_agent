"""`python -m app.cli evaluate` — точность и полнота замечаний на размеченных договорах.

Использует активную нормативку из БД и текущие настройки LLM/эмбеддингов/реранкера.
`--rules-only` — без обращения к LLM (mock), квота не тратится.
Результаты: evals/results[-rules]/*.md, summary.json и строка в eval_runs.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.analysis.analyzer import ContractAnalyzer
from app.analysis.service import active_profile
from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.models import EvalRun
from app.knowledge.embedding_cache import CachedEmbedder
from app.knowledge.retrieval import HybridRetriever, RetrievalSettings
from app.llm.calllog import start_call_log, stop_call_log
from app.llm.client import MockLLMClient
from app.llm.factory import build_embedder, build_llm_client, build_reranker

from .evaluation import load_dataset, run_evaluation

DEMO_DATASET = Path("evals/demo_cases.json")


def git_commit() -> str:
    try:
        return subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
    except Exception:
        return ""


class ProfileNotActive(SystemExit):
    def __init__(self, document_type_id: str) -> None:
        super().__init__(
            f"Нет активной принятой версии профиля «{document_type_id}»: оценка не запускается."
        )


async def build_retriever(
    sessionmaker, settings, *, document_type_id: str, with_reranker: bool = True
):
    """Поиск по источникам активного профиля типа документа и сам профиль."""
    async with sessionmaker() as session:
        found = await active_profile(session, document_type_id)
    if found is None:
        raise ProfileNotActive(document_type_id)
    profile, definition = found
    params = dict(profile.params)
    retrieval_settings = RetrievalSettings.from_params(params, settings)
    retriever = HybridRetriever(
        sessionmaker,
        CachedEmbedder(build_embedder(settings), sessionmaker),
        settings=retrieval_settings,
        reranker=build_reranker(settings) if with_reranker else None,
    )
    await retriever.load(profile_id=profile.id)
    return retriever, params, definition


async def run_findings_eval(
    *,
    rules_only: bool,
    cases: list[str],
    document_type_id: str = "employment-contract",
    dataset_path: Path = DEMO_DATASET,
    output_dir: Path | None = None,
) -> None:
    settings = get_settings()
    dataset_path = settings.resolve_path(dataset_path)
    dataset = load_dataset(dataset_path)
    if output_dir is None:
        output_dir = Path("evals/results-rules" if rules_only else "evals/results")
        if dataset_path != settings.resolve_path(DEMO_DATASET):
            output_dir /= dataset_path.stem
    output = settings.resolve_path(output_dir)
    sessionmaker = get_sessionmaker()
    retriever, params, definition = await build_retriever(
        sessionmaker, settings, document_type_id=document_type_id
    )
    llm = MockLLMClient() if rules_only else build_llm_client(settings)
    analyzer = ContractAnalyzer(
        retriever,
        llm,
        profile=definition,
        params=params,
        top_k=retriever.settings.top_k,
        max_parallel=settings.llm_max_parallel,
    )
    log, token = start_call_log()
    try:
        summary = await run_evaluation(
            analyzer,
            dataset,
            settings.resolve_path(Path("data/contracts")),
            output,
            set(cases) or None,
        )
    finally:
        stop_call_log(token)

    tokens = sum((r.prompt_tokens or 0) + (r.completion_tokens or 0) for r in log.records)
    metrics = {
        "precision": summary.precision,
        "recall": summary.recall,
        "matched": summary.matched_findings,
        "expected": summary.expected_findings,
        "detected": summary.detected_findings,
        "processing_errors": summary.processing_errors,
        "llm_calls": len(log.records),
        "tokens": tokens,
    }
    async with sessionmaker() as session:
        session.add(
            EvalRun(
                kind="findings",
                dataset=dataset_path.stem,
                mode="rules_only" if rules_only else "full",
                config={
                    "document_type_id": definition.document_type_id,
                    "profile_version": definition.version,
                    "llm_provider": "mock" if rules_only else settings.llm_provider,
                    "llm_model": getattr(llm, "model_name", ""),
                    "embedding_model": retriever._embedder.model_name,
                    "reranker": settings.reranker,
                    "cases": summary.cases_total,
                },
                metrics=metrics,
                git_commit=git_commit(),
            )
        )
        await session.commit()

    def fmt(value):
        return "—" if value is None else f"{value:.3f}"

    print(f"Договоров: {summary.cases_total}")
    print(
        f"Ожидалось замечаний: {summary.expected_findings}, выдано: {summary.detected_findings}, "
        f"совпало: {summary.matched_findings}"
    )
    print(f"Precision: {fmt(summary.precision)}   Recall: {fmt(summary.recall)}")
    print(
        f"Технических ошибок: {summary.processing_errors}; вызовов LLM: {len(log.records)}, "
        f"токенов: {tokens}"
    )
    print(f"Отчёты: {output}")
