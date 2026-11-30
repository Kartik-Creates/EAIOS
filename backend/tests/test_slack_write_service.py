"""Tests for slack_write_service.send_slack_message() — only ever called
after the user has confirmed a proposed message via the pending-action flow.
"""
import uuid

import pytest

from app.core.security import encrypt_token, get_password_hash
from app.models.oauth_token import OAuthToken
from app.models.user import User
from app.services.slack_write_service import send_slack_message


async def _create_test_user(db_session, email: str) -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=email,
        full_name=f"Test {email.split('@')[0]}",
        hashed_password=get_password_hash("securepassword"),
        is_active=True,
        is_superuser=False,
        role="employee",
        token_version=0,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _add_oauth_token(db_session, user_id: str, provider: str, scopes: str):
    tok = OAuthToken(
        user_id=user_id,
        provider=provider,
        access_token_encrypted=encrypt_token(f"mock-token-{user_id}"),
        scopes=scopes,
    )
    db_session.add(tok)
    await db_session.commit()


_WRITE_SCOPE = "channels:read channels:history chat:write"
_READONLY_SCOPE = "channels:read channels:history"


@pytest.mark.asyncio
async def test_send_slack_message_rejects_empty_channel_before_any_network_call(db_session, monkeypatch):
    user = await _create_test_user(db_session, "slacksender1@example.com")

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must not make any HTTP call with an empty channel")

    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)
    monkeypatch.setattr("httpx.AsyncClient.get", fail_if_called)

    res = await send_slack_message(db_session, user, "", "hello team")
    assert res.success is False
    assert "channel" in res.error.lower()


@pytest.mark.asyncio
async def test_send_slack_message_rejects_empty_text_before_any_network_call(db_session, monkeypatch):
    user = await _create_test_user(db_session, "slacksender2@example.com")

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must not make any HTTP call with empty text")

    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)
    monkeypatch.setattr("httpx.AsyncClient.get", fail_if_called)

    res = await send_slack_message(db_session, user, "general", "")
    assert res.success is False
    assert "text" in res.error.lower()


@pytest.mark.asyncio
async def test_send_slack_message_not_connected(db_session):
    user = await _create_test_user(db_session, "slacksender3@example.com")

    res = await send_slack_message(db_session, user, "general", "hello team")
    assert res.connected is False
    assert res.success is False


@pytest.mark.asyncio
async def test_send_slack_message_readonly_token_cannot_send(db_session):
    """Regression: a Slack connection with only read scope (every existing
    connection before this feature) must not be allowed to attempt sending."""
    user = await _create_test_user(db_session, "slacksender4@example.com")
    await _add_oauth_token(db_session, user.id, "slack", _READONLY_SCOPE)

    res = await send_slack_message(db_session, user, "general", "hello team")
    assert res.connected is False
    assert res.success is False
    assert "reconnect" in res.error.lower()


@pytest.mark.asyncio
async def test_send_slack_message_success_resolves_channel_and_posts(db_session, monkeypatch):
    user = await _create_test_user(db_session, "slacksender5@example.com")
    await _add_oauth_token(db_session, user.id, "slack", _WRITE_SCOPE)

    captured = {}

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return {"ok": True, "channels": [
                    {"id": "C111", "name": "random"},
                    {"id": "C222", "name": "general"},
                ]}
        return MockGetResponse()

    async def mock_post(self_or_client, url, *args, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs.get("json")

        class MockPostResponse:
            def json(self_inner):
                return {"ok": True, "channel": "C222", "ts": "12345.6789"}
        return MockPostResponse()

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    res = await send_slack_message(db_session, user, "#general", "hello team")

    assert res.connected is True
    assert res.success is True
    assert res.channel_id == "C222"
    assert captured["url"] == "https://slack.com/api/chat.postMessage"
    assert captured["json"]["channel"] == "C222"
    assert captured["json"]["text"] == "hello team"


@pytest.mark.asyncio
async def test_send_slack_message_channel_not_found_does_not_raise(db_session, monkeypatch):
    user = await _create_test_user(db_session, "slacksender6@example.com")
    await _add_oauth_token(db_session, user.id, "slack", _WRITE_SCOPE)

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return {"ok": True, "channels": [{"id": "C111", "name": "random"}]}
        return MockGetResponse()

    async def fail_if_called(self_or_client, url, *args, **kwargs):
        raise AssertionError("must not attempt to post if channel wasn't found")

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)

    res = await send_slack_message(db_session, user, "nonexistent-channel", "hello")
    assert res.success is False
    assert "couldn't find" in res.error.lower()


@pytest.mark.asyncio
async def test_send_slack_message_api_error_does_not_raise(db_session, monkeypatch):
    user = await _create_test_user(db_session, "slacksender7@example.com")
    await _add_oauth_token(db_session, user.id, "slack", _WRITE_SCOPE)

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                return {"ok": True, "channels": [{"id": "C222", "name": "general"}]}
        return MockGetResponse()

    async def mock_post(self_or_client, url, *args, **kwargs):
        class MockPostResponse:
            def json(self_inner):
                return {"ok": False, "error": "channel_not_found"}
        return MockPostResponse()

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    res = await send_slack_message(db_session, user, "general", "hello team")
    assert res.connected is True
    assert res.success is False
    assert "channel_not_found" in res.error.lower()
