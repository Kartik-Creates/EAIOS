"""Slack Message Sending Service — posts a real Slack message, only after the
user has explicitly confirmed it via the pending-action flow (see
pending_action_service.py). This module never decides on its own whether to
send — the chat layer only calls send_slack_message() once the user has said
yes to a previously-proposed draft.

Slack's Web API returns HTTP 200 even on failure, signaling errors via a
JSON `ok: false` + `error` field instead — same pattern already used by
get_slack_briefing() in briefing_service.py.
"""
import logging
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.services.briefing_service import get_decrypted_token, httpx_timeout_default

logger = logging.getLogger("eaios.slack_write")


@dataclass
class SlackMessageResult:
    """Outcome of attempting to send a Slack message."""
    connected: bool
    success: bool
    channel: str
    text: str
    channel_id: str | None = None
    error: str | None = None


async def send_slack_message(
    db: AsyncSession, user: User, channel: str, text: str,
) -> SlackMessageResult:
    """Resolve `channel` (a name like "general" or "#general", or a raw
    channel ID) to a Slack channel ID and post `text` to it.

    Returns a result describing what happened — never raises for expected
    failure cases (not connected, wrong scope, channel not found, Slack API
    error) so the chat tool layer can always produce a clean answer.
    """
    channel = (channel or "").strip()
    text = (text or "").strip()

    if not channel:
        return SlackMessageResult(
            connected=True, success=False, channel=channel, text=text,
            error="A Slack message needs a channel to send to.",
        )
    if not text:
        return SlackMessageResult(
            connected=True, success=False, channel=channel, text=text,
            error="A Slack message needs some text to send.",
        )

    # channels:read/channels:history do NOT grant sending — require the
    # specific "write" scope so a read-only connection fails with a clear,
    # correct reason instead of a confusing Slack API error.
    token = await get_decrypted_token(db, user.id, ["slack"], required_scope_keyword="write")
    if not token:
        return SlackMessageResult(
            connected=False, success=False, channel=channel, text=text,
            error=(
                "Slack isn't connected with permission to send messages. "
                "Reconnect Slack in the Integrations settings page to grant "
                "this access (existing read-only connections need to be "
                "reconnected to pick up the new permission)."
            ),
        )

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    channel_name = channel.lstrip("#").lower()

    async with httpx.AsyncClient(timeout=httpx_timeout_default) as client:
        channel_id = channel if channel.upper().startswith(("C", "G", "D")) and channel.isupper() else None

        if not channel_id:
            try:
                list_resp = await client.get(
                    "https://slack.com/api/conversations.list",
                    headers=headers,
                    params={"types": "public_channel,private_channel", "limit": 200},
                )
                list_resp.raise_for_status()
                list_data = list_resp.json()
            except httpx.HTTPError as exc:
                logger.warning("Slack channel lookup failed for user_id %s: %s", user.id, exc)
                return SlackMessageResult(
                    connected=True, success=False, channel=channel, text=text,
                    error=f"Couldn't reach Slack to find that channel: {type(exc).__name__}.",
                )

            if not list_data.get("ok"):
                return SlackMessageResult(
                    connected=True, success=False, channel=channel, text=text,
                    error=f"Slack API error: {list_data.get('error', 'unknown_error')}",
                )

            for c in list_data.get("channels", []):
                if c.get("name", "").lower() == channel_name:
                    channel_id = c.get("id")
                    break

            if not channel_id:
                return SlackMessageResult(
                    connected=True, success=False, channel=channel, text=text,
                    error=f"Couldn't find a Slack channel named '{channel}'.",
                )

        try:
            post_resp = await client.post(
                "https://slack.com/api/chat.postMessage",
                headers=headers,
                json={"channel": channel_id, "text": text},
            )
        except httpx.HTTPError as exc:
            logger.warning("Slack message send request failed for user_id %s: %s", user.id, exc)
            return SlackMessageResult(
                connected=True, success=False, channel=channel, text=text, channel_id=channel_id,
                error=f"Couldn't reach Slack to send the message: {type(exc).__name__}.",
            )

    post_data = post_resp.json()
    if not post_data.get("ok"):
        error_code = post_data.get("error", "unknown_error")
        logger.warning("Slack message send failed for user_id %s: %s", user.id, error_code)
        if error_code in ("not_authed", "invalid_auth", "token_expired", "missing_scope"):
            return SlackMessageResult(
                connected=False, success=False, channel=channel, text=text, channel_id=channel_id,
                error="Slack rejected the request — reconnect Slack to refresh send permission.",
            )
        return SlackMessageResult(
            connected=True, success=False, channel=channel, text=text, channel_id=channel_id,
            error=f"Slack API error: {error_code}",
        )

    logger.info("Slack message sent for user_id %s: channel_id=%s", user.id, channel_id)
    return SlackMessageResult(
        connected=True, success=True, channel=channel, text=text, channel_id=channel_id,
    )
