"""Tests for POST /api/v1/chat — greeting heuristic, tool-calling, and RAG retrieval.

See tests/rag_fixtures.py for why retrieval is faked instead of hitting a
real pgvector query in this test suite.
"""
import uuid

import pytest
from sqlalchemy import select

from app.core.security import encrypt_token, get_password_hash
from app.models.oauth_token import OAuthToken
from app.models.unanswered_query import UnansweredQuery
from app.models.user import User
from app.schemas.briefing import BriefingItem, SourceResult
from app.services.retrieval_service import RetrievedChunk
from tests.rag_fixtures import (
    captured_search_calls,
    fake_generate_answer,
    fake_semantic_search,
    register_and_login,
)


async def fake_generate_greeting(query: str) -> str:
    return "Hello! How can I help you today?"


async def fake_generate_tool_response(query: str, tool_data: str) -> str:
    return f"Here is your answer based on tool data:\n{tool_data}"


async def fake_generate_with_tools(query: str, tool_schemas: list[dict]):
    q_lower = query.lower()
    if any(k in q_lower for k in ["priority", "overview", "focus on", "catch me up", "my plate"]):
        return [{"name": "get_priority_overview", "args": {"query": query}}]
    if any(k in q_lower for k in ["email", "inbox", "gmail"]):
        return [{"name": "get_gmail_briefing", "args": {"query": query}}]
    if any(k in q_lower for k in ["github", "commit", "pr", "pull request"]):
        return [{"name": "get_github_briefing", "args": {"query": query}}]
    if any(k in q_lower for k in ["jira", "ticket", "issue"]):
        return [{"name": "get_jira_briefing", "args": {"query": query}}]
    if any(k in q_lower for k in ["calendar", "schedule"]):
        return [{"name": "get_calendar_briefing", "args": {"query": query}}]
    if any(k in q_lower for k in ["drive", "my files"]):
        return [{"name": "get_drive_briefing", "args": {"query": query}}]
    if any(k in q_lower for k in ["slack", "channel"]):
        return [{"name": "get_slack_briefing", "args": {"query": query}}]
    # For documents / policies / general questions, return None so it falls through to RAG
    return None


@pytest.fixture(autouse=True)
def _patch_pipeline(monkeypatch):
    captured_search_calls.clear()
    monkeypatch.setattr("app.routers.chat.semantic_search", fake_semantic_search)
    monkeypatch.setattr("app.routers.chat.generate_answer", fake_generate_answer)
    monkeypatch.setattr("app.routers.chat.generate_greeting", fake_generate_greeting)
    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools)
    monkeypatch.setattr("app.routers.chat.generate_tool_response", fake_generate_tool_response)


