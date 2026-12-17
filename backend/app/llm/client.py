from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import ValidationError

from app.domain.models import (
    CheckStatus,
    ContractChunk,
    LLMChunkResult,
    RequiredTermEvidence,
    RetrievedRegulation,
)
from app.llm.calllog import record_call
from app.llm.gigachat import (
    DEFAULT_AUTH_URL,
    DEFAULT_BASE_URL,
    GigaChatAuth,
    GigaChatError,
    GigaChatHTTP,
    build_ssl_context,
)
from app.llm.prompts import active_prompts, required_terms_prompts

FINDING_PROPERTIES = {
    "status": {"type": "string", "enum": ["violation"]},
    "source": {"type": "string"},
    "contract_quote": {"type": "string"},
    "law_quote": {"type": "string"},
    "comment": {"type": "string"},
    "recommendation": {"type": "string"},
}

CHUNK_RESPONSE_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["violation_found", "no_violation"],
            },
            "chunk_id": {"type": "string"},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": FINDING_PROPERTIES,
                    "required": list(FINDING_PROPERTIES),
                    "additionalProperties": False,
                },
            },
        },
        "required": ["decision", "chunk_id", "findings"],
        "additionalProperties": False,
    },
    "strict": True,
}


class LLMResponseFormatError(ValueError):
    """The model failed to return a result matching the expected JSON schema."""


class LLMClient(Protocol):
    async def check_chunk(
        self,
        chunk: ContractChunk,
        regulations: list[RetrievedRegulation],
    ) -> list[LLMChunkResult]:
        """Check one contract chunk against retrieved regulations."""

    async def check_required_terms(
        self,
        chunks: list[ContractChunk],
        regulations: list[RetrievedRegulation],
    ) -> list[RequiredTermEvidence] | None:
        """Extract evidence for required terms, or return None for an offline client."""


def _build_user_prompt(
    chunk: ContractChunk,
    regulations: list[RetrievedRegulation],
) -> str:
    regulation_context = "\n\n".join(
        (f"[НОРМА {index}]\nИсточник: {item.regulation.citation}\nТекст: {item.regulation.text}")
        for index, item in enumerate(regulations, start=1)
    )
    return (
        f"[ПУНКТ ДОГОВОРА]\n"
        f"ID: {chunk.chunk_id}\n"
        f"Текст: {chunk.text}\n\n"
        f"[НОРМАТИВНЫЕ ФРАГМЕНТЫ]\n{regulation_context}"
    )


def _build_required_terms_prompt(
    chunks: list[ContractChunk],
    regulations: list[RetrievedRegulation],
) -> str:
    contract_context = "\n\n".join(f"[ПУНКТ {chunk.chunk_id}]\n{chunk.text}" for chunk in chunks)
    regulation_context = "\n\n".join(
        (f"[НОРМА {index}]\nИсточник: {item.regulation.citation}\nТекст: {item.regulation.text}")
        for index, item in enumerate(regulations, start=1)
    )
    return f"[ДОГОВОР]\n{contract_context}\n\n[НОРМАТИВНЫЕ ФРАГМЕНТЫ]\n{regulation_context}"


def _extract_json(text: str) -> dict:
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as error:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("LLM не вернула JSON") from error
        return json.loads(cleaned[start : end + 1])


def _parse_results(
    content: str,
    chunk_id: str,
    *,
    use_decision: bool = False,
) -> list[LLMChunkResult]:
    try:
        payload = _extract_json(content)
        if not isinstance(payload, dict):
            raise ValueError("Верхний уровень ответа должен быть объектом")
        raw_findings = payload.get("findings")
        if raw_findings is None:
            # Backward compatibility with providers that still return one finding.
            raw_findings = [payload]
        if not isinstance(raw_findings, list):
            raise ValueError("Поле findings должно быть массивом")
        if use_decision:
            decision = payload.get("decision")
            # Providers without JSON-schema support may omit the new field; retain
            # compatibility while still enforcing it whenever it is returned.
            if decision == "no_violation":
                return []
            if decision == "violation_found" and not raw_findings:
                raise ValueError("decision=violation_found требует хотя бы один finding")
            if decision not in {None, "no_violation", "violation_found"}:
                raise ValueError("Неизвестное значение decision")
        results: list[LLMChunkResult] = []
        for raw_finding in raw_findings:
            if not isinstance(raw_finding, dict):
                raise ValueError("Элемент findings должен быть объектом")
            if raw_finding.get("status") == CheckStatus.ERROR:
                raise ValueError("Статус error зарезервирован для внутренних ошибок")
            results.append(LLMChunkResult.model_validate({**raw_finding, "chunk_id": chunk_id}))
    except (json.JSONDecodeError, ValidationError, ValueError, TypeError, KeyError) as error:
        raise LLMResponseFormatError(
            "Ответ LLM не соответствует ожидаемому JSON-формату"
        ) from error
    return results


