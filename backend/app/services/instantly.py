"""
Instantly client: the service that sends the cold outreach emails.

Resend (used for invoices, receipts and alerts) bans cold email, so outreach
goes through Instantly, which allows it. Instantly owns the mailboxes, the
spacing between emails and the pause when someone replies. We write the emails
and decide who gets them: one campaign holds four empty steps, and each
business carries its own four subjects and bodies as custom variables.

API reference: https://developer.instantly.ai/api-reference
"""
import logging
from datetime import datetime
from html import escape
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

from ..config import get_settings
from .outreach_composer import STEP_GAP_DAYS, TOTAL_STEPS

logger = logging.getLogger(__name__)

BASE_URL = "https://api.instantly.ai/api/v2"
TIMEOUT_SECONDS = 20
MIN_WEBHOOK_SECRET_LENGTH = 24
WEBHOOK_HEADER = "X-Outreach-Key"
# Custom variable that ties an Instantly lead back to our prospect.
PROSPECT_VARIABLE = "pacProspectId"

# Instantly's list of time zones has no Los Angeles. Creston is UTC-7 all year,
# so the window is worked out in Los Angeles time and shifted for daylight
# saving (see schedule_for).
SCHEDULE_TIMEZONE = "America/Creston"
# The documentation does not say whether day 0 is Sunday or Monday. Days 1-4
# are weekdays either way, so a weekend send is impossible.
SCHEDULE_DAYS = {str(day): 1 <= day <= 4 for day in range(7)}

CAMPAIGN_ACTIVE = 1
CAMPAIGN_RUNNING_STATUSES = frozenset({1, 4})
# Instantly stopped the campaign itself.
CAMPAIGN_PROBLEMS = {
    -1: "Instantly says the sending mailboxes are unhealthy.",
    -2: "Instantly stopped the campaign because too many emails bounced.",
    -99: "Instantly suspended the account. Check your email from Instantly.",
}
MAILBOX_ACTIVE = 1


class InstantlyError(Exception):
    """
    A call that did not succeed. `status` is None when no answer arrived, in
    which case the request may or may not have taken effect.
    """

    def __init__(self, detail: str, status: Optional[int] = None):
        super().__init__(detail)
        self.detail = detail
        self.status = status

    @property
    def uncertain(self) -> bool:
        return self.status is None or self.status >= 500

    @property
    def account_problem(self) -> bool:
        """True when every other call would fail the same way."""
        return self.uncertain or self.status in _ACCOUNT_PROBLEMS


_ACCOUNT_PROBLEMS = {
    401: "Instantly refused the API key. Check INSTANTLY_API_KEY on Render.",
    402: "Your Instantly plan does not include API access, or has lapsed.",
    403: "The Instantly API key is missing permissions. Create one with all scopes.",
    429: "Instantly asked us to slow down. It will be tried again shortly.",
}


def is_configured() -> bool:
    return bool(get_settings().INSTANTLY_API_KEY) and webhook_secret_ready()


def webhook_secret_ready() -> bool:
    return len(get_settings().INSTANTLY_WEBHOOK_SECRET or "") >= MIN_WEBHOOK_SECRET_LENGTH


