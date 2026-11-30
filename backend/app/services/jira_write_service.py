"""Jira Ticket Creation Service — creates a real Jira issue, only after the
user has explicitly confirmed it via the pending-action flow (see
pending_action_service.py). This module never decides on its own whether to
create a ticket — the chat layer only calls create_jira_issue() once the
user has said yes to a previously-proposed draft.
"""
import logging
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.services.briefing_service import get_decrypted_token, httpx_timeout_default

logger = logging.getLogger("eaios.jira_write")


@dataclass
class JiraIssueResult:
    """Outcome of attempting to create a Jira issue."""
    connected: bool
    success: bool
    summary: str
    description: str
    issue_key: str | None = None
    url: str | None = None
    error: str | None = None


async def create_jira_issue(
    db: AsyncSession, user: User, summary: str, description: str,
) -> JiraIssueResult:
    """Create a real Jira issue in the user's first accessible project.

    Returns a result describing what happened — never raises for expected
    failure cases (not connected, wrong scope, no accessible project, Jira
    API error) so the chat tool layer can always produce a clean answer.
    """
    summary = (summary or "").strip()
    description = (description or "").strip()

    if not summary:
        return JiraIssueResult(
            connected=True, success=False, summary=summary, description=description,
            error="A ticket needs at least a summary/title.",
        )

    # read:jira-work does NOT grant issue creation — require the specific
    # "write" scope so a read-only connection fails with a clear, correct
    # reason instead of a confusing 403 from Atlassian.
    token = await get_decrypted_token(db, user.id, ["jira"], required_scope_keyword="write")
    if not token:
        return JiraIssueResult(
            connected=False, success=False, summary=summary, description=description,
            error=(
                "Jira isn't connected with permission to create tickets. "
                "Reconnect Jira in the Integrations settings page to grant "
                "this access (existing read-only connections need to be "
                "reconnected to pick up the new permission)."
            ),
        )

    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    async with httpx.AsyncClient(timeout=httpx_timeout_default) as client:
        try:
            res_resources = await client.get(
                "https://api.atlassian.com/oauth/token/accessible-resources",
                headers=headers,
            )
            res_resources.raise_for_status()
            resources = res_resources.json()
        except httpx.HTTPError as exc:
            logger.warning("Jira accessible-resources lookup failed for user_id %s: %s", user.id, exc)
            return JiraIssueResult(
                connected=True, success=False, summary=summary, description=description,
                error=f"Couldn't reach Jira: {type(exc).__name__}.",
            )

        if not resources or not isinstance(resources, list):
            return JiraIssueResult(
                connected=True, success=False, summary=summary, description=description,
                error="No accessible Jira site found for this account.",
            )
        cloud_id = resources[0].get("id")

        try:
            res_projects = await client.get(
                f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/project/search",
                headers=headers,
                params={"maxResults": 1},
            )
            res_projects.raise_for_status()
            projects = res_projects.json().get("values", [])
        except httpx.HTTPError as exc:
            logger.warning("Jira project lookup failed for user_id %s: %s", user.id, exc)
            return JiraIssueResult(
                connected=True, success=False, summary=summary, description=description,
                error=f"Couldn't look up a Jira project to create the ticket in: {type(exc).__name__}.",
            )

        if not projects:
            return JiraIssueResult(
                connected=True, success=False, summary=summary, description=description,
                error="No accessible Jira project found to create a ticket in.",
            )
        project_key = projects[0].get("key")

        try:
            res_create = await client.post(
                f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3/issue",
                headers=headers,
                json={
                    "fields": {
                        "project": {"key": project_key},
                        "summary": summary,
                        "description": {
                            "type": "doc",
                            "version": 1,
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": [{"type": "text", "text": description or summary}],
                                }
                            ],
                        },
                        "issuetype": {"name": "Task"},
                    }
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("Jira issue creation request failed for user_id %s: %s", user.id, exc)
            return JiraIssueResult(
                connected=True, success=False, summary=summary, description=description,
                error=f"Couldn't reach Jira to create the ticket: {type(exc).__name__}.",
            )

    if res_create.status_code in (401, 403):
        logger.warning("Jira issue creation returned %d for user_id %s", res_create.status_code, user.id)
        return JiraIssueResult(
            connected=False, success=False, summary=summary, description=description,
            error="Jira rejected the request — reconnect Jira to refresh ticket-creation permission.",
        )
    if res_create.status_code not in (200, 201):
        logger.warning(
            "Jira issue creation failed (%d) for user_id %s: %s",
            res_create.status_code, user.id, res_create.text[:200],
        )
        return JiraIssueResult(
            connected=True, success=False, summary=summary, description=description,
            error=f"Jira API returned an error (status {res_create.status_code}).",
        )

    data = res_create.json()
    issue_key = data.get("key")
    logger.info("Jira issue created for user_id %s: issue_key=%s", user.id, issue_key)
    return JiraIssueResult(
        connected=True, success=True, summary=summary, description=description,
        issue_key=issue_key,
        url=f"https://api.atlassian.com/ex/jira/{cloud_id}/browse/{issue_key}" if issue_key else None,
    )
