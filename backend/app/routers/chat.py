"""Chat endpoint with greeting heuristic and tool-calling support.

Flow: query → greeting check → tool-calling via LLM → RAG fallback.
Tool-calling reuses existing briefing_service.py functions with per-user
OAuth token isolation.  Tool results are framed as data, never instructions.
"""
import asyncio
import logging
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import get_current_user, get_db
from app.core.rate_limit import limiter
from app.db.session import AsyncSessionLocal
from app.models.chat_message import ChatMessage
from app.models.unanswered_query import UnansweredQuery
from app.models.user import User
from app.schemas.chat import ChatRequest, ChatResponse, Citation
from app.services.chat_tools import (
    TOOL_SCHEMAS,
    _format_jira_issue_result,
    _format_slack_message_result,
    dispatch_tool_call,
)
from app.services.jira_write_service import create_jira_issue
from app.services.slack_write_service import send_slack_message
from app.services.llm_service import (
    generate_answer,
    generate_greeting,
    generate_tool_response,
    generate_with_tools,
)
from app.services.pending_action_service import (
    classify_confirmation,
    get_pending_action,
    resolve_pending_action,
)
from app.services.retrieval_service import (
    confidence_from_distance,
    excerpt,
    semantic_search,
)

router = APIRouter()
logger = logging.getLogger("eaios.chat")

FALLBACK_MESSAGE = "I couldn't find this in company documents — I've flagged it for review."


def _raw_data_fallback_answer(combined_results: str) -> str:
    """Build a user-facing answer directly from the already-fetched tool data,
    used when generate_tool_response() fails even after a retry.

    This is deliberately different from the earlier bug where a failure
    leaked the internal data block with no explanation, looking like a raw
    error dump. Here the fallback is intentional and clearly framed, and the
    underlying data blocks are phrased neutrally (see chat_tools.py's
    _format_source_result) rather than as instructions aimed at an LLM, so
    they read fine shown directly to a person. The user still gets the real
    answer — just not phrased as a polished sentence — instead of a
    dead-end apology with no actual information in it.
    """
    return (
        "I couldn't turn this into a full sentence just now, but here's exactly "
        "what I found:\n\n" + combined_results
    )

# ── GREETING HEURISTIC ──────────────────────────────────────────────

_GREETING_WORDS = frozenset({
    "hi", "hello", "hey", "hiya", "howdy",
    "good morning", "good afternoon", "good evening", "good night",
    "morning", "afternoon", "evening",
    "thanks", "thank you", "thankyou", "thx",
    "bye", "goodbye", "see you", "later", "cheers",
    "how are you", "what's up", "whats up", "sup",
    "nice to meet you", "yo",
})

# Pre-compile single-word set for O(1) lookup
_GREETING_SINGLE = frozenset({
    "hi", "hello", "hey", "hiya", "howdy", "morning", "afternoon",
    "evening", "thanks", "thx", "bye", "goodbye", "later", "cheers",
    "sup", "yo",
})


def _is_greeting(query: str) -> bool:
    """Check if query is a short greeting/small-talk message (≤6 words)."""
    cleaned = re.sub(r"[^\w\s]", "", query.lower()).strip()
    words = cleaned.split()
    if not words or len(words) > 6:
        return False
    # Check full phrase first
    if cleaned in _GREETING_WORDS:
        return True
    # Check single word
    if len(words) == 1 and words[0] in _GREETING_SINGLE:
        return True
    # Check 2-3 word phrases
    if len(words) <= 3:
        phrase = " ".join(words)
        if phrase in _GREETING_WORDS:
            return True
    return False


# ── CONNECTION-STATUS FAST PATH ──────────────────────────────────────
# "Is my X connected?" has one correct, factual answer that's already sitting
# in the database — it doesn't need an LLM to reason about it, and routing it
# through Gemini's tool-calling step means this always-answerable question
# fails whenever that one API call has a bad moment (rate limit, transient
# error). Answered directly from each connector's own chat_fn (same
# SourceResult.connected flag every other caller already trusts), with zero
# LLM calls — so it's instant and 100% reliable regardless of Gemini's
# uptime/quota.

