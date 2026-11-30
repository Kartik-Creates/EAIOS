"""PendingAction model — a single write-action awaiting the user's yes/no.

Scoped per conversation_id rather than per user: each chat gets its own
independent pending action, and a new chat has none, satisfying the "memory
should be different per chat" requirement for free. Deliberately NOT a
general conversation-memory mechanism — it holds exactly one narrow thing
(the most recent action proposed in this conversation that still needs
confirming), looked up with a cheap id-keyed query instead of resending any
conversation text to the LLM.
"""
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, JSON, String, func

from app.db.base import Base


class PendingAction(Base):
    __tablename__ = "pending_actions"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(String, nullable=False, index=True)
    action_type = Column(String, nullable=False)
    payload = Column(JSON, nullable=False)
    status = Column(String, nullable=False, default="pending", server_default="pending")
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
