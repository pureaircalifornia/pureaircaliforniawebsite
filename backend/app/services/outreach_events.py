"""
What happens when Instantly tells us something: an email went out, somebody
replied, an address bounced, somebody opted out.

Events arrive two ways. The webhook is immediate. `sync_from_instantly` asks
for the same facts on a schedule, so a missed webhook never leaves a business
that answered marked as still waiting.
"""
import logging
import re
from datetime import datetime, timedelta
from html import escape
from typing import Optional

from ..config import get_settings
from ..database import get_outreach_collection, get_prospects_collection
from ..models.prospect import ENGAGEMENT_RANK, OutreachStatus, SequenceStatus
from . import instantly
from .email_sender import send_transactional_email
from .outreach_composer import TOTAL_STEPS
from .outreach_sequence import mark_step_sent, parse_time, stop_sequence, suppress, utcnow
from .outreach_state import update_state
from .prospect_quality import clean_business_name

logger = logging.getLogger(__name__)

MAX_REPLY_CHARS = 2000
# Instantly's code for an email sent by a campaign, not typed by a person.
SENT_FROM_CAMPAIGN = 1
OVERDUE_AFTER = timedelta(hours=20)
# Instantly allows 20 of these lookups a minute; the rest wait for the next hour.
PROGRESS_BATCH = 8

# Where the quoted copy of our own email starts. It contains the word
# "unsubscribe", so only what the person wrote above it may be read.
_QUOTE_START = re.compile(
    r"(?im)^\s*(>|on .{5,200}wrote:|from:\s|-{2,}\s*original message|_{5,}|sent from my )")
_ON_WROTE = re.compile(r"(?is)\bon .{5,200}?\bwrote:")
_OPT_OUT = re.compile(
    r"\b(unsubscribe|opt[ -]?out|remove (me|us)|take (me|us) off|(from|off) (your|the|this) (mailing |e-?mail )?list|"
    r"(stop|quit) (emailing|e-mailing|contacting|sending|writing|messaging)|"
    r"(do not|don't|dont|never) (e-?mail|contact|write( to)?|message) (me|us)|"
    r"no more e-?mails|not interested)\b", re.IGNORECASE)
# A bare "no" is missing on purpose: our emails ask "would it be a bad idea...?",
# so "no" is a yes.
_BARE_STOP = re.compile(r"^\W*(stop|no thanks|no thank you|remove)\W*$", re.IGNORECASE)


def own_words(reply: Optional[str]) -> str:
    """The part of a reply the person wrote, without the quoted email below it."""
    text = (reply or "").replace("’", "'")
    for pattern in (_QUOTE_START, _ON_WROTE):
        match = pattern.search(text)
        if match:
            text = text[:match.start()]
    return text.strip()[:MAX_REPLY_CHARS]


def asks_to_stop(words: str) -> bool:
    return bool(_BARE_STOP.match(words) or _OPT_OUT.search(words))


async def find_prospect(data: dict) -> Optional[dict]:
    """Match an Instantly event or lead to our prospect. Only strings reach a query."""
    prospects = get_prospects_collection()
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    prospect_id = data.get(instantly.PROSPECT_VARIABLE) or payload.get(instantly.PROSPECT_VARIABLE)
    if isinstance(prospect_id, str) and prospect_id:
        found = await prospects.find_one({"id": prospect_id})
        if found:
            return found
    email = data.get("lead_email") or data.get("email")
    if isinstance(email, str) and email:
        return await prospects.find_one({"outreach_email": email.strip().lower()})
    return None


def _address_in(data: dict) -> Optional[str]:
    email = data.get("lead_email") or data.get("email")
    return email.strip().lower() if isinstance(email, str) and "@" in email else None


async def _honour_without_record(event_type: str, data: dict) -> str:
    """
    The business was deleted here, but its address still counts: a "no" or a
    dead mailbox must hold if the same business is imported again.
    """
    address = _address_in(data)
    reason = None
    if event_type == "lead_unsubscribed":
        reason = "unsubscribed"
    elif event_type == "lead_not_interested":
        reason = "not interested"
    elif event_type == "email_bounced" and not _is_soft(data.get("bounce_type")):
        reason = "bounced"
    elif event_type == "reply_received" and asks_to_stop(own_words(_reply_text(data))):
        reason = "asked to stop in a reply"
    if not address or not reason:
        return "ignored"
    await suppress(address, reason)
    return "suppressed"


def _is_soft(bounce_type: object) -> bool:
    """A full mailbox is not a dead address."""
    return str(bounce_type or "unknown").lower() == "soft"