# ── 1. GREETING HEURISTIC TESTS ─────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_greeting_heuristic_returns_warm_reply(client, db_session):
    token = register_and_login(client, "greetinguser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    greetings = ["Hi", "Hello!", "Good morning", "thanks", "bye"]
    for g in greetings:
        response = client.post("/api/v1/chat", json={"query": g}, headers=headers)
        assert response.status_code == 200
        data = response.json()
        assert data["flagged_for_review"] is False
        assert data["source"] == "none"
        assert data["citations"] == []
        assert len(data["answer"]) > 0

    # Ensure NO unanswered queries were logged for greetings
    stmt = select(UnansweredQuery)
    rows = (await db_session.execute(stmt)).scalars().all()
    assert len(rows) == 0


# ── 2. TOOL-CALLING TESTS ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_routes_to_gmail_briefing(client, monkeypatch, db_session):
    async def mock_get_gmail_briefing(db, user):
        return SourceResult(
            source="gmail",
            connected=True,
            items=[
                BriefingItem(
                    source="gmail",
                    title="Q3 Strategy Update",
                    detail="From: ceo@company.com | Please review the attached slide deck",
                    priority_hint="today",
                    url="https://mail.google.com/mail/u/0/#inbox/msg123",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_get_gmail_briefing)

    token = register_and_login(client, "gmailuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my latest email?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    assert data["flagged_for_review"] is False
    assert "Q3 Strategy Update" in data["answer"] or "ceo@company.com" in data["answer"]

    # Ensure not logged to unanswered queries
    stmt = select(UnansweredQuery)
    rows = (await db_session.execute(stmt)).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_chat_tool_response_failure_falls_back_to_real_data_not_apology(client, monkeypatch, db_session):
    """Regression: if generate_tool_response() (the LLM call that turns tool
    data into a natural-language sentence) fails even after its internal
    retry, the user must still get the REAL data that was already
    successfully fetched — clearly framed as an unpolished fallback — never
    a dead-end apology with no actual information in it. (An earlier version
    of this behavior leaked the raw internal data block with no explanation
    at all, which looked like a broken error dump — the fix here is that the
    fallback is now deliberate and clearly framed, and chat_tools.py phrases
    the underlying data blocks neutrally so they read fine shown directly to
    a person.)"""
    async def mock_get_gmail_briefing(db, user):
        return SourceResult(
            source="gmail",
            connected=True,
            items=[
                BriefingItem(
                    source="gmail",
                    title="Security Audit",
                    detail="From: Someone <someone@example.com> | hello",
                    priority_hint="today",
                    url="https://mail.google.com/mail/u/0/#inbox/msg999",
                )
            ],
        )

    async def failing_generate_tool_response(query: str, tool_data: str) -> str:
        raise RuntimeError("simulated LLM failure after internal retry")

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_get_gmail_briefing)
    monkeypatch.setattr("app.routers.chat.generate_tool_response", failing_generate_tool_response)

    token = register_and_login(client, "toolfailureuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my latest email?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    assert data["flagged_for_review"] is True
    # the real data is now surfaced, not hidden behind a generic apology
    assert "Security Audit" in data["answer"]
    assert "someone@example.com" in data["answer"]
    # clearly framed as an unpolished fallback, not presented as if normal
    assert "couldn't turn this into a full sentence" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_priority_overview_aggregates_all_six_sources(client, monkeypatch, db_session):
    """'what's on my priority today' must pull from every connected app at once
    (Gmail, Calendar, Jira, GitHub, Drive, Slack) and combine them into a single
    answer, not just route to one narrow tool."""

    async def mock_gmail(db, user):
        return SourceResult(
            source="gmail", connected=True,
            items=[BriefingItem(source="gmail", title="Urgent: contract review",
                                 detail="From: legal@company.com", priority_hint="today")],
        )

    async def mock_calendar(db, user):
        return SourceResult(
            source="calendar", connected=True,
            items=[BriefingItem(source="calendar", title="1:1 with manager",
                                 detail="When: 14:00", priority_hint="today")],
        )

    async def mock_jira(db, user):
        return SourceResult(
            source="jira", connected=True,
            items=[BriefingItem(source="jira", title="[PROJ-9] Fix login bug",
                                 detail="Status: In Progress", priority_hint="overdue")],
        )

    async def mock_github(db, user):
        return SourceResult(source="github", connected=False, items=[])

    async def mock_drive(db, user):
        return SourceResult(source="drive", connected=True, items=[])

    async def mock_slack(db, user):
        return SourceResult(
            source="slack", connected=True,
            items=[BriefingItem(source="slack", title="#eng-team",
                                 detail="deploy is blocked on review", priority_hint="today")],
        )

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_gmail)
    monkeypatch.setattr("app.services.briefing_service.get_calendar_recent", mock_calendar)
    monkeypatch.setattr("app.services.briefing_service.get_jira_recent", mock_jira)
    monkeypatch.setattr("app.services.briefing_service.get_github_briefing", mock_github)
    monkeypatch.setattr("app.services.briefing_service.get_drive_briefing", mock_drive)
    monkeypatch.setattr("app.services.briefing_service.get_slack_briefing", mock_slack)

    token = register_and_login(client, "priorityuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what's on my priority today?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "overview"
    assert data["flagged_for_review"] is False
    # every connected source's real content made it into the combined answer
    assert "Urgent: contract review" in data["answer"]
    assert "1:1 with manager" in data["answer"]
    assert "PROJ-9" in data["answer"]
    assert "deploy is blocked on review" in data["answer"]
    # the disconnected source is reported as such, not silently dropped
    assert "NOT connected" in data["answer"] or "not connected" in data["answer"].lower()
    # Regression: Drive's entry within the aggregated overview must also use
    # the canonical "google_drive" label, not "drive" — the label-pairing
    # fix has to hold for every source in the fan-out, not just a standalone
    # single-tool Drive question.
    assert "[GOOGLE_DRIVE STATUS]" in data["answer"]
    assert "[DRIVE STATUS]" not in data["answer"]


@pytest.mark.asyncio
async def test_chat_compound_question_calls_both_named_tools(client, monkeypatch, db_session):
    """Regression: a question naming two specific apps in one message (e.g.
    "what's my latest GitHub commit and what mail did I get after that")
    must call BOTH tools in the same turn, not silently answer only the
    first one — and the response's source label must reflect both, not just
    whichever tool happened to be listed first."""

    async def fake_generate_with_tools_compound(query: str, tool_schemas: list[dict]):
        return [
            {"name": "get_github_briefing", "args": {"query": query}},
            {"name": "get_gmail_briefing", "args": {"query": query}},
        ]

    async def mock_github(db, user):
        return SourceResult(
            source="github", connected=True,
            items=[BriefingItem(source="github", title="[backend] Fix auth bug",
                                 detail="PR merged 1h ago", priority_hint="today")],
        )

    async def mock_gmail(db, user):
        return SourceResult(
            source="gmail", connected=True,
            items=[BriefingItem(source="gmail", title="CI notification",
                                 detail="From: ci@company.com | Build passed", priority_hint="today")],
        )

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_compound)
    monkeypatch.setattr("app.services.briefing_service.get_github_briefing", mock_github)
    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_gmail)

    token = register_and_login(client, "compounduser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what is my latest commit on github and what mail did i receive after the commit"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    # both tools' real data made it into the combined answer
    assert "Fix auth bug" in data["answer"]
    assert "CI notification" in data["answer"]
    # source label reflects both sources actually used, not just the first
    assert data["source"] == "github, gmail"


@pytest.mark.asyncio
async def test_chat_draft_email_creates_draft_and_never_claims_it_was_sent(client, monkeypatch, db_session):
    """End-to-end: asking chat to draft an email routes to draft_email with
    the recipient/subject extracted as structured args (not just the raw
    query string), actually creates a Gmail draft, and the final answer
    must say it was drafted/created — never "sent", since this feature
    never calls Gmail's send endpoint."""

    async def fake_generate_with_tools_draft(query: str, tool_schemas: list[dict]):
        return [{"name": "draft_email", "args": {
            "to": "manager@company.com",
            "subject": "Request to reschedule our 1:1",
        }}]

    async def fake_body(to, subject):
        assert to == "manager@company.com"
        assert subject == "Request to reschedule our 1:1"
        return "Hi,\n\nCould we move our 1:1 to later this week?\n\nBest regards,"

    class MockDraftResponse:
        status_code = 201

        def json(self):
            return {"id": "draft_xyz"}

    async def mock_post(self_or_client, url, *args, **kwargs):
        return MockDraftResponse()

    async def fake_get_decrypted_token(*args, **kwargs):
        return "mock-compose-token"

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_draft)
    monkeypatch.setattr("app.services.email_draft_service.generate_email_draft_body", fake_body)
    # create_gmail_draft does `from app.services.briefing_service import
    # get_decrypted_token`, which binds the name in email_draft_service's own
    # module namespace — patching briefing_service's copy wouldn't affect
    # that already-bound reference, so the patch target has to be here.
    monkeypatch.setattr("app.services.email_draft_service.get_decrypted_token", fake_get_decrypted_token)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    token = register_and_login(client, "draftuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "draft an email to manager@company.com asking to reschedule our 1:1"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    answer_lower = data["answer"].lower()
    assert "manager@company.com" in data["answer"]
    assert "draft" in answer_lower
    # "not sent" / "hasn't been sent" are correct and expected; what must
    # never appear is a claim that it WAS sent.
    assert "not been sent" in answer_lower or "not sent" in answer_lower
    for false_claim in ("was sent", "has been sent", "successfully sent", "email sent", "delivered"):
        assert false_claim not in answer_lower


@pytest.mark.asyncio
async def test_chat_jira_ticket_proposal_requires_confirmation_before_creating(client, monkeypatch, db_session):
    """Asking to create a Jira ticket must only PROPOSE it first — nothing
    actually created yet — and the answer must not claim otherwise."""

    async def fake_generate_with_tools_jira(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_jira_ticket", "args": {
            "summary": "Fix login page typo",
            "description": "The login page has a typo in the welcome message.",
        }}]

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_jira)

    token = register_and_login(client, "jiraproposer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "create a jira ticket to fix the login page typo"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "jira"
    answer_lower = data["answer"].lower()
    assert "fix login page typo" in answer_lower or "login page typo" in answer_lower
    for false_claim in ("ticket created", "ticket has been created", "created the ticket"):
        assert false_claim not in answer_lower


@pytest.mark.asyncio
async def test_chat_jira_ticket_created_after_user_confirms_in_next_message(client, monkeypatch, db_session):
    """End-to-end: propose -> user replies 'yes' in a SEPARATE chat message ->
    the ticket actually gets created, without resending any conversation
    history — the pending action is looked up purely by conversation_id."""

    async def fake_generate_with_tools_jira(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_jira_ticket", "args": {
            "summary": "Fix login page typo",
            "description": "The login page has a typo in the welcome message.",
        }}]

    class MockCreateResponse:
        status_code = 201

        def json(self):
            return {"key": "PROJ-42"}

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
        return MockCreateResponse()

    async def fake_get_decrypted_token(*args, **kwargs):
        return "mock-write-token"

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_jira)
    monkeypatch.setattr("app.services.jira_write_service.get_decrypted_token", fake_get_decrypted_token)
    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    token = register_and_login(client, "jiraconfirmer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    propose_resp = client.post(
        "/api/v1/chat",
        json={"query": "create a jira ticket to fix the login page typo"},
        headers=headers,
    )
    assert propose_resp.status_code == 200
    conversation_id = propose_resp.json()["conversation_id"]

    confirm_resp = client.post(
        "/api/v1/chat",
        json={"query": "yes", "conversation_id": conversation_id},
        headers=headers,
    )
    assert confirm_resp.status_code == 200
    data = confirm_resp.json()
    assert data["source"] == "jira"
    assert "PROJ-42" in data["answer"]


