"""Pending Action Service — narrow, per-conversation "waiting for yes/no" memory.

This is deliberately NOT general conversation memory. It holds exactly one
thing per conversation: the most recent write action the AI proposed that
still needs the user's confirmation (e.g. "create this Jira ticket?"). The
chat endpoint checks for one with a single cheap id-keyed query at the start
of each turn — no conversation text is stored or resent to the LLM.

Scoped by conversation_id, so each chat's pending action is independent and a
new conversation_id naturally starts with none.
"""
import logging
import re

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pending_action import PendingAction
from app.models.user import User

logger = logging.getLogger("eaios.pending_action")

_CONFIRM_WORDS = frozenset({
    "yes", "y", "yeah", "yep", "yup", "confirm", "confirmed", "go ahead",
    "do it", "sure", "ok", "okay", "please do", "send it", "create it",
})
_CANCEL_WORDS = frozenset({
    "no", "n", "nope", "cancel", "stop", "don't", "dont", "never mind",
    "nevermind", "skip it", "forget it",
})


def classify_confirmation(message: str) -> str | None:
    """Return 'confirm', 'cancel', or None (message isn't a yes/no reply).

    Intentionally strict (short messages only) — a long message that happens
    to contain the word "yes" is far more likely to be a new, unrelated
    question than a reply to a stale pending action.
    """
    cleaned = re.sub(r"[^\w\s']", "", message.lower()).strip()
    if not cleaned or len(cleaned.split()) > 4:
        return None
    if cleaned in _CONFIRM_WORDS:
        return "confirm"
    if cleaned in _CANCEL_WORDS:
        return "cancel"
    return None


async def save_pending_action(
    db: AsyncSession, user: User, conversation_id: str, action_type: str, payload: dict,
) -> None:
    """Replace any existing pending action for this conversation with a new one.

    Only one pending action makes sense per conversation at a time — if the
    AI proposes a second action before the first was answered, the newer one
    is what "yes" should now refer to.
    """
    await db.execute(
        update(PendingAction)
        .where(PendingAction.conversation_id == conversation_id, PendingAction.status == "pending")
        .values(status="superseded")
    )
    db.add(PendingAction(
        user_id=user.id,
        conversation_id=conversation_id,
        action_type=action_type,
        payload=payload,
        status="pending",
    ))
    await db.commit()
    logger.info("pending_action_saved user_id=%s conversation_id=%s type=%s", user.id, conversation_id, action_type)


async def get_pending_action(db: AsyncSession, conversation_id: str) -> PendingAction | None:
    """Cheap, id-keyed lookup — no conversation history is read or sent anywhere."""
    result = await db.execute(
        select(PendingAction)
        .where(PendingAction.conversation_id == conversation_id, PendingAction.status == "pending")
        .order_by(PendingAction.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def resolve_pending_action(db: AsyncSession, action: PendingAction, status: str) -> None:
    """Mark a pending action as 'confirmed' or 'cancelled' so it won't be matched again."""
    action.status = status
    await db.commit()
