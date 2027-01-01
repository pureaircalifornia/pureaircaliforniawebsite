"""
Outreach sequence engine.

One place decides whether a business may be emailed (`check_start`), hands its
four emails to Instantly (`start_sequence`), records each one as it goes out
(`mark_step_sent`) and takes the business out again when it answers, books,
bounces or opts out (`stop_sequence`).

Nothing here sends mail itself, and there is no fallback to Resend or
SendGrid: those carry customer mail, and cold email would get them shut off.
"""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from ..config import get_settings
from ..database import (
    get_outreach_collection, get_outreach_removals_collection, get_prospects_collection,
    get_suppressions_collection,
)
from ..models.prospect import (
    ENGAGEMENT_RANK, SEQUENCE_STOP_STATUSES, SUPPRESSED_STATUSES,
    OutreachStatus, SequenceStatus,
)
from . import instantly
from .email_outreach import footer_text
from .outreach_composer import STEP_GAP_DAYS, TOTAL_STEPS, compose_sequence
from .outreach_state import (
    daily_allowance, get_state, local_day, release_slot, reserve_slot, sending_blocker,
)
from .prospect_quality import SENDABLE_GRADES, grade_email
from .subject_testing import choose_opening, opening_results

logger = logging.getLogger(__name__)

# A start that got no clear answer from Instantly is looked up after this long.
UNCERTAIN_START_MINUTES = 15
CLEANUP_BATCH = 50
CLEANUP_SECONDS = 30
LIMIT_REACHED = "Today's limit"

# A booking or a won job is the outcome that matters; a later bounce or
# unsubscribe still suppresses the address but does not erase it.
_WON_STATUSES = frozenset({OutreachStatus.meeting_scheduled.value,
                           OutreachStatus.converted.value})


def utcnow() -> datetime:
    return datetime.utcnow()


# ── Scheduling (pure) ─────────────────────────────────────────────────

def next_touch_at(step_just_sent: int, sent_at: datetime) -> Optional[datetime]:
    """When the touch after `step_just_sent` is due, or None if that was the last."""
    following = step_just_sent + 1
    if following >= TOTAL_STEPS:
        return None
    due = sent_at + timedelta(days=STEP_GAP_DAYS[following])
    # Never schedule onto a weekend; business inboxes are read on weekdays.
    while due.weekday() >= 5:
        due += timedelta(days=1)
    return due


# ── Suppression ───────────────────────────────────────────────────────

async def is_suppressed(email: str) -> bool:
    record = await get_suppressions_collection().find_one({"email": email.strip().lower()})
    return record is not None


async def suppress(email: Optional[str], reason: str) -> None:
    """Record that an address must never be emailed again. Idempotent."""
    if not email:
        return
    await get_suppressions_collection().update_one(
        {"email": email.strip().lower()},
        {"$setOnInsert": {"email": email.strip().lower(), "reason": reason,
                          "created_at": utcnow().isoformat(), "sender_synced": False}},
        upsert=True,
    )


async def release_from_sender(prospect: dict) -> None:
    """
    Make sure Instantly sends this business nothing more. The removal is
    written down first and carried out by `clean_up_sender`, so a business
    that opted out is still removed if Instantly is down at that moment.
    """
    if not prospect.get("outreach_started_at") or prospect.get("sender_released_at"):
        return
    now = utcnow().isoformat()
    await get_outreach_collection().update_many(
        {"prospect_id": prospect["id"], "status": "scheduled"}, {"$set": {"status": "cancelled"}})
    await get_outreach_removals_collection().insert_one({
        "id": str(uuid.uuid4()),
        "prospect_id": prospect["id"],
        "lead_id": prospect.get("instantly_lead_id"),
        "email": prospect.get("outreach_email"),
        "campaign_id": prospect.get("instantly_campaign_id"),
        "created_at": now,
        "attempts": 0,
        "busy_until": "",
    })
    await get_prospects_collection().update_one(
        {"id": prospect["id"]}, {"$set": {"sender_released_at": now}})


