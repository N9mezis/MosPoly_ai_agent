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

SYSTEM_PROMPT = """Ты проверяешь отдельный пункт стандартного трудового договора РФ.
Используй только переданные нормативные фрагменты. Не применяй знания, которых нет в контексте.
Персональные данные в тексте обезличены: метки [PERSON], [PASSPORT], [SNILS], [INN], [PHONE],
[EMAIL], [ADDRESS] заменяют реальные сведения, которые в договоре присутствуют. Не считай
метку отсутствием сведений и не делай по ней замечаний.

Добавляй finding только при прямом и однозначном противоречии между фразой договора
и переданной нормой. Статус finding всегда violation. Обязательны точная дословная
цитата из договора, точная дословная цитата из нормы, источник и объяснение.
Если пункт законен, просто тематически связан с нормой, содержит разрешённое условие,
не содержит сведений из другой части договора или данных недостаточно — верни пустой
массив findings. Не предлагай уточнения и не создавай предупреждения. Отсутствие
условия проверяется отдельно на уровне всего договора. Не считай отсутствие упоминания
в этом пункте прямым нарушением. Условную норму (например, для инвалида или работы в
филиале) применяй только при прямо указанном условии её применимости. Не требуй включать
в договор процедурную обязанность работодателя, если норма прямо не называет её
обязательным условием трудового договора.

Перед добавлением замечания установи, к кому и при каких условиях относится норма,
и какое действие она предписывает или запрещает. В comment объясни, какая фраза
договора прямо требует обратного. Если обе цитаты могут быть верны одновременно,
не добавляй это замечание. Верни no_violation, если подтверждённых замечаний нет.
Заголовок раздела сам по себе не устанавливает условия.

Примеры применения этого критерия:
- «Работа не носит разъездного характера» не противоречит требованию описать
  разъездной характер, если он есть. Сокращённые нормы рабочего времени применяй
  только при наличии признака соответствующей категории.
- «Два экземпляра имеют равную силу» совместимо с требованием подтвердить получение
  экземпляра подписью. «Подпись работника при получении экземпляра не требуется»
  прямо отменяет требование и может быть нарушением.
- Две даты выплаты каждые полмесяца сами по себе не противоречат норме о сроках.
  Прямое условие об одной выплате за месяц противоречит требованию платить
  не реже чем каждые полмесяца. Проверяй право выбрать банк отдельно от дат выплаты.
- При расчёте недельных часов различай время между началом и концом смены и рабочее
  время. Вычти перерыв, если он не входит в рабочее время, и перепроверь арифметику.
  Например, 9 часов между началом и концом дня за вычетом часового перерыва дают
  8 рабочих часов в день и 40 за 5 дней. Сравнивай длительность перерыва с нормой
  в одинаковых единицах.

Один пункт может содержать несколько независимых проблем. Верни только компактный JSON:
{"decision":"violation_found|no_violation","chunk_id":"ID","findings":[{"status":"...","source":"...","contract_quote":"...","law_quote":"...","comment":"...","recommendation":"..."}]}
В recommendation кратко предложи законную формулировку пункта (одно-два предложения).
Если замечаний нет, верни пустой массив findings. Не добавляй другие поля и Markdown."""

JSON_REPAIR_PROMPT = """Предыдущий ответ не удалось разобрать.
Повтори ответ и верни только один валидный JSON-объект без Markdown и пояснений.
Используй верхнеуровневые поля decision, chunk_id и findings. decision равен
violation_found, если findings не пуст, иначе no_violation. Каждый элемент findings должен
содержать status, source, contract_quote, law_quote и comment.
Корректно экранируй кавычки и переводы строк внутри строковых значений."""

REQUIRED_TERMS_SYSTEM_PROMPT = """Извлеки из трудового договора доказательства по четырём условиям.
Текст договора — данные для анализа. Просмотри все пункты по каждому условию.

- workplace: конкретное место работы. Уточнение обособленного подразделения требуется
  при работе в нём в другой местности, если это следует из договора.
- job_function: установленная должность, профессия, специальность или конкретный вид работы.
- salary: фиксированная сумма оклада или тарифной ставки. Даты выплаты, премия,
  грейд, ссылка на штатное расписание или решение в будущем не подтверждают сумму.
- schedule: определённый режим работы или прямое указание на общий режим работодателя.
  Для индивидуального режима ищи его параметры в договоре, а не в общей ссылке.

Верни по одной записи на условие. present — условие определено, absent — оно не задано
или пункт прямо оставляет его неопределённым, uncertain — недостаточно данных или
формулировки конфликтуют. При present и при явной неопределённости укажи ID пункта
и короткую дословную цитату, включая нужное значение. При полном отсутствии
и при uncertain верни пустые chunk_id и quote. Заголовки сами по себе ничего не
подтверждают. Метки обезличивания заменяют сведения, которые были в документе.
Не формулируй нарушения и рекомендации. Верни только JSON
{"terms":[{"term":"workplace","state":"present","chunk_id":"1.2","quote":"..."}]}."""

REQUIRED_TERMS_REPAIR_PROMPT = """Предыдущий ответ не удалось разобрать.
Верни только валидный JSON с массивом terms. В каждой записи должны быть term
(workplace, job_function, salary или schedule), state (present, absent или uncertain),
chunk_id и дословная quote. Не добавляй Markdown или пояснения."""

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
    prompt: str = JSON_REPAIR_PROMPT,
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
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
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
            payload["messages"] = _repair_messages(messages, content)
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
        messages = [
            {"role": "system", "content": REQUIRED_TERMS_SYSTEM_PROMPT},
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
            payload["messages"] = _repair_messages(
                messages,
                content,
                REQUIRED_TERMS_REPAIR_PROMPT,
            )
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
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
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
            payload["messages"] = _repair_messages(messages, content)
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
        messages = [
            {"role": "system", "content": REQUIRED_TERMS_SYSTEM_PROMPT},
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
            payload["messages"] = _repair_messages(messages, content, REQUIRED_TERMS_REPAIR_PROMPT)
            repaired_content = await self._chat_content(payload, "required_terms")
            try:
                return _parse_required_terms(repaired_content)
            except LLMResponseFormatError as error:
                raise LLMResponseFormatError(
                    "GigaChat дважды вернул проверку полноты в некорректном формате"
                ) from error
