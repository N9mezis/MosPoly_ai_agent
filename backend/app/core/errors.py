"""Единый формат ошибок API: {"error": {"code", "message", "details"}}. Сообщения — на русском (НФ-05)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class AppError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code:
            self.status_code = status_code
        self.details = details or {}


class NotFoundError(AppError):
    status_code = 404
    code = "not_found"


class ForbiddenError(AppError):
    status_code = 403
    code = "forbidden"


class UnauthorizedError(AppError):
    status_code = 401
    code = "unauthorized"


class ConflictError(AppError):
    status_code = 409
    code = "conflict"


def _body(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


_VALIDATION_MESSAGES = {
    "missing": "Поле обязательно",
    "string_type": "Ожидается текстовое значение",
    "int_type": "Ожидается целое число",
    "int_parsing": "Введите целое число",
    "float_type": "Ожидается числовое значение",
    "float_parsing": "Введите число",
    "bool_type": "Ожидается логическое значение",
    "bool_parsing": "Введите логическое значение",
    "list_type": "Ожидается список",
    "dict_type": "Ожидается объект",
    "enum": "Выберите допустимое значение",
    "extra_forbidden": "Лишнее поле",
    "json_invalid": "Некорректный JSON",
}

_VALIDATION_LIMITS = {
    "string_too_short": ("min_length", "Минимальная длина: {}"),
    "string_too_long": ("max_length", "Максимальная длина: {}"),
    "greater_than": ("gt", "Значение должно быть больше {}"),
    "greater_than_equal": ("ge", "Значение должно быть не меньше {}"),
    "less_than": ("lt", "Значение должно быть меньше {}"),
    "less_than_equal": ("le", "Значение должно быть не больше {}"),
}

_REQUEST_SOURCES = {"body", "query", "path", "header", "cookie"}


def normalize_validation_errors(errors: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    normalized = []
    for error in errors:
        error_type = error.get("type")
        location = error.get("loc", ())
        if location and location[0] in _REQUEST_SOURCES:
            location = location[1:]
        if error_type == "json_invalid":
            location = ()  # Здесь loc указывает позицию в JSON, а не поле.
        if error_type == "extra_forbidden":
            location = location[:-1]  # Имя лишнего поля пришло из запроса.

        message = _VALIDATION_MESSAGES.get(error_type, "Некорректное значение")
        if error_type in _VALIDATION_LIMITS:
            key, template = _VALIDATION_LIMITS[error_type]
            limit = (error.get("ctx") or {}).get(key)
            if type(limit) in (int, float):
                message = template.format(limit)

        normalized.append({"field": ".".join(map(str, location)), "message": message})
    return normalized


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(_: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(_body(exc.code, exc.message, exc.details), status_code=exc.status_code)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        message = exc.detail if isinstance(exc.detail, str) else "Ошибка запроса"
        return JSONResponse(_body(f"http_{exc.status_code}", message), status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            _body(
                "validation_error",
                "Некорректные параметры запроса",
                {"errors": normalize_validation_errors(exc.errors())},
            ),
            status_code=422,
        )