async def _request(method: str, path: str, *, json: Optional[dict] = None,
                   params: Optional[dict] = None) -> dict:
    key = get_settings().INSTANTLY_API_KEY
    if not key:
        raise InstantlyError("INSTANTLY_API_KEY is not set on the server.", 401)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.request(
                method, f"{BASE_URL}{path}", json=json, params=params,
                headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as exc:
        logger.warning("Instantly %s %s: no answer (%s)", method, path, type(exc).__name__)
        raise InstantlyError("Instantly did not answer. It will be tried again.") from exc

    if response.status_code >= 400:
        # The body can repeat the contact's details, so only the code is logged.
        logger.warning("Instantly %s %s answered HTTP %s", method, path, response.status_code)
        detail = _ACCOUNT_PROBLEMS.get(response.status_code) or _message_from(response)
        raise InstantlyError(detail, response.status_code)
    if not response.content:
        return {}
    try:
        data = response.json()
    except ValueError as exc:
        raise InstantlyError("Instantly sent an answer that could not be read.") from exc
    return data if isinstance(data, dict) else {}


def _message_from(response: httpx.Response) -> str:
    try:
        message = response.json().get("message")
    except (ValueError, AttributeError):
        message = None
    text = str(message)[:200] if message else f"HTTP {response.status_code}"
    return f"Instantly refused the request: {text}"


def _id_of(data: dict) -> str:
    identifier = data.get("id")
    if not isinstance(identifier, str) or not identifier:
        raise InstantlyError("Instantly did not return an id for the new record.")
    return identifier


# ── Content (pure) ────────────────────────────────────────────────────

def _no_templates(text: str) -> str:
    """Instantly expands {{...}}; a business name must never trigger that."""
    while "{{" in text or "}}" in text:
        text = text.replace("{{", "{").replace("}}", "}")
    return text


def to_html(text: str) -> str:
    """Plain text to the simple HTML Instantly expects for an email body."""
    return escape(_no_templates(text), quote=False).replace("\r\n", "\n").replace("\n", "<br/>")


def subject_variable(step: int) -> str:
    return f"pacSubject{step + 1}"


def body_variable(step: int) -> str:
    return f"pacBody{step + 1}"


def email_variables(emails: List[dict], footer: str) -> Dict[str, str]:
    """The custom variables that carry one business's emails."""
    variables = {}
    for step, email in enumerate(emails):
        variables[subject_variable(step)] = " ".join(_no_templates(email["subject"]).split())
        variables[body_variable(step)] = to_html(f"{email['body']}\n\n{footer}")
    return variables


def campaign_steps(count: int = TOTAL_STEPS) -> List[dict]:
    """Empty steps whose text comes entirely from each lead's variables."""
    return [{
        "type": "email",
        # Instantly's delay is the wait before the NEXT email.
        "delay": STEP_GAP_DAYS[step + 1] if step + 1 < count else 1,
        "delay_unit": "days",
        "variants": [{"subject": "{{%s}}" % subject_variable(step),
                      "body": "{{%s}}" % body_variable(step)}],
    } for step in range(count)]


def schedule_for(now_utc: datetime) -> dict:
    """The weekday sending window, in the time zone Instantly understands."""
    settings = get_settings()
    moment = now_utc.replace(tzinfo=ZoneInfo("UTC"))
    ours = moment.astimezone(ZoneInfo(settings.OUTREACH_TIMEZONE)).utcoffset()
    theirs = moment.astimezone(ZoneInfo(SCHEDULE_TIMEZONE)).utcoffset()
    shift = int((theirs - ours).total_seconds() // 3600)
    start = min(settings.OUTREACH_WINDOW_START_HOUR + shift, 22)
    end = min(settings.OUTREACH_WINDOW_END_HOUR + shift, 23)
    return {"schedules": [{
        "name": "Weekday business hours",
        "timing": {"from": f"{start:02d}:00", "to": f"{end:02d}:00"},
        "days": dict(SCHEDULE_DAYS),
        "timezone": SCHEDULE_TIMEZONE,
    }]}


# ── Mailboxes and campaigns ───────────────────────────────────────────

async def list_mailboxes() -> List[dict]:
    data = await _request("GET", "/accounts", params={"limit": 100})
    return [item for item in data.get("items") or [] if isinstance(item, dict)]


def _campaign_body(name: str, mailboxes: List[str], daily_limit: int) -> dict:
    return {
        "name": name,
        "email_list": mailboxes,
        "daily_limit": daily_limit,
        "stop_on_reply": True,
        "stop_on_auto_reply": False,
        # Tracking pixels and rewritten links hurt delivery. Clicks are counted
        # when the booking page opens.
        "open_tracking": False,
        "link_tracking": False,
        "insert_unsubscribe_header": True,
        "allow_risky_contacts": False,
        "disable_bounce_protect": False,
    }


async def create_campaign(name: str, mailboxes: List[str], daily_limit: int,
                          now_utc: datetime) -> str:
    return _id_of(await _request("POST", "/campaigns", json={
        **_campaign_body(name, mailboxes, daily_limit),
        "campaign_schedule": schedule_for(now_utc),
        "sequences": [{"steps": campaign_steps()}],
    }))


async def create_test_campaign(name: str, mailboxes: List[str]) -> str:
    """One step, any time of day, so a test email arrives within minutes."""
    return _id_of(await _request("POST", "/campaigns", json={
        **_campaign_body(name, mailboxes, 5),
        "campaign_schedule": {"schedules": [{
            "name": "Any time", "timing": {"from": "00:00", "to": "23:59"},
            "days": {str(day): True for day in range(7)}, "timezone": SCHEDULE_TIMEZONE}]},
        "sequences": [{"steps": campaign_steps(1)}],
    }))


async def get_campaign(campaign_id: str) -> dict:
    return await _request("GET", f"/campaigns/{campaign_id}")


async def update_campaign(campaign_id: str, fields: dict) -> None:
    await _request("PATCH", f"/campaigns/{campaign_id}", json=fields)


async def activate_campaign(campaign_id: str) -> None:
    await _request("POST", f"/campaigns/{campaign_id}/activate")


async def pause_campaign(campaign_id: str) -> None:
    await _request("POST", f"/campaigns/{campaign_id}/pause")


# ── Leads ─────────────────────────────────────────────────────────────

async def add_lead(campaign_id: str, prospect: dict, to_email: str,
                   variables: Dict[str, str], *, allow_repeat: bool = False) -> Optional[str]:
    """
    Put one business into the campaign. Returns the lead id, or None when
    Instantly skipped it because it already has this address.
    """
    first, _, last = (prospect.get("contact_name") or "").strip().partition(" ")
    body = {
        "campaign": campaign_id,
        "email": to_email,
        "first_name": first or None,
        "last_name": last or None,
        "company_name": prospect.get("business_name"),
        "website": prospect.get("website"),
        "phone": prospect.get("phone"),
        "skip_if_in_workspace": not allow_repeat,
        "custom_variables": {**variables, PROSPECT_VARIABLE: str(prospect["id"])},
    }
    data = await _request("POST", "/leads", json={k: v for k, v in body.items() if v is not None})
    identifier = data.get("id")
    return identifier if isinstance(identifier, str) and identifier else None


async def list_leads(campaign_id: str, *, filter_name: Optional[str] = None,
                     email: Optional[str] = None, max_pages: int = 10) -> List[dict]:
    leads: List[dict] = []
    cursor = None
    for _ in range(max_pages):
        body = {"campaign": campaign_id, "limit": 100}
        if filter_name:
            body["filter"] = filter_name
        if email:
            body["contacts"] = [email]
        if cursor:
            body["starting_after"] = cursor
        data = await _request("POST", "/leads/list", json=body)
        leads.extend(item for item in data.get("items") or [] if isinstance(item, dict))
        cursor = data.get("next_starting_after")
        if not cursor:
            break
    return leads


async def find_lead(campaign_id: str, email: str) -> Optional[dict]:
    for lead in await list_leads(campaign_id, email=email, max_pages=1):
        if str(lead.get("email") or "").lower() == email.lower() and lead.get("id"):
            return lead
    return None


async def list_emails(campaign_id: str, email: str, email_type: str) -> List[dict]:
    """
    Emails exchanged with one business, oldest first. `email_type` is "sent"
    or "received". Instantly allows only 20 of these calls a minute.
    """
    data = await _request("GET", "/emails", params={
        "campaign_id": campaign_id, "lead": email, "email_type": email_type, "limit": 20})
    items = [item for item in data.get("items") or [] if isinstance(item, dict)]
    return sorted(items, key=lambda item: str(item.get("timestamp_email") or ""))


async def _delete(path: str) -> None:
    """Already gone counts as done."""
    try:
        await _request("DELETE", path)
    except InstantlyError as exc:
        if exc.status != 404:
            raise


async def delete_lead(lead_id: str) -> None:
    await _delete(f"/leads/{lead_id}")


async def block_address(email: str) -> None:
    """Add an address to Instantly's own do-not-contact list."""
    await _request("POST", "/block-lists-entries", json={"bl_value": email})


# ── Webhook ───────────────────────────────────────────────────────────

async def create_webhook(campaign_id: str) -> str:
    settings = get_settings()
    return _id_of(await _request("POST", "/webhooks", json={
        "name": "Pure Air California admin",
        "target_hook_url": f"{settings.PUBLIC_API_URL.rstrip('/')}/webhooks/instantly",
        "event_type": "all_events",
        "campaign": campaign_id,
        # Instantly does not sign its requests, so a shared secret proves origin.
        "headers": {WEBHOOK_HEADER: settings.INSTANTLY_WEBHOOK_SECRET},
    }))


async def webhook_is_off(webhook_id: str) -> bool:
    """Instantly switches a webhook off after repeated failed deliveries."""
    return (await _request("GET", f"/webhooks/{webhook_id}")).get("status") == -1


async def resume_webhook(webhook_id: str) -> None:
    await _request("POST", f"/webhooks/{webhook_id}/resume")


async def delete_webhook(webhook_id: str) -> None:
    await _delete(f"/webhooks/{webhook_id}")