def _parse_required_terms(content: str) -> list[RequiredTermEvidence]:
    try:
        payload = _extract_json(content)
        if not isinstance(payload, dict) or not isinstance(payload.get("terms"), list):
            raise ValueError("Поле terms должно быть массивом")
        return [RequiredTermEvidence.model_validate(term) for term in payload["terms"]]
    except (TypeError, ValueError, ValidationError) as error:
        raise LLMResponseFormatError("Не удалось разобрать условия договора") from error


def _repair_messages(
    messages: list[dict[str, str]],
    content: str,
    prompt: str,
) -> list[dict[str, str]]:
    return [
        *messages,
        {"role": "assistant", "content": content},
        {"role": "user", "content": prompt},
    ]


class MockLLMClient:
    async def check_chunk(
        self,
        chunk: ContractChunk,
        regulations: list[RetrievedRegulation],
    ) -> list[LLMChunkResult]:
        source = regulations[0].regulation.citation if regulations else ""
        return [
            LLMChunkResult(
                chunk_id=chunk.chunk_id,
                status=CheckStatus.NOT_APPLICABLE,
                source=source,
                comment="Mock-режим: проверка через LLM не выполнялась.",
            )
        ]

    async def check_required_terms(
        self,
        chunks: list[ContractChunk],
        regulations: list[RetrievedRegulation],
    ) -> list[RequiredTermEvidence] | None:
        return None