async def stop_sequence(prospect_id: str, status: Optional[OutreachStatus] = None,
                        sequence_status: SequenceStatus = SequenceStatus.stopped,
                        *, release: bool = True) -> None:
    """
    End automated follow-ups, optionally recording why. Pass release=False only
    when Instantly itself reported the reason and has already stopped.
    """
    prospects = get_prospects_collection()
    current = await prospects.find_one({"id": prospect_id})
    if not current:
        return
    if release:
        # First, so that a restart halfway can only stop too much, not too little.
        await release_from_sender(current)
    update = {"sequence_status": sequence_status.value, "next_touch_at": None,
              "updated_at": utcnow().isoformat()}
    if status:
        already_won = current.get("outreach_status") in _WON_STATUSES
        if not already_won or status.value in _WON_STATUSES:
            update["outreach_status"] = status.value
    await prospects.update_one({"id": prospect_id}, {"$set": update})
    if not release:
        await get_outreach_collection().update_many(
            {"prospect_id": prospect_id, "status": "scheduled"},
            {"$set": {"status": "cancelled"}})


async def mark_engaged(prospect: dict, status: OutreachStatus, timestamp_field: str) -> None:
    """
    Record an open or a click. Moves the status up the engagement ladder only;
    a prospect a person has already marked replied, booked or not interested
    is never changed by a tracking event.
    """
    now = utcnow().isoformat()
    update = {"updated_at": now}
    if not prospect.get(timestamp_field):
        update[timestamp_field] = now
    current = ENGAGEMENT_RANK.get(prospect.get("outreach_status", "not_contacted"))
    if current is not None and current < ENGAGEMENT_RANK[status.value]:
        update["outreach_status"] = status.value
    await get_prospects_collection().update_one({"id": prospect["id"]}, {"$set": update})


async def ensure_public_token(prospect: dict) -> dict:
    """
    Give a prospect its link token if it has none, and return the prospect.

    Records saved before tokens existed have none; without one their emails
    would carry no unsubscribe link and their booking would not be recognised.
    """
    if prospect.get("public_token"):
        return prospect
    token = uuid.uuid4().hex
    await get_prospects_collection().update_one(
        {"id": prospect["id"]}, {"$set": {"public_token": token}})
    return {**prospect, "public_token": token}


# ── Send gate ─────────────────────────────────────────────────────────

async def emails_sent_last_24h() -> int:
    since = (utcnow() - timedelta(hours=24)).isoformat()
    return await get_outreach_collection().count_documents({
        "sent_at": {"$gte": since}, "status": "sent", "dry_run": {"$ne": True},
    })


def _is_confirmed(prospect: dict, address: str) -> bool:
    return bool(prospect.get("contact_email_confirmed")
                and (prospect.get("contact_email") or "").lower() == address)


def email_grade_for(prospect: dict, to_email: str) -> str:
    """
    Grade an address for sending.

    Only two things block a send: a malformed or dead mailbox, and an address
    that enrichment generated from a pattern and nobody has confirmed. An
    address a person typed in or explicitly confirmed is their call, even when
    it lives on a different domain from the property's website (a management
    company's address, for example).
    """
    address = to_email.strip().lower()
    source = ""
    for found in prospect.get("found_emails") or []:
        if isinstance(found, dict) and (found.get("email") or "").lower() == address:
            source = found.get("source", "")
            break
    return grade_email(address, None, "" if _is_confirmed(prospect, address) else source)


def is_of_unknown_origin(prospect: dict, to_email: str) -> bool:
    """
    True for a stored contact that nobody confirmed and that we cannot trace to
    a website, a business listing or Apollo. The previous scanner saved guessed
    addresses this way and kept no record of which ones were guesses.
    """
    address = to_email.strip().lower()
    if _is_confirmed(prospect, address) or (
            (prospect.get("contact_email") or "").lower() != address):
        return False
    return not any(
        isinstance(entry, dict) and (entry.get("email") or "").lower() == address
        for entry in prospect.get("found_emails") or [])


