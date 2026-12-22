import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import public_api


@pytest_asyncio.fixture
async def api_client():
    app = web.Application(client_max_size=2 * 1024 * 1024)
    public_api.install(app)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def valid_payload(**overrides):
    payload = {
        "channel_username": "partner_feed_alpha",
        "message_id": 84021,
        "date": "2026-12-22T10:30:00+00:00",
        "text": "Cargo from Tehran to Toronto.",
    }
    payload.update(overrides)
    return payload


@pytest.mark.asyncio
async def test_create_message_returns_created_response(api_client, monkeypatch):
    saved = {}

    class FakeMessageService:
        def save_external_message(self, **message):
            saved.update(message)
            return True

    monkeypatch.setattr(public_api, "MessageService", FakeMessageService)

    response = await api_client.post(
        "/api/v1/messages",
        json=valid_payload(sender_id=123456789, sender_username="@cargo_user"),
    )

    assert response.status == 201
    assert await response.json() == {
        "success": True,
        "created": True,
        "duplicate": False,
    }
    assert saved == {
        "channel_username": "partner_feed_alpha",
        "message_id": 84021,
        "date_str": "2026-12-22T10:30:00+00:00",
        "text": "Cargo from Tehran to Toronto.",
        "sender_id": 123456789,
        "sender_username": "cargo_user",
    }


@pytest.mark.asyncio
async def test_contact_fields_are_optional(api_client, monkeypatch):
    saved = {}

    class FakeMessageService:
        def save_external_message(self, **message):
            saved.update(message)
            return True

    monkeypatch.setattr(public_api, "MessageService", FakeMessageService)

    response = await api_client.post("/api/v1/messages", json=valid_payload())

    assert response.status == 201
    assert saved["sender_id"] is None
    assert saved["sender_username"] is None


@pytest.mark.asyncio
async def test_duplicate_returns_success_without_creating_again(api_client, monkeypatch):
    class FakeMessageService:
        def save_external_message(self, **message):
            return False

    monkeypatch.setattr(public_api, "MessageService", FakeMessageService)

    response = await api_client.post("/api/v1/messages", json=valid_payload())

    assert response.status == 200
    assert await response.json() == {
        "success": True,
        "created": False,
        "duplicate": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"channel_username": ""},
        {"message_id": 0},
        {"message_id": True},
        {"message_id": "84021"},
        {"date": "not-a-date"},
        {"date": "2026-12-22T10:30:00"},
        {"text": ""},
        {"text": None},
        {"sender_id": 0},
        {"sender_id": True},
        {"sender_id": "123456789"},
        {"sender_username": 123},
        {"sender_username": "@ab"},
        {"sender_username": "bad username"},
    ],
)
async def test_invalid_fields_return_bad_request(api_client, override):
    response = await api_client.post("/api/v1/messages", json=valid_payload(**override))
    assert response.status == 400
    assert (await response.json())["success"] is False


@pytest.mark.asyncio
async def test_endpoint_requires_json_content_type(api_client):
    response = await api_client.post(
        "/api/v1/messages",
        data='{"channel_username":"x"}',
        headers={"Content-Type": "text/plain"},
    )
    assert response.status == 415


@pytest.mark.asyncio
async def test_endpoint_does_not_require_authentication(api_client, monkeypatch):
    class FakeMessageService:
        def save_external_message(self, **message):
            return True

    monkeypatch.setattr(public_api, "MessageService", FakeMessageService)

    response = await api_client.post("/api/v1/messages", json=valid_payload())
    assert response.status == 201
