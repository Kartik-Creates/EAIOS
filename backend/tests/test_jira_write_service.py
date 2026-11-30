"""Tests for jira_write_service.create_jira_issue() — only ever called after
the user has confirmed a proposed ticket via the pending-action flow.
"""
import uuid

import pytest

from app.core.security import encrypt_token, get_password_hash
from app.models.oauth_token import OAuthToken
from app.models.user import User
from app.services.jira_write_service import create_jira_issue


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


_WRITE_SCOPE = "read:jira-work write:jira-work read:jira-user offline_access"
_READONLY_SCOPE = "read:jira-work read:jira-user offline_access"


@pytest.mark.asyncio
async def test_create_jira_issue_rejects_empty_summary_before_any_network_call(db_session, monkeypatch):
    user = await _create_test_user(db_session, "jirasender1@example.com")

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must not make any HTTP call with an empty summary")

    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)
    monkeypatch.setattr("httpx.AsyncClient.get", fail_if_called)

    res = await create_jira_issue(db_session, user, "", "some description")
    assert res.success is False
    assert "summary" in res.error.lower()


@pytest.mark.asyncio
async def test_create_jira_issue_not_connected(db_session):
    user = await _create_test_user(db_session, "jirasender2@example.com")

    res = await create_jira_issue(db_session, user, "Fix bug", "Something broke")
    assert res.connected is False
    assert res.success is False


@pytest.mark.asyncio
async def test_create_jira_issue_readonly_token_cannot_create(db_session):
    """Regression: a Jira connection with only read scope (every existing
    connection before this feature) must not be allowed to attempt issue
    creation — Jira would reject it with a confusing 403."""
    user = await _create_test_user(db_session, "jirasender3@example.com")
    await _add_oauth_token(db_session, user.id, "jira", _READONLY_SCOPE)

    res = await create_jira_issue(db_session, user, "Fix bug", "Something broke")
    assert res.connected is False
    assert res.success is False
    assert "reconnect" in res.error.lower()


@pytest.mark.asyncio
async def test_create_jira_issue_success_calls_create_endpoint_with_correct_fields(db_session, monkeypatch):
    user = await _create_test_user(db_session, "jirasender4@example.com")
    await _add_oauth_token(db_session, user.id, "jira", _WRITE_SCOPE)

    captured = {}

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                if "accessible-resources" in url:
                    return [{"id": "cloud-123"}]
                if "project/search" in url:
                    return {"values": [{"key": "PROJ"}]}
                return {}
        return MockGetResponse()

    async def mock_post(self_or_client, url, *args, **kwargs):
        captured["url"] = url
        captured["json"] = kwargs.get("json")

        class MockPostResponse:
            status_code = 201

            def json(self_inner):
                return {"key": "PROJ-99"}
        return MockPostResponse()

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    res = await create_jira_issue(db_session, user, "Fix login bug", "Login page is broken")

    assert res.connected is True
    assert res.success is True
    assert res.issue_key == "PROJ-99"
    assert "PROJ-99" in res.url

    assert captured["json"]["fields"]["project"]["key"] == "PROJ"
    assert captured["json"]["fields"]["summary"] == "Fix login bug"
    assert captured["json"]["fields"]["issuetype"]["name"] == "Task"


@pytest.mark.asyncio
async def test_create_jira_issue_api_error_does_not_raise(db_session, monkeypatch):
    user = await _create_test_user(db_session, "jirasender5@example.com")
    await _add_oauth_token(db_session, user.id, "jira", _WRITE_SCOPE)

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                if "accessible-resources" in url:
                    return [{"id": "cloud-123"}]
                return {"values": [{"key": "PROJ"}]}
        return MockGetResponse()

    async def mock_post(self_or_client, url, *args, **kwargs):
        class MockPostResponse:
            status_code = 500
            text = "internal server error"
        return MockPostResponse()

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    res = await create_jira_issue(db_session, user, "Fix bug", "Something broke")
    assert res.connected is True
    assert res.success is False
    assert "error" in res.error.lower()


@pytest.mark.asyncio
async def test_create_jira_issue_no_accessible_project_does_not_raise(db_session, monkeypatch):
    user = await _create_test_user(db_session, "jirasender6@example.com")
    await _add_oauth_token(db_session, user.id, "jira", _WRITE_SCOPE)

    async def mock_get(self_or_client, url, *args, **kwargs):
        class MockGetResponse:
            status_code = 200

            def raise_for_status(self_inner):
                pass

            def json(self_inner):
                if "accessible-resources" in url:
                    return [{"id": "cloud-123"}]
                return {"values": []}
        return MockGetResponse()

    async def fail_if_called(self_or_client, url, *args, **kwargs):
        raise AssertionError("must not attempt to create an issue with no project")

    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)

    res = await create_jira_issue(db_session, user, "Fix bug", "Something broke")
    assert res.success is False
    assert "project" in res.error.lower()