_CONNECTION_STATUS_PATTERN = re.compile(
    r"\b(is|are|am)\b.{0,40}\b(connect|link)(ed)?\b|\b(connect|link)(ed)?\b.{0,20}\?|"
    r"\bdo i have\b.{0,30}\bconnect",
    re.IGNORECASE,
)

# Maps the words a user would actually say to the connector registry's
# canonical name — Google Calendar/Drive have multi-word display names users
# shorten differently, so this is intentionally broader than ConnectorSpec's
# own display_name field.
_APP_NAME_TO_CONNECTOR = {
    "gmail": "gmail", "email": "gmail", "mail": "gmail",
    "jira": "jira",
    "github": "github", "git hub": "github",
    "calendar": "calendar", "google calendar": "calendar",
    "drive": "google_drive", "google drive": "google_drive",
    "slack": "slack",
}


def _connection_status_target(query: str) -> str | None:
    """If `query` is asking whether a specific app is connected/linked,
    return that app's canonical connector name; otherwise None.

    Deliberately narrow: requires BOTH a connection-status phrasing (is/are
    ... connected, or a bare "... connected?") AND an exact app-name match,
    so a real content question like "show me my connected Jira tickets"
    (no question-ish connection phrasing) or a vague "is it working" (no
    named app) correctly falls through to the normal tool-calling flow
    instead of being misrouted here.
    """
    if not _CONNECTION_STATUS_PATTERN.search(query):
        return None
    cleaned = re.sub(r"[^\w\s]", "", query.lower())
    for phrase, connector_name in _APP_NAME_TO_CONNECTOR.items():
        if re.search(rf"\b{re.escape(phrase)}\b", cleaned):
            return connector_name
    return None


# ── PERSONAL-DATA QUESTION GUARD (for when tool-routing itself fails) ──
# If Gemini's tool-routing call errors out (e.g. the Gemini API having a bad
# moment), chat.py falls through to the generic RAG/document-search path —
# which is wrong for a question that was never about company documents in
# the first place. Searching the document store for "what's my priority
# email" surfaces irrelevant excerpts (e.g. the system's own architecture
# PDF) and looks like a broken, confused answer. This is a last-resort guard,
# not a router: a question that merely LOOKS personal-data-shaped (mentions
# gmail/jira/etc.) only hits this path after the real tool-routing call has
# already failed — it does not replace or run before that normal flow.
_PERSONAL_DATA_HINT_WORDS = frozenset(
    list(_APP_NAME_TO_CONNECTOR.keys())
    + ["inbox", "priority", "ticket", "tickets", "meeting", "meetings",
       "schedule", "commit", "commits", "pull request", "pr", "message",
       "messages", "channel", "file", "files", "document", "documents",
       "draft", "unread"]
)


def _looks_like_personal_data_question(query: str) -> bool:
    """True if `query` plausibly concerns a connected app's live data
    (as opposed to a company-policy/knowledge-base question) — used only to
    decide whether a tool-routing FAILURE should show an honest retry
    message instead of silently searching company documents."""
    cleaned = re.sub(r"[^\w\s]", "", query.lower())
    return any(
        re.search(rf"\b{re.escape(word)}\b", cleaned)
        for word in _PERSONAL_DATA_HINT_WORDS
    )


# ── MAIN CHAT ENDPOINT ──────────────────────────────────────────────