async def check_sendable(prospect: dict, to_email: str) -> Optional[str]:
    """Return a human-readable reason this address must not be emailed, or None."""
    if prospect.get("outreach_status") in SUPPRESSED_STATUSES:
        return "This prospect opted out, bounced or said no. They will not be emailed again."
    if await is_suppressed(to_email):
        return "This address is on the do-not-contact list."
    if is_of_unknown_origin(prospect, to_email):
        return ("There is no record of where this address came from, and the old scanner "
                "sometimes stored a guessed address. Use \"Look up contacts again\" or re-save the email to "
                "confirm it before sending.")
    grade = email_grade_for(prospect, to_email)
    if grade not in SENDABLE_GRADES:
        return ("This address is a guess or is not a real mailbox. Sending to it risks a "
                "bounce. Confirm the address on their website or by phone first.")
    return None


async def _already_contacted_elsewhere(prospect: dict, to_email: str) -> bool:
    """
    One manager often runs several listed buildings; write to them once. The
    email history also covers deleted businesses and the previous system.
    """
    others = {"id": {"$ne": prospect["id"]}}
    count = get_prospects_collection().count_documents
    return bool(
        await count({"outreach_email": to_email, **others})
        or await count({"contact_email": to_email, "emails_sent": {"$gt": 0}, **others})
        or await get_outreach_collection().count_documents({
            "to_email": to_email, "status": "sent", "dry_run": {"$ne": True},
            "prospect_id": {"$ne": prospect["id"]}}))


async def started_today(now: datetime) -> int:
    return await get_prospects_collection().count_documents({"outreach_start_day": local_day(now)})


async def check_start(prospect: dict, to_email: Optional[str], state: dict,
                      *, automatic: bool = False) -> Optional[str]:
    """Return a human-readable reason this business must not be started, or None."""
    blocked = sending_blocker(state)
    if blocked:
        return blocked
    if not to_email:
        return "No contact email yet."
    if prospect.get("sequence_status") == SequenceStatus.active.value:
        return "Already in the sequence."
    if prospect.get("outreach_status") in SUPPRESSED_STATUSES:
        return await check_sendable(prospect, to_email)
    if prospect.get("outreach_status") in SEQUENCE_STOP_STATUSES:
        return "Already replied or booked. Write to them from your own inbox."
    if int(prospect.get("emails_sent") or 0) > 0:
        return ("They already received the first email, and a sequence cannot be restarted "
                "halfway. Write to them from your own inbox.")
    if prospect.get("outreach_unconfirmed"):
        return ("Instantly can no longer confirm whether they were already emailed. Write to "
                "them from your own inbox.")
    to_email = to_email.strip().lower()
    blocked = await check_sendable(prospect, to_email)
    if blocked:
        return blocked
    if await _already_contacted_elsewhere(prospect, to_email):
        return "This address was already emailed for another listing."
    # By business too: until the old lead is gone we cannot know whether the
    # first email went out to their previous address.
    if await get_outreach_removals_collection().count_documents(
            {"$or": [{"email": to_email}, {"prospect_id": prospect["id"]}]}):
        return "They are still being taken out of an earlier sequence. Try again in an hour."
    allowed, why = daily_allowance(state, automatic=automatic)
    if await started_today(utcnow()) >= allowed:
        return _limit_message(allowed, why)
    return None


def _limit_message(allowed: int, why: str) -> str:
    return f"{LIMIT_REACHED} of {allowed} new businesses is reached (set by {why})."


# ── Starting ──────────────────────────────────────────────────────────

async def _claim_start(prospect: dict, to_email: str, now: datetime) -> bool:
    """
    Only one caller can start a business, so a double click starts it once. The
    conditions are checked again here, in the same step: somebody may have
    replied, booked or opted out since the record was read.
    """
    result = await get_prospects_collection().update_one(
        {"id": prospect["id"], "sequence_status": {"$ne": SequenceStatus.active.value},
         "outreach_status": {"$nin": sorted(SEQUENCE_STOP_STATUSES)},
         "emails_sent": {"$in": [0, None]}},
        {"$set": {
            "sequence_status": SequenceStatus.active.value, "sequence_step": 0,
            "outreach_started_at": now.isoformat(), "outreach_start_day": local_day(now),
            "outreach_email": to_email, "next_touch_at": now.isoformat(),
            "instantly_lead_id": None, "sender_released_at": None,
            "contact_email": prospect.get("contact_email") or to_email,
            "updated_at": now.isoformat(),
        }})
    if result.modified_count != 1:
        return False
    # Emails cancelled by an earlier pause must not be mistaken for the new ones.
    await get_outreach_collection().update_many(
        {"prospect_id": prospect["id"], "status": "cancelled"}, {"$set": {"status": "replaced"}})
    return True