class OpenAICompatibleLLMClient:
    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str,
        timeout_seconds: float = 60.0,
        temperature: float = 0.0,
        max_output_tokens: int = 900,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url or not model or not api_key:
            raise ValueError("Для LLM нужны LLM_BASE_URL, LLM_MODEL и LLM_API_KEY")
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._model = model
        self.provider = "openai_compatible"
        self.model_name = model
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._transport = transport

    async def _post_json(
        self, payload: dict, headers: dict[str, str], *, purpose: str = "chunk_check"
    ) -> dict:
        for attempt in range(3):
            started = time.monotonic()
            try:
                async with httpx.AsyncClient(
                    timeout=self._timeout, transport=self._transport
                ) as client:
                    response = await client.post(self._url, json=payload, headers=headers)
                latency = int((time.monotonic() - started) * 1000)
                if response.status_code in {429, 500, 502, 503, 504}:
                    record_call(
                        purpose,
                        self.provider,
                        self.model_name,
                        attempt + 1,
                        latency,
                        response.status_code,
                        "rate_limited" if response.status_code == 429 else "error",
                    )
                    if attempt < 2:
                        await asyncio.sleep(0.05 * (2**attempt))
                        continue
                response.raise_for_status()
                data = response.json()
                usage = data.get("usage") or {}
                record_call(
                    purpose,
                    self.provider,
                    self.model_name,
                    attempt + 1,
                    latency,
                    response.status_code,
                    "ok",
                    prompt_tokens=usage.get("prompt_tokens"),
                    completion_tokens=usage.get("completion_tokens"),
                )
                return data
            except (httpx.TimeoutException, httpx.TransportError) as error:
                record_call(
                    purpose,
                    self.provider,
                    self.model_name,
                    attempt + 1,
                    int((time.monotonic() - started) * 1000),
                    None,
                    "timeout" if isinstance(error, httpx.TimeoutException) else "error",
                    type(error).__name__,
                )
                if attempt >= 1:
                    raise
                await asyncio.sleep(0.05)
        raise RuntimeError("Не удалось выполнить запрос к LLM")

    async def check_chunk(
        self,
        chunk: ContractChunk,
        regulations: list[RetrievedRegulation],
    ) -> list[LLMChunkResult]:
        prompts = active_prompts()
        messages = [
            {"role": "system", "content": prompts.chunk_check},
            {"role": "user", "content": _build_user_prompt(chunk, regulations)},
        ]
        payload = {
            "model": self._model,
            "temperature": self._temperature,
            "max_tokens": self._max_output_tokens,
            "messages": messages,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        data = await self._post_json(payload, headers)
        content = data["choices"][0]["message"]["content"]
        try:
            return _parse_results(content, chunk.chunk_id, use_decision=True)
        except LLMResponseFormatError:
            payload["messages"] = _repair_messages(messages, content, prompts.chunk_repair)
            data = await self._post_json(payload, headers)
            repaired_content = data["choices"][0]["message"]["content"]
            try:
                return _parse_results(
                    repaired_content,
                    chunk.chunk_id,
                    use_decision=True,
                )
            except LLMResponseFormatError as error:
                raise LLMResponseFormatError(
                    "LLM дважды вернула ответ в некорректном JSON-формате"
                ) from error

    async def check_required_terms(
        self,
        chunks: list[ContractChunk],
        regulations: list[RetrievedRegulation],
    ) -> list[RequiredTermEvidence]:
        system_prompt, repair_prompt = required_terms_prompts()
        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": _build_required_terms_prompt(chunks, regulations),
            },
        ]
        payload = {
            "model": self._model,
            "temperature": self._temperature,
            "max_tokens": self._max_output_tokens,
            "messages": messages,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        content = (await self._post_json(payload, headers, purpose="required_terms"))["choices"][0][
            "message"
        ]["content"]
        try:
            return _parse_required_terms(content)
        except LLMResponseFormatError:
            payload["messages"] = _repair_messages(messages, content, repair_prompt)
            repaired_content = (await self._post_json(payload, headers, purpose="required_terms"))[
                "choices"
            ][0]["message"]["content"]
            try:
                return _parse_required_terms(repaired_content)
            except LLMResponseFormatError as error:
                raise LLMResponseFormatError(
                    "LLM дважды вернула проверку полноты в некорректном формате"
                ) from error


class GigaChatLLMClient:
    """Клиент GigaChat Chat Completions поверх `GigaChatHTTP` (свой ключ и кеш токена)."""

    def __init__(
        self,
        credentials: str = "",
        scope: str = "GIGACHAT_API_PERS",
        model: str = "GigaChat-2",
        base_url: str = DEFAULT_BASE_URL,
        auth_url: str = DEFAULT_AUTH_URL,
        timeout_seconds: float = 60.0,
        temperature: float = 0.01,
        max_output_tokens: int = 900,
        verify_ssl: bool = True,
        ca_bundle_file: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        http: GigaChatHTTP | None = None,
    ) -> None:
        if http is None:
            if not credentials:
                raise ValueError("Для GigaChat нужен GIGACHAT_LLM_CREDENTIALS")
            http = GigaChatHTTP(
                GigaChatAuth(credentials, scope=scope, auth_url=auth_url),
                base_url=base_url,
                timeout_seconds=timeout_seconds,
                verify=build_ssl_context(verify_ssl, ca_bundle_file),
                transport=transport,
            )
        self._http = http
        self.model_name = model
        self.provider = "gigachat"
        self._temperature = temperature
        self._max_output_tokens = max_output_tokens
        self._supports_json_schema: bool | None = None

    async def _post_chat(self, payload: dict, purpose: str) -> httpx.Response:
        return await self._http.request(
            "POST", "chat/completions", json=payload, purpose=purpose, model=self.model_name
        )

    async def _chat_content(self, payload: dict, purpose: str) -> str:
        request_payload = dict(payload)
        if self._supports_json_schema is False:
            request_payload.pop("response_format", None)
        started = time.monotonic()
        response = await self._post_chat(request_payload, purpose)
        if response.status_code in {400, 422} and "response_format" in request_payload:
            self._supports_json_schema = False
            request_payload.pop("response_format", None)
            response = await self._post_chat(request_payload, purpose)
        latency = int((time.monotonic() - started) * 1000)
        if response.status_code >= 400:
            record_call(
                purpose,
                self.provider,
                self.model_name,
                1,
                latency,
                response.status_code,
                "error",
                f"HTTP {response.status_code}",
            )
            raise GigaChatError(
                f"GigaChat вернул HTTP {response.status_code}", status_code=response.status_code
            )
        used_schema = "response_format" in request_payload
        if used_schema:
            self._supports_json_schema = True
        data = response.json()
        usage = data.get("usage") or {}
        record_call(
            purpose,
            self.provider,
            self.model_name,
            1,
            latency,
            response.status_code,
            "ok",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            used_json_schema=used_schema,
        )
        try:
            content = str(data["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError) as error:
            raise LLMResponseFormatError("GigaChat вернул ответ без текста результата") from error
        if not content.strip() and used_schema:
            # На длинном контексте GigaChat в режиме json_schema иногда отдаёт пустой ответ
            # (finish_reason=stop). Повторяем этот запрос без схемы: формат держит промпт,
            # а разбор и валидацию делает _parse_results.
            fallback = dict(request_payload)
            fallback.pop("response_format", None)
            return await self._chat_content_plain(fallback, purpose)
        return content

    async def _chat_content_plain(self, payload: dict, purpose: str) -> str:
        started = time.monotonic()
        response = await self._post_chat(payload, purpose)
        latency = int((time.monotonic() - started) * 1000)
        if response.status_code >= 400:
            record_call(
                purpose,
                self.provider,
                self.model_name,
                2,
                latency,
                response.status_code,
                "error",
                f"HTTP {response.status_code}",
            )
            raise GigaChatError(
                f"GigaChat вернул HTTP {response.status_code}", status_code=response.status_code
            )
        data = response.json()
        usage = data.get("usage") or {}
        record_call(
            purpose,
            self.provider,
            self.model_name,
            2,
            latency,
            response.status_code,
            "ok_without_schema",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )
        try:
            return str(data["choices"][0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError) as error:
            raise LLMResponseFormatError("GigaChat вернул ответ без текста результата") from error

    async def complete_json(
        self,
        messages: list[dict[str, str]],
        response_format: dict | None,
        *,
        purpose: str,
        max_tokens: int | None = None,
    ) -> str:
        """Общий вызов для вспомогательных задач (например, реранкера)."""
        payload: dict = {
            "model": self.model_name,
            "temperature": self._temperature,
            "max_tokens": max_tokens or self._max_output_tokens,
            "stream": False,
            "messages": messages,
        }
        if response_format:
            payload["response_format"] = response_format
        return await self._chat_content(payload, purpose)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def check_connection(self) -> list[str]:
        return await self._http.list_models()

    async def check_chunk(
        self,
        chunk: ContractChunk,
        regulations: list[RetrievedRegulation],
    ) -> list[LLMChunkResult]:
        prompts = active_prompts()
        messages = [
            {"role": "system", "content": prompts.chunk_check},
            {"role": "user", "content": _build_user_prompt(chunk, regulations)},
        ]
        payload = {
            "model": self.model_name,
            "temperature": self._temperature,
            "max_tokens": self._max_output_tokens,
            "stream": False,
            "response_format": CHUNK_RESPONSE_FORMAT,
            "messages": messages,
        }
        content = await self._chat_content(payload, "chunk_check")
        try:
            return _parse_results(content, chunk.chunk_id, use_decision=True)
        except LLMResponseFormatError:
            record_call("chunk_check", self.provider, self.model_name, 1, None, 200, "schema_error")
            payload["messages"] = _repair_messages(messages, content, prompts.chunk_repair)
            repaired_content = await self._chat_content(payload, "chunk_check")
            try:
                return _parse_results(repaired_content, chunk.chunk_id, use_decision=True)
            except LLMResponseFormatError as error:
                record_call(
                    "chunk_check", self.provider, self.model_name, 2, None, 200, "schema_error"
                )
                raise LLMResponseFormatError(
                    "GigaChat дважды вернул ответ в некорректном JSON-формате"
                ) from error

    async def check_required_terms(
        self,
        chunks: list[ContractChunk],
        regulations: list[RetrievedRegulation],
    ) -> list[RequiredTermEvidence]:
        system_prompt, repair_prompt = required_terms_prompts()
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": _build_required_terms_prompt(chunks, regulations)},
        ]
        payload = {
            "model": self.model_name,
            "temperature": self._temperature,
            "max_tokens": self._max_output_tokens,
            "stream": False,
            "messages": messages,
        }
        content = await self._chat_content(payload, "required_terms")
        try:
            return _parse_required_terms(content)
        except LLMResponseFormatError:
            record_call(
                "required_terms", self.provider, self.model_name, 1, None, 200, "schema_error"
            )
            payload["messages"] = _repair_messages(messages, content, repair_prompt)
            repaired_content = await self._chat_content(payload, "required_terms")
            try:
                return _parse_required_terms(repaired_content)
            except LLMResponseFormatError as error:
                raise LLMResponseFormatError(
                    "GigaChat дважды вернул проверку полноты в некорректном формате"
                ) from error