@router.post("/chat", response_model=ChatResponse)
@limiter.limit(settings.CHAT_RATE_LIMIT)
async def chat(
    request: Request,
    body: ChatRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ChatResponse:
    conversation_id = body.conversation_id or str(uuid.uuid4())

    # Persist chat query for the activity feed
    db.add(ChatMessage(
        user_id=current_user.id,
        query_text=body.query,
        conversation_id=conversation_id,
    ))
    await db.commit()

    # ── Step 0: Pending-action check (narrow, per-conversation memory) ──
    # Looks only for one specific thing: a write action proposed earlier in
    # THIS conversation that's still waiting on a yes/no. This is a cheap,
    # id-keyed DB lookup — no conversation history is read or resent to the
    # LLM. A conversation with nothing pending (including every new chat)
    # falls straight through to the normal flow below untouched.
    pending = await get_pending_action(db, conversation_id)
    if pending:
        decision = classify_confirmation(body.query)
        if decision == "confirm":
            await resolve_pending_action(db, pending, "confirmed")
            if pending.action_type == "create_jira_ticket":
                result = await create_jira_issue(
                    db, current_user,
                    pending.payload.get("summary", ""),
                    pending.payload.get("description", ""),
                )
                answer = await generate_tool_response(body.query, _format_jira_issue_result(result))
                logger.info(
                    "chat_pending_action_confirmed user_id=%s conversation_id=%s type=%s success=%s",
                    current_user.id, conversation_id, pending.action_type, result.success,
                )
                return ChatResponse(
                    answer=answer, confidence=0.0, citations=[],
                    conversation_id=conversation_id, flagged_for_review=False, source="jira",
                )
            if pending.action_type == "send_slack_message":
                slack_result = await send_slack_message(
                    db, current_user,
                    pending.payload.get("channel", ""),
                    pending.payload.get("text", ""),
                )
                answer = await generate_tool_response(body.query, _format_slack_message_result(slack_result))
                logger.info(
                    "chat_pending_action_confirmed user_id=%s conversation_id=%s type=%s success=%s",
                    current_user.id, conversation_id, pending.action_type, slack_result.success,
                )
                return ChatResponse(
                    answer=answer, confidence=0.0, citations=[],
                    conversation_id=conversation_id, flagged_for_review=False, source="slack",
                )
        elif decision == "cancel":
            await resolve_pending_action(db, pending, "cancelled")
            logger.info(
                "chat_pending_action_cancelled user_id=%s conversation_id=%s type=%s",
                current_user.id, conversation_id, pending.action_type,
            )
            cancel_verb = "send that" if pending.action_type == "send_slack_message" else "create that"
            return ChatResponse(
                answer=f"No problem — I won't {cancel_verb}. Let me know if you'd like anything else.",
                confidence=0.0, citations=[], conversation_id=conversation_id,
                flagged_for_review=False, source="none",
            )
        # Any other message is treated as a new, unrelated question — the
        # pending action is simply left in place (not cleared) in case the
        # user answers it a message later instead.

    # ── Step 1: Greeting heuristic (fast path, no RAG or tools) ─────
    if _is_greeting(body.query):
        try:
            greeting_reply = await generate_greeting(body.query)
        except Exception:
            greeting_reply = "Hello! How can I help you today?"

        logger.info("chat_greeting user_id=%s", current_user.id)
        return ChatResponse(
            answer=greeting_reply,
            confidence=0.0,
            citations=[],
            conversation_id=conversation_id,
            flagged_for_review=False,
            source="none",
        )

    # ── Step 1.5: Connection-status fast path (no LLM call at all) ──
    connection_target = _connection_status_target(body.query)
    if connection_target:
        from app.connectors.registry import connector_registry

        connector = connector_registry.get_connector(connection_target)
        if connector and connector.chat_fn:
            result = await connector.chat_fn(db, current_user)
            if result.connected:
                answer = f"Yes, your {connector.display_name} is connected."
            elif result.error:
                answer = (
                    f"{connector.display_name} isn't connected — connect it "
                    "from the Integrations settings page."
                )
            else:
                answer = (
                    f"No, your {connector.display_name} isn't connected yet. "
                    "You can connect it from the Integrations settings page."
                )

            logger.info(
                "chat_connection_status user_id=%s connector=%s connected=%s",
                current_user.id, connection_target, result.connected,
            )
            return ChatResponse(
                answer=answer,
                confidence=0.0,
                citations=[],
                conversation_id=conversation_id,
                flagged_for_review=False,
                source=connection_target,
            )

    # ── Step 2: Tool-calling via LLM ────────────────────────────────
    tool_calling_errored = False
    try:
        tool_decision = await generate_with_tools(body.query, TOOL_SCHEMAS)
    except Exception as exc:
        logger.warning(
            "Tool-calling LLM failed (%s: %s) for conversation_id=%s query=%r — "
            "falling through to RAG",
            type(exc).__name__, exc, conversation_id, body.query,
        )
        tool_decision = None
        tool_calling_errored = True

    # If model requested tool calls, execute them
    if isinstance(tool_decision, list) and tool_decision:
        all_results = []
        all_chunks = []  # only ever populated by search_company_documents
        sources_used: list[str] = []  # preserves call order, no duplicates

        # A compound question can trigger multiple tool calls in one turn —
        # dispatch them concurrently (same asyncio.gather pattern already
        # used by get_priority_overview's 6-connector fan-out in
        # chat_tools.py) instead of paying the sum of each tool's latency
        # one at a time.
        #
        # SQLAlchemy's AsyncSession isn't safe for concurrent use across
        # coroutines, so only the single-tool case (the overwhelming
        # majority of requests) reuses this request's shared `db` exactly
        # as before. Whenever MORE than one tool call is actually running
        # concurrently, each gets its own isolated session instead — two
        # tools racing a read/write against the same shared session (e.g.
        # one refreshing an OAuth token mid-call) can hang indefinitely
        # with no error, which is the same bug confirmed and fixed for
        # get_priority_overview's 6-connector fan-out.
        if len(tool_decision) > 1:
            async def _dispatch_isolated(call: dict):
                async with AsyncSessionLocal() as isolated_db:
                    return await dispatch_tool_call(
                        call.get("name", ""), isolated_db, current_user,
                        call.get("args", {}).get("query", body.query),
                        tool_args=call.get("args", {}), conversation_id=conversation_id,
                    )

            dispatch_results = await asyncio.gather(*(
                _dispatch_isolated(call) for call in tool_decision
            ))
        else:
            dispatch_results = [
                await dispatch_tool_call(
                    tool_decision[0].get("name", ""), db, current_user,
                    tool_decision[0].get("args", {}).get("query", body.query),
                    tool_args=tool_decision[0].get("args", {}), conversation_id=conversation_id,
                )
            ]
        for result_text, tool_source, chunks in dispatch_results:
            all_results.append(result_text)
            all_chunks.extend(chunks)
            if tool_source not in sources_used:
                sources_used.append(tool_source)

        # A compound question (e.g. "my GitHub commit and my email") can
        # trigger multiple tools in one turn — join their labels rather than
        # reporting only the first, which would mislabel a combined answer
        # as if it only came from one source.
        source = ", ".join(sources_used) if sources_used else "none"

        combined_results = "\n\n".join(all_results)

        tool_response_failed = False
        try:
            # generate_tool_response() -> generate_completion() already gets
            # one retry-with-a-fallback-model attempt inside
            # _generate_gemini_completion() itself, so reaching this except
            # means that already failed twice, not just a single blip.
            answer = await generate_tool_response(body.query, combined_results)
        except Exception as exc:
            logger.error(
                "Tool response generation failed, user_id=%s source=%s: %s",
                current_user.id, source, exc,
            )
            answer = _raw_data_fallback_answer(combined_results)
            tool_response_failed = True

        logger.info(
            "chat_tool_answered user_id=%s source=%s tools=%d degraded=%s",
            current_user.id, source, len(tool_decision), tool_response_failed,
        )

        # search_company_documents is the only tool that returns retrieval
        # chunks — when it does, build real citations/confidence from them
        # the same way the RAG fallback path below does, instead of losing
        # that data once it's flattened into prompt text for the LLM.
        citations = [
            Citation(
                document_title=chunk.document_title,
                document_id=chunk.document_id,
                excerpt=excerpt(chunk.content),
            )
            for chunk in all_chunks
        ]
        confidence = confidence_from_distance(all_chunks[0].distance) if all_chunks else 0.0

        return ChatResponse(
            answer=answer,
            confidence=confidence,
            citations=citations,
            conversation_id=conversation_id,
            flagged_for_review=tool_response_failed,
            source=source,
        )

    # If the model returned a direct text answer (no tool call), use it
    if isinstance(tool_decision, str) and tool_decision.strip():
        logger.info("chat_direct_answer user_id=%s", current_user.id)
        return ChatResponse(
            answer=tool_decision,
            confidence=0.0,
            citations=[],
            conversation_id=conversation_id,
            flagged_for_review=False,
            source="none",
        )

    # ── Step 2.5: Personal-data guard (only when tool-routing ERRORED) ──
    # If the tool-routing call itself failed (genuinely raised — see
    # _generate_with_tools_gemini, which now re-raises rather than
    # swallowing a real failure into the same None it returns for a
    # healthy-but-empty response) AND the question looks like it was about
    # a connected app's data, searching company documents next would search
    # the wrong store entirely — it surfaces irrelevant document excerpts
    # that read as a confused, broken answer. An honest "try again" beats
    # that. Deliberately NOT triggered by tool_decision is None alone: that
    # also covers a legitimate, fully successful API call that simply had
    # nothing to call/say, which must fall through to RAG as normal, not
    # show a "service unavailable" message for a call that actually worked.
    if tool_calling_errored and _looks_like_personal_data_question(body.query):
        logger.info(
            "chat_tool_routing_unavailable user_id=%s query=%r — skipping RAG, "
            "returning honest retry message",
            current_user.id, body.query,
        )
        return ChatResponse(
            answer=(
                "I'm having trouble reaching that service right now — this "
                "looks like it needs a live lookup that isn't going through "
                "at the moment. Please try asking again in a few seconds."
            ),
            confidence=0.0,
            citations=[],
            conversation_id=conversation_id,
            flagged_for_review=True,
            source="none",
        )

    # ── Step 3: RAG fallback (existing behavior, unchanged) ─────────
    # allowed_roles is derived from the authenticated user — never omitted/None,
    # which would fall back to unrestricted access inside semantic_search().
    results = await semantic_search(db, body.query, allowed_roles=[current_user.role])

    if not results:
        db.add(
            UnansweredQuery(
                user_id=current_user.id,
                query_text=body.query,
                status="pending",
            )
        )
        await db.commit()

        logger.info(
            "chat_fallback user_id=%s confidence=%.4f",
            current_user.id,
            0.0,
        )
        return ChatResponse(
            answer=FALLBACK_MESSAGE,
            confidence=0.0,
            citations=[],
            conversation_id=conversation_id,
            flagged_for_review=True,
            source="documents",
        )

    rag_failed = False
    try:
        answer = await generate_answer(body.query, results)
    except Exception as exc:
        logger.error("generate_answer failed, user_id=%s: %s", current_user.id, exc)
        # Trimmed to the same length as the citation cards' own preview
        # (excerpt(), 200 chars) rather than each chunk's full ~800-char
        # content — this degraded path already sends the full, untrimmed
        # text through Gemini once (and fails), so showing the complete
        # text again here adds length without adding new information; a
        # short preview per source reads far more like an answer and less
        # like a raw data dump, while real citations below still link out
        # to the full source for anyone who wants it.
        combined_doc_blocks = "\n\n".join(
            f"[Source: {chunk.document_title}]\n{excerpt(chunk.content)}" for chunk in results
        )
        answer = _raw_data_fallback_answer(combined_doc_blocks)
        rag_failed = True

    confidence = confidence_from_distance(results[0].distance)

    logger.info(
        "chat_answered user_id=%s confidence=%.4f chunks=%d degraded=%s",
        current_user.id,
        confidence,
        len(results),
        rag_failed,
    )

    citations = [
        Citation(
            document_title=chunk.document_title,
            document_id=chunk.document_id,
            excerpt=excerpt(chunk.content),
        )
        for chunk in results
    ]

    return ChatResponse(
        answer=answer,
        confidence=confidence,
        citations=citations,
        conversation_id=conversation_id,
        flagged_for_review=rag_failed,
        source="documents",
    )