async def _undo_start(prospect: dict) -> None:
    """Nothing reached Instantly, so put the business back as it was."""
    await get_outreach_collection().update_many(
        {"prospect_id": prospect["id"], "status": "scheduled"}, {"$set": {"status": "failed"}})
    current = await get_prospects_collection().find_one({"id": prospect["id"]}) or prospect
    await release_slot(current.get("outreach_start_day"))
    await get_prospects_collection().update_one(
        {"id": prospect["id"]},
        {"$set": {"outreach_started_at": None, "outreach_start_day": None,
                  "outreach_email": None, "updated_at": utcnow().isoformat()}})
    await get_prospects_collection().update_one(
        {"id": prospect["id"], "sequence_status": SequenceStatus.active.value},
        {"$set": {"sequence_status": SequenceStatus.none.value, "next_touch_at": None}})


async def start_sequence(
    prospect: dict,
    *,
    state: Optional[dict] = None,
    to_email: Optional[str] = None,
    first_email: Optional[dict] = None,
    opening_stats: Optional[Dict[str, dict]] = None,
    automatic: bool = False,
    started_by: Optional[str] = None,
) -> Optional[str]:
    """
    Hand a business and its four emails to Instantly. Returns None on success,
    or the reason it was not started. `first_email` ({subject, body}) replaces
    our first email with one a person edited. Raises InstantlyError when
    Instantly itself fails.
    """
    state = state or await get_state()
    to_email = (to_email or prospect.get("contact_email") or "").strip().lower()
    blocked = await check_start(prospect, to_email, state, automatic=automatic)
    if blocked:
        return blocked

    prospect = await ensure_public_token(prospect)
    if first_email is None:
        variant = choose_opening(
            prospect, opening_stats if opening_stats is not None else await opening_results())
        prospect = {**prospect, "opening_variant": variant}
    emails = compose_sequence(prospect)
    if first_email:
        edited = (first_email["subject"] != emails[0]["subject"])
        # A subject a person rewrote must not count for or against our version.
        emails[0] = {**emails[0], "subject": first_email["subject"], "body": first_email["body"],
                     "template_id": None if edited else emails[0]["template_id"]}

    now = utcnow()
    allowed, why = daily_allowance(state, automatic=automatic)
    if not await reserve_slot(local_day(now), allowed):
        return _limit_message(allowed, why)
    if not await _claim_start(prospect, to_email, now):
        await release_slot(local_day(now))
        return "They are already in the sequence, or have just answered or opted out."
    if "opening_variant" in prospect:
        await get_prospects_collection().update_one(
            {"id": prospect["id"]}, {"$set": {"opening_variant": prospect["opening_variant"]}})
    for email in emails:
        await get_outreach_collection().insert_one({
            "id": str(uuid.uuid4()),
            "prospect_id": prospect["id"],
            # Lets the unsubscribe link work even if the business is deleted.
            "public_token": prospect["public_token"],
            "to_email": to_email,
            "to_name": prospect.get("contact_name"),
            "subject": email["subject"],
            "body": email["body"],
            "created_at": now.isoformat(),
            "sent_at": None,
            "status": "scheduled",
            "dry_run": False,
            "provider": "instantly",
            "step": email["step"],
            "template_id": email["template_id"],
            "variant": email["variant"],
            "business_category": prospect.get("business_category"),
            "automated": automatic,
            "sent_by": started_by,
        })

    await get_prospects_collection().update_one(
        {"id": prospect["id"]}, {"$set": {"instantly_campaign_id": state["campaign_id"]}})
    try:
        lead_id = await instantly.add_lead(
            state["campaign_id"], prospect, to_email,
            instantly.email_variables(emails, footer_text(prospect["public_token"])))
    except instantly.InstantlyError as exc:
        # Without a clear answer the contact may be in Instantly already, so it
        # stays claimed until settle_uncertain_starts looks it up.
        if not exc.uncertain:
            await _undo_start(prospect)
        raise
    if not lead_id:
        await _undo_start(prospect)
        return "Instantly already has this address, so it was not added again."
    await get_prospects_collection().update_one(
        {"id": prospect["id"]}, {"$set": {"instantly_lead_id": lead_id}})
    latest = await get_prospects_collection().find_one({"id": prospect["id"]})
    if not latest or latest.get("sequence_status") != SequenceStatus.active.value:
        # They booked, opted out or were deleted while Instantly was answering.
        await clean_up_sender_quietly()
        return "They were stopped while being started, so no email goes out."
    logger.info("Outreach started for prospect %s (automatic=%s)", prospect["id"], automatic)
    return None