def _reply_text(data: dict) -> Optional[str]:
    reply = data.get("reply_text") or data.get("reply_text_snippet")
    return reply if isinstance(reply, str) else None


async def _was_written_to(prospect: dict) -> None:
    """They answered or bounced, so the first email went out even if that notice got lost."""
    if not prospect.get("emails_sent"):
        await mark_step_sent(prospect, 0)


# ── One handler per kind of news ──────────────────────────────────────

async def _stamp(prospect: dict, field: str, step: Optional[int] = None) -> None:
    now = utcnow().isoformat()
    if not prospect.get(field):
        await get_prospects_collection().update_one({"id": prospect["id"]}, {"$set": {field: now}})
    if step is not None:
        await get_outreach_collection().update_one(
            {"prospect_id": prospect["id"], "step": step, "status": "sent"},
            {"$set": {field: now}})


def _addresses(prospect: dict) -> set:
    return set(filter(None, (prospect.get("outreach_email"), prospect.get("contact_email"))))


async def record_reply(prospect: dict, reply: Optional[str] = None) -> None:
    """Stop the sequence, honour a "stop" in the reply, and tell the owner."""
    first_news = not prospect.get("replied_at")
    await _was_written_to(prospect)
    words = own_words(reply)
    await _stamp(prospect, "replied_at")
    if asks_to_stop(words):
        for address in _addresses(prospect):
            await suppress(address, "asked to stop in a reply")
        status = OutreachStatus.not_interested
    else:
        status = OutreachStatus.replied
    # Anything a person already recorded (interested, booked, won) is kept.
    still_open = prospect.get("outreach_status", "not_contacted") in ENGAGEMENT_RANK
    opted_out = status is OutreachStatus.not_interested
    replace = still_open or (opted_out and prospect.get("outreach_status") == "replied")
    await stop_sequence(prospect["id"], status if replace else None, release=False)
    if first_news:
        await _tell_owner(prospect, words, opted_out)


async def record_bounce(prospect: dict, bounce_type: object) -> None:
    if _is_soft(bounce_type):
        return
    await _was_written_to(prospect)
    for address in {prospect.get("outreach_email") or prospect.get("contact_email")} - {None}:
        await suppress(address, "bounced")
    await _stamp(prospect, "bounced_at")
    await stop_sequence(prospect["id"], OutreachStatus.bounced, release=False)
    logger.info("Prospect %s bounced; suppressed", prospect["id"])


async def record_unsubscribe(prospect: dict) -> None:
    await _was_written_to(prospect)
    for address in _addresses(prospect):
        await suppress(address, "unsubscribed")
    await _stamp(prospect, "unsubscribed_at")
    await stop_sequence(prospect["id"], OutreachStatus.unsubscribed, release=False)


# Labels somebody set on the conversation inside Instantly.
_LABELS = {
    "lead_interested": OutreachStatus.interested,
    "lead_meeting_booked": OutreachStatus.meeting_scheduled,
    "lead_wrong_person": OutreachStatus.replied,
    "lead_not_interested": OutreachStatus.not_interested,
}


async def apply_event(event_type: str, data: dict) -> str:
    """Act on one webhook event. Returns what was done, for the log."""
    if event_type == "account_error":
        await update_state(mailbox_warning="Instantly reported a problem with a sending mailbox. "
                                      "Open Instantly and check your email accounts.")
        return "noted"

    prospect = await find_prospect(data)
    if not prospect:
        return await _honour_without_record(event_type, data)

    if event_type == "email_sent":
        try:
            step = int(data.get("step")) - 1      # Instantly counts from 1
        except (TypeError, ValueError):
            return "ignored"
        await mark_step_sent(prospect, step)
    elif event_type == "reply_received":
        await record_reply(prospect, _reply_text(data))
    elif event_type == "email_bounced":
        await record_bounce(prospect, data.get("bounce_type"))
    elif event_type == "lead_unsubscribed":
        await record_unsubscribe(prospect)
    elif event_type in _LABELS:
        status = _LABELS[event_type]
        if status is OutreachStatus.not_interested:
            for address in _addresses(prospect):
                await suppress(address, "not interested")
        if prospect.get("outreach_status") not in ("unsubscribed", "bounced"):
            # After a reply Instantly has stopped, and the conversation is kept.
            # Without one, a label alone might not stop the follow-ups.
            await stop_sequence(prospect["id"], status, release=not prospect.get("replied_at"))
    else:
        return "ignored"
    return "ok"


