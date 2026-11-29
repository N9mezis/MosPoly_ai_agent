import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from app.core.errors import install_error_handlers, normalize_validation_errors


class Payload(BaseModel):
    email: str
    count: int = Field(ge=1)


@pytest.fixture
def validation_client():
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/validate")
    def validate(payload: Payload):
        return payload

    with TestClient(app) as client:
        yield client


def test_validation_response_is_localized_and_does_not_return_input(validation_client):
    response = validation_client.post("/validate", json={"count": "private-input"})

    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "validation_error",
            "message": "Некорректные параметры запроса",
            "details": {
                "errors": [
                    {"field": "email", "message": "Поле обязательно"},
                    {"field": "count", "message": "Введите целое число"},
                ],
            },
        },
    }


def test_invalid_json_does_not_report_offset_as_field(validation_client):
    response = validation_client.post(
        "/validate", content="{", headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 422
    assert response.json()["error"]["details"]["errors"] == [
        {"field": "", "message": "Некорректный JSON"},
    ]


def test_unknown_error_preserves_nested_field_but_hides_internal_details():
    assert normalize_validation_errors([
        {
            "type": "custom_error",
            "loc": ("body", "items", 0, "body"),
            "msg": "Internal message",
            "input": "private-input",
            "ctx": {"error": ValueError("private-input")},
            "url": "https://example.com/errors/custom_error",
        },
    ]) == [{"field": "items.0.body", "message": "Некорректное значение"}]


def test_numeric_constraint_has_localized_message(validation_client):
    response = validation_client.post("/validate", json={"email": "a@example.com", "count": 0})

    assert response.status_code == 422
    assert response.json()["error"]["details"]["errors"] == [
        {"field": "count", "message": "Значение должно быть не меньше 1"},
    ]


def test_extra_field_does_not_echo_user_supplied_key():
    assert normalize_validation_errors([
        {"type": "extra_forbidden", "loc": ("body", "profile", "private-key")},
    ]) == [{"field": "profile", "message": "Лишнее поле"}]