async def settle_uncertain_starts(now: datetime) -> int:
    """Find out what happened to starts that never got an answer. Returns how many."""
    prospects = get_prospects_collection()
    cutoff = (now - timedelta(minutes=UNCERTAIN_START_MINUTES)).isoformat()
    stuck = await prospects.find({
        "sequence_status": SequenceStatus.active.value, "instantly_lead_id": None,
    }).limit(CLEANUP_BATCH).to_list(length=CLEANUP_BATCH)
    settled = 0
    for prospect in stuck:
        started = prospect.get("outreach_started_at")
        if started and started > cutoff:
            continue
        lead = None
        if started and prospect.get("instantly_campaign_id"):
            try:
                lead = await instantly.find_lead(
                    prospect["instantly_campaign_id"], prospect["outreach_email"])
            except instantly.InstantlyError as exc:
                if exc.account_problem or exc.uncertain:
                    raise
                logger.warning("Instantly could not look up prospect %s (HTTP %s)",
                               prospect["id"], exc.status)
                continue      # one odd address must not hold up the others
        if lead:
            await prospects.update_one(
                {"id": prospect["id"]}, {"$set": {"instantly_lead_id": lead["id"]}})
        else:
            await _undo_start(prospect)
        settled += 1
    return settled


# ── Progress reported by Instantly ────────────────────────────────────

async def mark_step_sent(prospect: dict, step: int, sent_at: Optional[datetime] = None) -> bool:
    """Record that one email went out. Safe to call twice; returns True the first time."""
    if not 0 <= step < TOTAL_STEPS:
        return False
    now = sent_at or utcnow()
    # "cancelled" is included: an email can leave in the same minute as the stop.
    result = await get_outreach_collection().update_one(
        {"prospect_id": prospect["id"], "step": step,
         "status": {"$in": ["scheduled", "cancelled"]}},
        {"$set": {"status": "sent", "sent_at": now.isoformat()}})
    if result.modified_count != 1:
        return False

    # Each change carries its own condition, so a reply recorded at this very
    # moment is never overwritten.
    prospects = get_prospects_collection()
    latest = await prospects.find_one({"id": prospect["id"]}) or prospect
    await prospects.update_one({"id": prospect["id"]}, {
        "$set": {"last_contacted_at": now.isoformat(), "updated_at": utcnow().isoformat(),
                 "sequence_step": max(int(latest.get("sequence_step") or 0), step + 1)},
        "$inc": {"emails_sent": 1}})
    await prospects.update_one(
        {"id": prospect["id"],
         "outreach_status": {"$in": [OutreachStatus.not_contacted.value, None]}},
        {"$set": {"outreach_status": OutreachStatus.email_sent.value}})
    following = next_touch_at(step, now)
    progress = {"next_touch_at": following.isoformat()} if following else {
        "next_touch_at": None, "sequence_status": SequenceStatus.completed.value}
    await prospects.update_one(
        {"id": prospect["id"], "sequence_status": SequenceStatus.active.value},
        {"$set": progress})
    return True