async def _latest_reply(campaign_id: str, prospect: dict) -> Optional[str]:
    """What they wrote, so that a "stop" counts even when the webhook was missed."""
    try:
        received = await instantly.list_emails(campaign_id, prospect["outreach_email"], "received")
    except instantly.InstantlyError as exc:
        # That they answered matters more than what they wrote.
        logger.warning("Could not read a reply from Instantly: %s", exc)
        return None
    bodies = [item["body"].get("text") for item in received if isinstance(item.get("body"), dict)]
    texts = [own_words(text) for text in bodies if isinstance(text, str)]
    # A "stop" in any of them counts, not only in the last one.
    return next((text for text in texts if asks_to_stop(text)), texts[-1] if texts else None)


async def sync_from_instantly(campaign_id: str) -> dict:
    """Catch up on replies, bounces and opt-outs the webhook may have missed."""
    counts = {"replied": 0, "bounced": 0, "unsubscribed": 0}
    for name, filter_name, seen_field in (
            ("unsubscribed", "FILTER_VAL_UNSUBSCRIBED", "unsubscribed_at"),
            ("bounced", "FILTER_VAL_BOUNCED", "bounced_at"),
            ("replied", "FILTER_VAL_REPLIED", "replied_at")):
        for lead in await instantly.list_leads(campaign_id, filter_name=filter_name):
            prospect = await find_prospect(lead)
            if not prospect:
                event = {"unsubscribed": "lead_unsubscribed", "bounced": "email_bounced"}.get(name)
                if event:
                    await _honour_without_record(event, {"lead_email": lead.get("email")})
                continue
            if prospect.get(seen_field):
                continue
            if name == "unsubscribed":
                await record_unsubscribe(prospect)
            elif name == "bounced":
                await record_bounce(prospect, "hard")
            else:
                await record_reply(prospect, await _latest_reply(campaign_id, prospect))
            counts[name] += 1
    return counts


async def sync_progress(campaign_id: str, now: datetime) -> int:
    """
    Ask Instantly about the businesses whose next email should have gone out by
    now and was never reported. Returns how many emails were caught up on.
    """
    prospects = get_prospects_collection()
    overdue = await prospects.find({
        "sequence_status": SequenceStatus.active.value, "instantly_campaign_id": campaign_id,
        "next_touch_at": {"$lte": (now - OVERDUE_AFTER).isoformat()},
    }).sort("progress_checked_at", 1).limit(PROGRESS_BATCH).to_list(length=PROGRESS_BATCH)
    found = 0
    for prospect in overdue:
        # Noted first, so one address that keeps failing cannot hold up the rest.
        await prospects.update_one(
            {"id": prospect["id"]}, {"$set": {"progress_checked_at": now.isoformat()}})
        sent = await instantly.list_emails(campaign_id, prospect["outreach_email"], "sent")
        from_campaign = [item for item in sent if item.get("ue_type") == SENT_FROM_CAMPAIGN]
        for step, item in enumerate(from_campaign[:TOTAL_STEPS]):
            if await mark_step_sent(prospect, step, parse_time(item.get("timestamp_email"))):
                found += 1
    return found


# ── Telling the owner ─────────────────────────────────────────────────

async def email_owner(subject: str, html: str, key: str) -> bool:
    """Mail to the owner's own address, so this one may go through Resend."""
    settings = get_settings()
    if not settings.OWNER_NOTIFY_EMAIL:
        return False
    return await send_transactional_email(
        settings.OWNER_NOTIFY_EMAIL, " ".join(subject.split()), html, settings,
        idempotency_key=key, use_resend=bool(settings.RESEND_API_KEY))


async def _tell_owner(prospect: dict, words: str, opted_out: bool) -> None:
    business = clean_business_name(prospect.get("business_name") or "") or "A business"
    phone = prospect.get("phone") or "no phone on file"
    lead = ("They asked not to be written to again, so they are now on the do-not-contact list."
            if opted_out else
            "The follow-up emails have stopped. Answer them from your Instantly inbox.")
    quote = (f'<blockquote style="margin:16px 0;padding:12px;background:#f2f7f7;'
             f'white-space:pre-wrap;">{escape(words)}</blockquote>' if words else "")
    html = (f"<p><strong>{escape(business)}</strong> answered your outreach email.</p>{quote}"
            f"<p>{lead}</p><p>Contact: {escape(prospect.get('contact_name') or 'unknown')}, "
            f"{escape(str(phone))}</p>")
    try:
        await email_owner(f"Reply from {business}", html, f"outreach-reply:{prospect['id']}")
    except Exception:
        logger.exception("Could not email the owner about a reply")
