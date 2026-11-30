"""Tests for pending_action_service.py — the narrow, per-conversation
"waiting for yes/no" memory used for confirm-before-write actions.
"""
import uuid

import pytest

from app.core.security import get_password_hash
from app.models.pending_action import PendingAction
from app.models.user import User
from app.services.pending_action_service import (
    classify_confirmation,
    get_pending_action,
    resolve_pending_action,
    save_pending_action,
)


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


@pytest.mark.parametrize("message,expected", [
    ("yes", "confirm"), ("Yes", "confirm"), ("yep", "confirm"),
    ("go ahead", "confirm"), ("do it", "confirm"), ("sure", "confirm"),
    ("no", "cancel"), ("No", "cancel"),
    ("cancel", "cancel"), ("never mind", "cancel"),
])
def test_classify_confirmation_recognizes_short_replies(message, expected):
    assert classify_confirmation(message) == expected


@pytest.mark.parametrize("message", [
    "yes, and also can you check my calendar for tomorrow",
    "what's the weather like",
    "can you draft an email to my manager",
    "",
])
def test_classify_confirmation_ignores_unrelated_or_long_messages(message):
    """A long message that happens to contain 'yes' is far more likely to be
    a new question than a reply to a stale pending action — must not match."""
    assert classify_confirmation(message) is None


@pytest.mark.asyncio
async def test_save_and_get_pending_action_roundtrip(db_session):
    user = await _create_test_user(db_session, "pendinguser1@example.com")
    conv_id = str(uuid.uuid4())

    assert await get_pending_action(db_session, conv_id) is None

    await save_pending_action(
        db_session, user, conv_id, "create_jira_ticket",
        {"summary": "Fix bug", "description": "Something broke"},
    )

    fetched = await get_pending_action(db_session, conv_id)
    assert fetched is not None
    assert fetched.action_type == "create_jira_ticket"
    assert fetched.payload["summary"] == "Fix bug"
    assert fetched.status == "pending"


@pytest.mark.asyncio
async def test_pending_action_is_scoped_per_conversation(db_session):
    """Two different conversation_ids for the same user must not see each
    other's pending action — this is what makes memory 'different per chat'."""
    user = await _create_test_user(db_session, "pendinguser2@example.com")
    conv_a = str(uuid.uuid4())
    conv_b = str(uuid.uuid4())

    await save_pending_action(db_session, user, conv_a, "create_jira_ticket", {"summary": "A"})

    assert await get_pending_action(db_session, conv_a) is not None
    assert await get_pending_action(db_session, conv_b) is None


@pytest.mark.asyncio
async def test_saving_a_new_pending_action_supersedes_the_old_one(db_session):
    """If a second action is proposed before the first is answered, 'yes'
    should refer to the newer one — the older pending row must no longer
    be returned as the active pending action."""
    user = await _create_test_user(db_session, "pendinguser3@example.com")
    conv_id = str(uuid.uuid4())

    await save_pending_action(db_session, user, conv_id, "create_jira_ticket", {"summary": "First"})
    await save_pending_action(db_session, user, conv_id, "create_jira_ticket", {"summary": "Second"})

    fetched = await get_pending_action(db_session, conv_id)
    assert fetched.payload["summary"] == "Second"


@pytest.mark.asyncio
async def test_resolve_pending_action_clears_it_from_future_lookups(db_session):
    user = await _create_test_user(db_session, "pendinguser4@example.com")
    conv_id = str(uuid.uuid4())

    await save_pending_action(db_session, user, conv_id, "create_jira_ticket", {"summary": "X"})
    action = await get_pending_action(db_session, conv_id)

    await resolve_pending_action(db_session, action, "confirmed")

    assert await get_pending_action(db_session, conv_id) is None