@pytest.mark.asyncio
async def test_chat_jira_ticket_proposal_cancelled_when_user_says_no(client, monkeypatch, db_session):
    """Replying 'no' to a pending proposal must cancel it, not create anything,
    and must not require any Jira API call at all."""

    async def fake_generate_with_tools_jira(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_jira_ticket", "args": {
            "summary": "Fix login page typo",
            "description": "The login page has a typo in the welcome message.",
        }}]

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must not call Jira API after cancellation")

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_jira)
    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)
    monkeypatch.setattr("httpx.AsyncClient.get", fail_if_called)

    token = register_and_login(client, "jiracanceller@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    propose_resp = client.post(
        "/api/v1/chat",
        json={"query": "create a jira ticket to fix the login page typo"},
        headers=headers,
    )
    conversation_id = propose_resp.json()["conversation_id"]

    cancel_resp = client.post(
        "/api/v1/chat",
        json={"query": "no", "conversation_id": conversation_id},
        headers=headers,
    )
    assert cancel_resp.status_code == 200
    data = cancel_resp.json()
    assert "won't create" in data["answer"].lower() or "not create" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_pending_action_is_isolated_per_conversation(client, monkeypatch, db_session):
    """A pending action in one conversation must NOT bleed into a different
    conversation for the same user — each chat's memory is independent."""

    async def fake_generate_with_tools_jira(query: str, tool_schemas: list[dict]):
        if "jira ticket" in query.lower():
            return [{"name": "propose_jira_ticket", "args": {
                "summary": "Fix login page typo",
                "description": "Typo in the welcome message.",
            }}]
        return None

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_jira)

    token = register_and_login(client, "jiraisolation@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    client.post(
        "/api/v1/chat",
        json={"query": "create a jira ticket to fix the login page typo"},
        headers=headers,
    )

    # A brand new conversation (different/omitted conversation_id) saying
    # "yes" has nothing pending to confirm, so it must be treated as an
    # ordinary new message, not as confirming the other chat's ticket.
    other_resp = client.post(
        "/api/v1/chat",
        json={"query": "yes"},
        headers=headers,
    )
    assert other_resp.status_code == 200
    assert other_resp.json()["source"] != "jira"