def parse_time(value: object) -> Optional[datetime]:
    """An Instantly timestamp as naive UTC, like the rest of our records."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


async def record_contact(prospect: dict, lead: dict) -> None:
    """Instantly has written to this lead, so the first email did go out."""
    contacted = parse_time(lead.get("timestamp_last_contact"))
    if contacted:
        await mark_step_sent(prospect, 0, contacted)


# ── Keeping Instantly in step with us ─────────────────────────────────

async def _remove_lead(removal: dict, recent: str) -> bool:
    """Take one business out of Instantly. False while it may still be on its way in."""
    lead = None
    if removal.get("campaign_id") and removal.get("email"):
        lead = await instantly.find_lead(removal["campaign_id"], removal["email"])
    prospects = get_prospects_collection()
    prospect = await prospects.find_one({"id": removal.get("prospect_id")})
    if lead:
        if prospect:
            # Look before deleting: if the "email sent" notice got lost, this is
            # the last chance to learn that they were written to.
            await record_contact(prospect, lead)
        elif parse_time(lead.get("timestamp_last_contact")):
            # The business was deleted here. Keep the history, so that it is not
            # written to again when it is imported a second time.
            await get_outreach_collection().update_many(
                {"prospect_id": removal.get("prospect_id"), "step": 0,
                 "to_email": removal["email"], "status": "cancelled"},
                {"$set": {"status": "sent",
                          "sent_at": parse_time(lead["timestamp_last_contact"]).isoformat()}})
        await instantly.delete_lead(lead["id"])
        return True
    if removal.get("lead_id"):
        # It was there and no longer is, so nobody can say what was sent.
        await instantly.delete_lead(removal["lead_id"])
        if prospect and not prospect.get("emails_sent"):
            await prospects.update_one(
                {"id": prospect["id"]}, {"$set": {"outreach_unconfirmed": True}})
        return True
    return removal["created_at"] <= recent


async def clean_up_sender() -> dict:
    """
    Take stopped businesses out of Instantly and copy our do-not-contact list
    to it. Anything that fails is kept and tried again on the next run.
    """
    done = {"removed": 0, "blocked": 0, "waiting": 0}
    if not get_settings().INSTANTLY_API_KEY:
        return done
    give_up_at = time.monotonic() + CLEANUP_SECONDS

    removals = get_outreach_removals_collection()
    pending = await removals.find({}).sort("attempts", 1).limit(CLEANUP_BATCH).to_list(
        length=CLEANUP_BATCH)
    recent = (utcnow() - timedelta(minutes=UNCERTAIN_START_MINUTES)).isoformat()
    for removal in pending:
        if time.monotonic() > give_up_at:
            return done
        # Two clean-ups can overlap; only one may work on a removal.
        claimed = await removals.update_one(
            {"id": removal["id"], "busy_until": {"$lte": utcnow().isoformat()}},
            {"$set": {"busy_until": (utcnow() + timedelta(minutes=3)).isoformat()}})
        if claimed.modified_count != 1:
            continue
        try:
            if not await _remove_lead(removal, recent):
                done["waiting"] += 1
                await removals.update_one({"id": removal["id"]}, {"$set": {"busy_until": ""}})
                continue
            await removals.delete_one({"id": removal["id"]})
            done["removed"] += 1
        except instantly.InstantlyError as exc:
            done["waiting"] += 1
            await removals.update_one(
                {"id": removal["id"]}, {"$set": {"busy_until": ""}, "$inc": {"attempts": 1}})
            if exc.account_problem:
                return done

    suppressions = get_suppressions_collection()
    unsynced = await suppressions.find({"sender_synced": {"$ne": True}}).limit(
        CLEANUP_BATCH).to_list(length=CLEANUP_BATCH)
    for entry in unsynced:
        if time.monotonic() > give_up_at:
            return done
        try:
            await instantly.block_address(entry["email"])
            done["blocked"] += 1
        except instantly.InstantlyError as exc:
            if exc.account_problem:
                done["waiting"] += 1
                return done
            # Already on the list, or an address Instantly cannot store. Our
            # own list still stops it; do not ask again forever.
            logger.info("Instantly did not take a block-list entry (HTTP %s)", exc.status)
        await suppressions.update_one({"email": entry["email"]}, {"$set": {"sender_synced": True}})
    return done


async def clean_up_sender_quietly() -> None:
    """For background tasks: the scheduler tries again if this fails."""
    try:
        await clean_up_sender()
    except Exception:
        logger.exception("Could not update Instantly right away; the next run will")