@pytest.mark.asyncio
async def test_chat_slack_message_proposal_requires_confirmation_before_sending(client, monkeypatch, db_session):
    """Asking to send a Slack message must only PROPOSE it first — nothing
    actually sent yet — and the answer must not claim otherwise."""

    async def fake_generate_with_tools_slack(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_slack_message", "args": {
            "channel": "general",
            "text": "Standup moved to 10am tomorrow.",
        }}]

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_slack)

    token = register_and_login(client, "slackproposer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "send a slack message to general about standup moving to 10am"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "slack"
    answer_lower = data["answer"].lower()
    assert "standup" in answer_lower
    for false_claim in ("message sent", "has been sent", "sent the message"):
        assert false_claim not in answer_lower


@pytest.mark.asyncio
async def test_chat_slack_message_sent_after_user_confirms_in_next_message(client, monkeypatch, db_session):
    """End-to-end: propose -> user replies 'yes' in a SEPARATE chat message ->
    the message actually gets sent, without resending any conversation
    history — the pending action is looked up purely by conversation_id."""

    async def fake_generate_with_tools_slack(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_slack_message", "args": {
            "channel": "general",
            "text": "Standup moved to 10am tomorrow.",
        }}]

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
                return {"ok": True, "channel": "C222", "ts": "12345.6789"}
        return MockPostResponse()

    async def fake_get_decrypted_token(*args, **kwargs):
        return "mock-write-token"

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_slack)
    monkeypatch.setattr("app.services.slack_write_service.get_decrypted_token", fake_get_decrypted_token)
    monkeypatch.setattr("httpx.AsyncClient.get", mock_get)
    monkeypatch.setattr("httpx.AsyncClient.post", mock_post)

    token = register_and_login(client, "slackconfirmer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    propose_resp = client.post(
        "/api/v1/chat",
        json={"query": "send a slack message to general about standup moving to 10am"},
        headers=headers,
    )
    assert propose_resp.status_code == 200
    conversation_id = propose_resp.json()["conversation_id"]

    confirm_resp = client.post(
        "/api/v1/chat",
        json={"query": "yes", "conversation_id": conversation_id},
        headers=headers,
    )
    assert confirm_resp.status_code == 200
    data = confirm_resp.json()
    assert data["source"] == "slack"
    assert "general" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_slack_message_proposal_cancelled_when_user_says_no(client, monkeypatch, db_session):
    """Replying 'no' to a pending proposal must cancel it, not send anything,
    and must not require any Slack API call at all."""

    async def fake_generate_with_tools_slack(query: str, tool_schemas: list[dict]):
        return [{"name": "propose_slack_message", "args": {
            "channel": "general",
            "text": "Standup moved to 10am tomorrow.",
        }}]

    async def fail_if_called(*args, **kwargs):
        raise AssertionError("must not call Slack API after cancellation")

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_slack)
    monkeypatch.setattr("httpx.AsyncClient.post", fail_if_called)
    monkeypatch.setattr("httpx.AsyncClient.get", fail_if_called)

    token = register_and_login(client, "slackcanceller@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    propose_resp = client.post(
        "/api/v1/chat",
        json={"query": "send a slack message to general about standup moving to 10am"},
        headers=headers,
    )
    conversation_id = propose_resp.json()["conversation_id"]

    cancel_resp = client.post(
        "/api/v1/chat",
        json={"query": "no", "conversation_id": conversation_id},
        headers=headers,
    )
    assert cancel_resp.status_code == 200
    data = cancel_resp.json()
    assert "won't send" in data["answer"].lower() or "not send" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_priority_overview_not_triggered_by_single_app_question(client, db_session):
    """A narrow, single-app question must still route to that app's own tool,
    not the cross-cutting overview — the fake router only returns
    get_priority_overview for broad keywords, so this just confirms routing
    stays scoped via the source label."""
    token = register_and_login(client, "narrowuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what's my latest email?"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["source"] == "gmail"


@pytest.mark.asyncio
async def test_chat_routes_to_github_briefing(client, monkeypatch, db_session):
    async def mock_get_github_briefing(db, user):
        return SourceResult(
            source="github",
            connected=True,
            items=[
                BriefingItem(
                    source="github",
                    title="[backend] Fix memory leak in auth middleware",
                    detail="Repo: backend | PR open 1d",
                    priority_hint="today",
                    url="https://github.com/org/backend/pull/42",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_github_briefing", mock_get_github_briefing)

    token = register_and_login(client, "githubuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my most recent GitHub commit?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "github"
    assert data["flagged_for_review"] is False
    assert "[backend] Fix memory leak in auth middleware" in data["answer"]


@pytest.mark.asyncio
async def test_chat_routes_to_jira_briefing(client, monkeypatch, db_session):
    async def mock_get_jira_briefing(db, user):
        return SourceResult(
            source="jira",
            connected=True,
            items=[
                BriefingItem(
                    source="jira",
                    title="[PROJ-101] Fix database deadlocks",
                    detail="Status: In Progress | Due: 2026-08-15",
                    priority_hint="overdue",
                    url="https://jira.atlassian.com/browse/PROJ-101",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_jira_recent", mock_get_jira_briefing)

    token = register_and_login(client, "jirauser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my most urgent Jira ticket?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "jira"
    assert data["flagged_for_review"] is False
    assert "PROJ-101" in data["answer"]


@pytest.mark.asyncio
async def test_chat_disconnected_integration_guidance(client, monkeypatch, db_session):
    """When a provider is not connected, chat tells the user clearly without flagging for review."""
    async def mock_get_gmail_disconnected(db, user):
        return SourceResult(source="gmail", connected=False, items=[])

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_get_gmail_disconnected)

    token = register_and_login(client, "disconnecteduser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my latest email?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    assert data["flagged_for_review"] is False
    assert "not connected" in data["answer"].lower() or "connect" in data["answer"].lower()

    # Not logged to unanswered_queries
    stmt = select(UnansweredQuery)
    rows = (await db_session.execute(stmt)).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_chat_connection_status_question_answered_without_any_llm_call(client, monkeypatch, db_session):
    """'Is my gmail connected' has one factual answer already in the DB — it
    must be answered directly from the connector's chat_fn, with ZERO calls
    to generate_with_tools/generate_tool_response, so this question is
    immune to Gemini being rate-limited or otherwise unavailable."""
    async def mock_get_gmail_connected(db, user):
        return SourceResult(source="gmail", connected=True, items=[])

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_get_gmail_connected)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("generate_with_tools must not be called for a connection-status question")

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fail_if_called)

    token = register_and_login(client, "connstatususer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "is my gmail connected"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    assert data["flagged_for_review"] is False
    assert "connected" in data["answer"].lower()
    assert "yes" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_connection_status_question_reports_not_connected(client, monkeypatch, db_session):
    """Same fast path, but the app genuinely isn't connected — must say so
    accurately rather than assuming/defaulting to 'connected'."""
    async def mock_get_slack_disconnected(db, user):
        return SourceResult(source="slack", connected=False, items=[])

    monkeypatch.setattr("app.services.briefing_service.get_slack_briefing", mock_get_slack_disconnected)

    token = register_and_login(client, "slackstatususer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "is slack connected?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "slack"
    assert "not connected" in data["answer"].lower() or "no" in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_content_question_not_misrouted_to_connection_status(client, monkeypatch, db_session):
    """A real content question that happens to contain the word 'connected'
    (e.g. 'show me my connected jira tickets') must still go through the
    normal tool-calling flow, not the connection-status fast path — the
    fast path requires actual connection-status PHRASING, not just the
    word appearing anywhere in the query."""
    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools)

    async def mock_get_jira_briefing(db, user):
        return SourceResult(
            source="jira", connected=True,
            items=[BriefingItem(
                source="jira", title="Fix login bug",
                detail="Status: In Progress", priority_hint="today",
            )],
        )

    monkeypatch.setattr("app.services.briefing_service.get_jira_recent", mock_get_jira_briefing)

    token = register_and_login(client, "contentuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "show me my connected jira tickets"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "jira"
    assert "Fix login bug" in data["answer"]


@pytest.mark.asyncio
async def test_chat_personal_data_question_gets_retry_message_not_rag_when_tool_routing_errors(
    client, monkeypatch, db_session
):
    """If Gemini's tool-routing call itself fails (e.g. a transient API
    error) for a question that's clearly about a connected app's data, the
    answer must be an honest 'try again' message — NOT a document search,
    which would surface irrelevant company-document excerpts and read as a
    broken/confused answer for a question that was never about documents."""
    async def failing_generate_with_tools(query, tool_schemas):
        raise RuntimeError("503 UNAVAILABLE: model is currently experiencing high demand")

    monkeypatch.setattr("app.routers.chat.generate_with_tools", failing_generate_with_tools)

    token = register_and_login(client, "retrymsguser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what is my priority mail"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "none"
    assert data["flagged_for_review"] is True
    assert "trouble" in data["answer"].lower() or "try again" in data["answer"].lower()
    assert "Source" not in data["answer"]
    assert len(data["citations"]) == 0

    # Must NOT have been logged as an unanswered document-search query —
    # this was never a document question to begin with.
    stmt = select(UnansweredQuery)
    rows = (await db_session.execute(stmt)).scalars().all()
    assert len(rows) == 0


@pytest.mark.asyncio
async def test_chat_personal_data_question_with_legitimate_empty_response_still_uses_rag(
    client, monkeypatch, db_session
):
    """A real, successful Gemini API call that simply had nothing to call or
    say ALSO returns bare None from generate_with_tools — this is NOT a
    failure (no exception raised) and must still fall through to RAG as
    normal. An earlier version of the retry-message guard incorrectly
    treated every None as a failure, which meant a personal-data-sounding
    question would show "trouble reaching that service" even when Gemini's
    call actually succeeded — confirmed as a real regression. The guard
    must only fire on a genuinely RAISED error, never on a plain None."""
    async def generate_with_tools_returns_none(query, tool_schemas):
        return None

    monkeypatch.setattr("app.routers.chat.generate_with_tools", generate_with_tools_returns_none)

    token = register_and_login(client, "emptyresponseuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what are my todays priority"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    # Falls through to RAG (the autouse fixture's fake_semantic_search finds
    # no match for this query) — NOT the "trouble reaching that service"
    # message, since nothing actually failed.
    assert "trouble reaching" not in data["answer"].lower()


@pytest.mark.asyncio
async def test_chat_company_document_question_still_uses_rag_when_tool_routing_errors(
    client, monkeypatch, db_session
):
    """The guard is narrow: a real company-document question must still go
    through RAG as normal even if tool-routing happened to error, since it
    was never personal-data-shaped in the first place."""
    async def failing_generate_with_tools(query, tool_schemas):
        raise RuntimeError("503 UNAVAILABLE: model is currently experiencing high demand")

    monkeypatch.setattr("app.routers.chat.generate_with_tools", failing_generate_with_tools)

    token = register_and_login(client, "ragstillworksuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's our leave policy?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "documents"


@pytest.mark.asyncio
async def test_chat_cross_user_token_isolation(client, db_session):
    """User B asking about emails must NOT access User A's Gmail token."""
    user_a = User(
        id=str(uuid.uuid4()),
        email="user_a_gmail@example.com",
        full_name="User A",
        hashed_password=get_password_hash("securepassword"),
        is_active=True,
        is_superuser=False,
        role="employee",
        token_version=0,
    )
    user_b = User(
        id=str(uuid.uuid4()),
        email="user_b_gmail@example.com",
        full_name="User B",
        hashed_password=get_password_hash("securepassword"),
        is_active=True,
        is_superuser=False,
        role="employee",
        token_version=0,
    )
    db_session.add_all([user_a, user_b])
    await db_session.commit()

    # Add OAuth token strictly for User A
    tok_a = OAuthToken(
        user_id=user_a.id,
        provider="gmail",
        access_token_encrypted=encrypt_token("mock-token-user-a"),
        scopes="read",
    )
    db_session.add(tok_a)
    await db_session.commit()

    # Login as User B (who has NO tokens)
    login_b = client.post("/api/v1/auth/login", data={"username": "user_b_gmail@example.com", "password": "securepassword"})
    token_b = login_b.json()["access_token"]
    headers_b = {"Authorization": f"Bearer {token_b}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my latest email?"},
        headers=headers_b,
    )
    assert response.status_code == 200
    data = response.json()
    # User B should see that their Gmail is not connected
    assert "not connected" in data["answer"].lower() or "connect" in data["answer"].lower()


# ── 3. RAG REGRESSION TESTS ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_matching_query_returns_answer_with_citations(client):
    token = register_and_login(client, "chatuser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's our leave policy?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "documents"
    assert data["flagged_for_review"] is False
    assert data["answer"]
    assert data["confidence"] > 0
    assert len(data["citations"]) == 1
    assert data["citations"][0]["document_title"] == "Employee_Handbook.pdf"
    assert data["citations"][0]["document_id"] == "doc-public-1"
    assert data.get("conversation_id")

    assert captured_search_calls[-1]["allowed_roles"] == ["employee"]


@pytest.mark.asyncio
async def test_chat_rag_fallback_shows_trimmed_excerpt_not_full_chunk(client, monkeypatch):
    """When generate_answer() fails (e.g. a Gemini 503/504), the degraded
    answer must show a short excerpt per source — not each full ~800-char
    chunk verbatim. A real document's chunk can easily be several hundred
    characters; dumping all of them in full reads as a raw data dump
    instead of a usable answer, and this already-failed path doesn't
    benefit from repeating the complete text Gemini already failed on."""
    long_content = "This is the leave policy. " * 40  # > 200 chars

    async def long_chunk_search(db, query, *, allowed_roles=None, top_k=5, max_distance=0.45):
        return [RetrievedChunk(
            chunk_id="c1", document_id="doc-1", document_title="Leave_Policy.pdf",
            content=long_content, distance=0.1,
        )]

    async def failing_generate_answer(query, chunks):
        raise RuntimeError("simulated Gemini failure after retries exhausted")

    monkeypatch.setattr("app.routers.chat.semantic_search", long_chunk_search)
    monkeypatch.setattr("app.routers.chat.generate_answer", failing_generate_answer)

    token = register_and_login(client, "trimmeduser@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's our leave policy?"},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "documents"
    assert data["flagged_for_review"] is True
    # The full chunk is 40x27=1080 chars; the fallback must be far shorter
    # than that, proving it's an excerpt, not the full content repeated.
    assert len(data["answer"]) < len(long_content)
    assert "Leave_Policy.pdf" in data["answer"]


@pytest.mark.asyncio
async def test_chat_echoes_provided_conversation_id(client):
    token = register_and_login(client, "convo@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "leave policy", "conversation_id": "my-convo-123"},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["conversation_id"] == "my-convo-123"


@pytest.mark.asyncio
async def test_chat_no_match_returns_fallback_and_flags_for_review(client, db_session):
    token = register_and_login(client, "nomatch@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "how do black holes evaporate"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "documents"
    assert data["flagged_for_review"] is True
    assert data["answer"] == "I couldn't find this in company documents — I've flagged it for review."
    assert data["citations"] == []
    assert data["confidence"] == 0.0

    stmt = select(UnansweredQuery).where(
        UnansweredQuery.query_text == "how do black holes evaporate"
    )
    row = (await db_session.execute(stmt)).scalars().first()
    assert row is not None
    assert row.status == "pending"


@pytest.mark.asyncio
async def test_chat_unauthenticated_returns_401(client):
    response = client.post("/api/v1/chat", json={"query": "What's our leave policy?"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_chat_blocks_restricted_document_for_unauthorized_role(client):
    token = register_and_login(client, "employee2@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what are the HR salary bands?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["flagged_for_review"] is True
    assert data["citations"] == []
    assert "HR_Salary_Bands" not in data["answer"]
    assert "L1 to L6" not in data["answer"]

    assert captured_search_calls[-1]["allowed_roles"] == ["employee"]


@pytest.mark.asyncio
async def test_chat_allows_restricted_document_for_authorized_role(client, db_session):
    hr_user = User(
        id=str(uuid.uuid4()),
        email="hruser@example.com",
        full_name="HR User",
        hashed_password=get_password_hash("securepassword"),
        is_active=True,
        is_superuser=False,
        role="hr",
        token_version=0,
    )
    db_session.add(hr_user)
    await db_session.commit()

    login_resp = client.post(
        "/api/v1/auth/login", data={"username": "hruser@example.com", "password": "securepassword"}
    )
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "what are the HR salary bands?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["flagged_for_review"] is False
    assert any(c["document_title"] == "HR_Salary_Bands.pdf" for c in data["citations"])
    assert captured_search_calls[-1]["allowed_roles"] == ["hr"]


@pytest.mark.asyncio
async def test_chat_rate_limit_returns_429(client):
    from app.core.config import settings

    token = register_and_login(client, "ratelimited@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    limit = int(settings.CHAT_RATE_LIMIT.split("/")[0])
    statuses = []
    for _ in range(limit + 3):
        resp = client.post(
            "/api/v1/chat",
            json={"query": "leave policy"},
            headers=headers,
        )
        statuses.append(resp.status_code)

    assert statuses.count(200) == limit
    assert statuses.count(429) == 3
    assert statuses[-1] == 429


# ── 5. search_company_documents TOOL ROUTING (citations/confidence) ────


@pytest.mark.asyncio
async def test_chat_document_tool_call_returns_real_citations_and_confidence(client, monkeypatch):
    """Regression test: when the LLM routes a document question through the
    search_company_documents *tool* (not the Step-3 RAG fallback), the response
    must still carry real Citation objects and a real confidence score derived
    from the retrieved chunks — not the empty/zeroed-out defaults every other
    tool (gmail/jira/github/calendar) correctly returns."""

    async def fake_generate_with_tools_docs(query: str, tool_schemas: list[dict]):
        return [{"name": "search_company_documents", "args": {"query": query}}]

    monkeypatch.setattr("app.routers.chat.generate_with_tools", fake_generate_with_tools_docs)
    monkeypatch.setattr("app.services.chat_tools.semantic_search", fake_semantic_search)

    token = register_and_login(client, "toolroutedocs@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's our leave policy?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "documents"
    assert data["confidence"] > 0
    assert len(data["citations"]) == 1
    assert data["citations"][0]["document_title"] == "Employee_Handbook.pdf"
    assert data["citations"][0]["document_id"] == "doc-public-1"


@pytest.mark.asyncio
async def test_chat_gmail_tool_call_still_has_no_citations(client, monkeypatch):
    """Non-document tools (gmail/jira/github/calendar) have no excerpt/chunk
    concept — they must keep returning empty citations and 0.0 confidence,
    not be accidentally swept up by the documents citation-building path."""

    async def mock_get_gmail_briefing(db, user):
        return SourceResult(
            source="gmail",
            connected=True,
            items=[
                BriefingItem(
                    source="gmail",
                    title="Q3 Update",
                    detail="From: ceo@company.com",
                    priority_hint="today",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_gmail_recent", mock_get_gmail_briefing)

    token = register_and_login(client, "toolroutegmail@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's my latest email?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "gmail"
    assert data["citations"] == []
    assert data["confidence"] == 0.0


@pytest.mark.asyncio
async def test_chat_routes_drive_question_to_drive_briefing(client, monkeypatch):
    async def mock_get_drive_briefing(db, user):
        return SourceResult(
            source="drive",
            connected=True,
            items=[
                BriefingItem(
                    source="drive",
                    title="Q3 Roadmap.gdoc",
                    detail="Type: application/vnd.google-apps.document",
                    priority_hint="info",
                    url="https://docs.google.com/document/d/file-1",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_drive_briefing", mock_get_drive_briefing)

    token = register_and_login(client, "toolroutedrive@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What files do I have in my drive?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "google_drive"
    assert data["citations"] == []
    assert data["confidence"] == 0.0
    # Regression: the text the LLM actually sees must use the canonical
    # "google_drive" label, not "drive" (get_drive_briefing's internal
    # SourceResult.source, kept as "drive" for the dashboard's sake) — the
    # LLM only ever learns to recognize the canonical name.
    assert "[GOOGLE_DRIVE DATA" in data["answer"]
    assert "[DRIVE DATA" not in data["answer"]


@pytest.mark.asyncio
async def test_chat_routes_slack_question_to_slack_briefing(client, monkeypatch):
    async def mock_get_slack_briefing(db, user):
        return SourceResult(
            source="slack",
            connected=True,
            items=[
                BriefingItem(
                    source="slack",
                    title="#general",
                    detail="Deploy went out at 3pm",
                    priority_hint="today",
                )
            ],
        )

    monkeypatch.setattr("app.services.briefing_service.get_slack_briefing", mock_get_slack_briefing)

    token = register_and_login(client, "toolrouteslack@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What's happening in my slack channels?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "slack"


@pytest.mark.asyncio
async def test_chat_drive_not_connected_gives_clear_message(client, monkeypatch):
    async def mock_get_drive_briefing_disconnected(db, user):
        return SourceResult(source="drive", connected=False, items=[])

    monkeypatch.setattr("app.services.briefing_service.get_drive_briefing", mock_get_drive_briefing_disconnected)

    token = register_and_login(client, "drivedisconnected@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    response = client.post(
        "/api/v1/chat",
        json={"query": "What files do I have in my drive?"},
        headers=headers,
    )

    assert response.status_code == 200
    data = response.json()
    assert data["source"] == "google_drive"
    assert data["flagged_for_review"] is False
    # Regression: the "not connected" block must say GOOGLE_DRIVE, the name
    # the LLM is actually told to recognize — not DRIVE.
    assert "[GOOGLE_DRIVE STATUS]" in data["answer"]
    assert "[DRIVE STATUS]" not in data["answer"]
