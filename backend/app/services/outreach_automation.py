"""
The weekday routine: pick the best new businesses, check their contact, start
their emails, watch for trouble, and tell the owner what happened.

The scheduler calls `run_tick` every 15 minutes. Each call does a short slice
of work and remembers where it got to, so a slow website, a restart or a late
call never repeats or loses anything. Nothing is started unless the owner has
switched sending on, and a brake that trips stays on until a person clears it.
"""
import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta
from html import escape
from typing import Awaitable, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

from ..config import get_settings
from ..database import get_prospects_collection
from ..models.prospect import OutreachStatus, SequenceStatus
from . import instantly
from .email_outreach import footer_text
from .outreach_composer import compose_step
from .outreach_events import email_owner, sync_from_instantly, sync_progress
from .outreach_sequence import (
    LIMIT_REACHED, clean_up_sender, emails_sent_last_24h, is_of_unknown_origin, settle_uncertain_starts, start_sequence,
    started_today, utcnow,
)
from .outreach_state import (
    daily_allowance, emails_per_day, get_state, local_day, release_lock, sending_blocker,
    setup_blocker, take_lock, update_state,
)
from .prospect_quality import EMAIL_GRADES, SENDABLE_GRADES, best_email, grade_email
from .subject_testing import opening_results

logger = logging.getLogger(__name__)

Enrich = Callable[[str], Awaitable[Optional[dict]]]

# Most valuable first; a type is only reached when the one before is used up.
PRIORITY = ("property_manager", "building_management", "hoa", "hotel", "senior_living", "laundromat")

# Start reading websites this long before the sending window opens.
PREPARE_HOURS = 2
TICK_SECONDS = 70
LOCK_MINUTES = 10
BATCH = 3      # as many websites as are read at the same time
WEBSITE_SECONDS = 50
SYNC_EVERY = timedelta(minutes=55)
SCHEDULER_SILENT_AFTER = timedelta(hours=6)
CONTACT_FRESH = timedelta(days=30)
CALL_LIST_SIZE = 15
CALL_AGAIN_DAYS = 7

# Brakes. A handful of bounces is needed first, so one bad address on a quiet
# day does not stop everything.
HEALTH_WINDOW = timedelta(days=14)
MAX_BOUNCE_RATE, MIN_BOUNCES = 0.04, 3
MAX_OPT_OUT_RATE, MIN_OPT_OUTS = 0.05, 4


# ── Brakes ────────────────────────────────────────────────────────────

async def health(state: dict, now: datetime) -> dict:
    since = max((now - HEALTH_WINDOW).isoformat(), state.get("health_since") or "")
    count = get_prospects_collection().count_documents
    contacted = await count({"last_contacted_at": {"$gte": since}})
    bounced = await count({"bounced_at": {"$gte": since}})
    opted_out = await count({"unsubscribed_at": {"$gte": since}})
    return {"contacted": contacted, "bounced": bounced, "opted_out": opted_out,
            "bounce_rate": round(100 * bounced / contacted, 1) if contacted else 0.0,
            "opt_out_rate": round(100 * opted_out / contacted, 1) if contacted else 0.0}


def brake_reason(figures: dict) -> Optional[str]:
    """Why sending has to stop, or None while the numbers are healthy."""
    people = max(figures["contacted"], 1)
    if figures["bounced"] >= MIN_BOUNCES and figures["bounced"] / people >= MAX_BOUNCE_RATE:
        return (f"{figures['bounced']} of the last {figures['contacted']} businesses bounced. "
                f"Too many bounces get a mailbox blocked.")
    if figures["opted_out"] >= MIN_OPT_OUTS and figures["opted_out"] / people >= MAX_OPT_OUT_RATE:
        return (f"{figures['opted_out']} of the last {figures['contacted']} businesses asked to "
                f"stop, which usually means others are marking the emails as spam.")
    return None


async def pull_brake(reason: str, now: datetime) -> None:
    await update_state(paused_reason=reason, paused_at=now.isoformat())
    logger.warning("Outreach paused: %s", reason)
    try:
        await email_owner(
            "Outreach paused",
            f"<p>{escape(reason)}</p><p>No more outreach emails will go out, follow-ups "
            f"included, until you press Resume under Automatic outreach in the admin.</p>",
            f"outreach-paused:{now.isoformat()}")
    except Exception:
        logger.exception("Could not email the owner about the pause")


async def _check_brakes(state: dict, now: datetime) -> dict:
    if not state.get("paused_reason"):
        reason = brake_reason(await health(state, now))
        if reason:
            await pull_brake(reason, now)
            return await get_state()
    return state


# ── Keeping the campaign in step with the switch ──────────────────────

def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


async def refresh_mailboxes() -> List[str]:
    """Mailboxes that may send: working, and never on the business's main domain."""
    protected = {_domain(get_settings().OUTREACH_FROM_EMAIL), _domain(get_settings().FROM_EMAIL)}
    usable = [
        box["email"] for box in await instantly.list_mailboxes()
        if isinstance(box.get("email"), str) and box.get("status") == instantly.MAILBOX_ACTIVE
        and not box.get("setup_pending") and _domain(box["email"]) not in protected
    ]
    await update_state(mailboxes=sorted(usable), mailbox_warning=None)
    return sorted(usable)


async def match_campaign(state: dict, now: datetime) -> None:
    """Make Instantly's campaign run, or stop, to match our switch."""
    campaign_id = state.get("campaign_id")
    if not campaign_id:
        return
    wanted = sending_blocker(state) is None
    status = (await instantly.get_campaign(campaign_id)).get("status")
    if not wanted:
        if status in instantly.CAMPAIGN_RUNNING_STATUSES:
            await instantly.pause_campaign(campaign_id)
        await update_state(campaign_running=False)
        return
    if status in instantly.CAMPAIGN_PROBLEMS:
        await pull_brake(instantly.CAMPAIGN_PROBLEMS[status], now)
        return

    settings = {"campaign_schedule": instantly.schedule_for(now),
                "daily_limit": emails_per_day(state), "email_list": state["mailboxes"]}
    if settings != state.get("synced_settings"):
        await instantly.update_campaign(campaign_id, settings)
        await update_state(synced_settings=settings)
    if status not in instantly.CAMPAIGN_RUNNING_STATUSES:
        # Instantly has nothing to run until the first business is in.
        if not await get_prospects_collection().count_documents(
                {"instantly_campaign_id": campaign_id}):
            return
        await instantly.activate_campaign(campaign_id)
    await update_state(campaign_running=True)


# ── Choosing businesses ───────────────────────────────────────────────

async def next_candidates(count: int, today: str) -> List[dict]:
    """
    The best businesses nobody has written to or looked at yet. Ones whose
    website did not load get a second chance on a later day.
    """
    chosen: List[dict] = []
    for category in PRIORITY:
        if len(chosen) >= count:
            break
        base = {
            "business_category": category,
            "outreach_status": OutreachStatus.not_contacted.value,
            "sequence_status": {"$in": [SequenceStatus.none.value, None]},
            "auto_checked_at": None,
            "website": {"$nin": [None, ""]},
        }
        for retry in (None, {"$lt": today}):
            wanted = count - len(chosen)
            if wanted > 0:
                cursor = get_prospects_collection().find(
                    {**base, "auto_unreadable_on": retry}).sort("fit_score", -1).limit(wanted)
                chosen.extend(await cursor.to_list(length=wanted))
    return chosen


def _source_of(prospect: dict, address: str) -> str:
    for entry in prospect.get("found_emails") or []:
        if isinstance(entry, dict) and (entry.get("email") or "").lower() == address:
            return entry.get("source", "")
    return ""


async def _pick_contact(prospect: dict) -> dict:
    """
    Use the best published address. A contact a person typed or confirmed is
    never replaced; one taken from a directory gives way to a better one from
    the business's own website.
    """
    if prospect.get("contact_email_confirmed"):
        return prospect
    domain = prospect.get("email_domain")
    best = best_email([e for e in prospect.get("found_emails") or [] if isinstance(e, dict)], domain)
    current = (prospect.get("contact_email") or "").lower()
    if not best or best["email"].lower() == current:
        return prospect
    rank = {grade: position for position, grade in enumerate(EMAIL_GRADES)}
    # An address nobody can trace would be refused later, so it never wins here.
    traceable = current and not is_of_unknown_origin(prospect, current)
    have = grade_email(current, domain, _source_of(prospect, current)) if traceable else None
    if have in SENDABLE_GRADES and rank[have] <= rank[best["grade"]]:
        return prospect
    update = {"contact_email": best["email"].lower(), "email_quality": best["grade"]}
    # Written only if nobody changed the contact in the meantime.
    result = await get_prospects_collection().update_one(
        {"id": prospect["id"], "contact_email": prospect.get("contact_email"),
         "contact_email_confirmed": {"$ne": True}}, {"$set": update})
    return {**prospect, **update} if result.modified_count else prospect


async def _unsafe_contact(prospect: dict) -> Optional[str]:
    """Why this business should be phoned rather than emailed, or None."""
    address = (prospect.get("contact_email") or "").lower()
    if not address:
        return "No email on their website"
    if prospect.get("mx_valid") is False:
        return "Their email domain does not accept mail"
    if is_of_unknown_origin(prospect, address):
        return "Only an unconfirmed email was found"
    if not prospect.get("contact_email_confirmed"):
        grade = grade_email(address, prospect.get("email_domain"), _source_of(prospect, address))
        if grade not in SENDABLE_GRADES:
            return "Only an unconfirmed email was found"
    return None


async def _company_already_contacted(prospect: dict) -> bool:
    domain = prospect.get("email_domain")
    if not domain:
        return False
    same = {"email_domain": domain, "id": {"$ne": prospect["id"]}}
    count = get_prospects_collection().count_documents
    return bool(await count({**same, "outreach_started_at": {"$nin": [None, ""]}})
                or await count({**same, "emails_sent": {"$gt": 0}}))


async def _set_aside(prospect: dict, reason: str, *, call: bool) -> None:
    await get_prospects_collection().update_one({"id": prospect["id"]}, {"$set": {
        "auto_checked_at": utcnow().isoformat(), "auto_skip_reason": reason,
        "call_candidate": bool(call and prospect.get("phone"))}})


async def _read_website(prospect: dict, enrich: Enrich, now: datetime) -> bool:
    """Look up the contact unless that was done recently. False if it failed."""
    if (prospect.get("enriched_at") or "") > (now - CONTACT_FRESH).isoformat():
        return True
    try:
        await asyncio.wait_for(enrich(prospect["id"]), timeout=WEBSITE_SECONDS)
        return True
    except Exception as exc:
        logger.info("Website of prospect %s could not be read (%s)",
                    prospect["id"], type(exc).__name__)
        return False


async def _consider(prospect_id: str, readable: bool, results: Dict[str, dict],
                    today: str) -> Optional[bool]:
    """
    Start one checked business, or set it aside with the reason. True if it was
    started, None if nothing more may be started now.
    """
    prospect = await get_prospects_collection().find_one({"id": prospect_id})
    if not prospect:
        return False
    if not readable:
        if prospect.get("auto_unreadable_on"):
            await _set_aside(prospect, "Their website could not be read", call=True)
        else:
            await get_prospects_collection().update_one(
                {"id": prospect_id}, {"$set": {"auto_unreadable_on": today}})
        return False
    prospect = await _pick_contact(prospect)
    unsafe = await _unsafe_contact(prospect)
    if unsafe:
        await _set_aside(prospect, unsafe, call=True)
        return False
    if await _company_already_contacted(prospect):
        await _set_aside(prospect, "Somebody at this company is already being written to", call=False)
        return False
    # Read again for every business: the owner may have just switched it off.
    state = await get_state()
    if sending_blocker(state):
        return None
    try:
        refused = await start_sequence(prospect, state=state, opening_stats=results, automatic=True)
    except instantly.InstantlyError as exc:
        if exc.account_problem:
            raise
        refused = "Instantly did not accept this address"
    if refused and refused.startswith(LIMIT_REACHED):
        return None
    if refused:
        await _set_aside(prospect, refused, call=False)
        return False
    return True


async def _daily_run(tally: dict, enrich: Enrich, now: datetime, deadline: float) -> None:
    """Work on today's businesses until the target is met or time is up."""
    day = local_day(now)
    state = await get_state()
    if state.get("run_day") != day:
        mailboxes = await refresh_mailboxes()
        await update_state(run_day=day, run_finished=False, run_note=None)
        state = await get_state()
        if not mailboxes:
            await pull_brake("Instantly has no working mailbox to send from.", now)
            return
    if state.get("run_finished"):
        return

    allowed, why = daily_allowance(state, automatic=True)
    results = await opening_results()
    while True:
        needed = allowed - await started_today(now)
        if needed <= 0:
            await update_state(run_finished=True, run_note=(
                f"Reached today's {allowed} (set by {why})." if allowed else
                f"No businesses are added automatically (set by {why})."))
            return
        if time.monotonic() > deadline:
            return      # the next call carries on
        batch = await next_candidates(BATCH, day)
        if not batch:
            await update_state(run_finished=True, run_note=(
                "There are no unchecked businesses left in the priority types. Import more "
                "under Lead Scanner."))
            return
        readable = await asyncio.gather(*(_read_website(p, enrich, now) for p in batch))
        for prospect, was_read in zip(batch, readable):
            if needed <= 0:
                break         # already looked up; first in line tomorrow
            tally["checked"] += 1
            started = await _consider(prospect["id"], was_read, results, day)
            if started is None:
                # Switched off, paused, or the limit was used up by hand.
                await update_state(run_finished=True, run_note="Stopped early: no more "
                                   "businesses may be started today.")
                return
            if started:
                tally["started"] += 1
                needed -= 1


# ── Call list ─────────────────────────────────────────────────────────

CALL_FIELDS = ("id", "business_name", "business_category", "address", "phone", "website",
               "contact_name", "contact_title", "fit_score", "auto_skip_reason", "last_called_at")


async def call_list(now: datetime, size: int = CALL_LIST_SIZE) -> List[dict]:
    """The best businesses with a phone number and no email that is safe to use."""
    called_since = (now - timedelta(days=CALL_AGAIN_DAYS)).isoformat()
    base = {"outreach_status": OutreachStatus.not_contacted.value,
            "sequence_status": {"$in": [SequenceStatus.none.value, None]}, "phone": {"$nin": [None, ""]}}
    found: Dict[str, dict] = {}
    searches = [{**base, "call_candidate": True}]
    searches += [{**base, "business_category": category, "website": {"$in": [None, ""]},
                  "contact_email": {"$in": [None, ""]}} for category in PRIORITY]
    for query in searches:
        cursor = get_prospects_collection().find(query).sort("fit_score", -1).limit(size * 4)
        for prospect in await cursor.to_list(length=size * 4):
            if ((prospect.get("last_called_at") or "") < called_since
                    and not prospect.get("contact_email_confirmed")):
                found.setdefault(prospect["id"], prospect)
    order = {category: position for position, category in enumerate(PRIORITY)}
    ranked = sorted(found.values(), key=lambda p: (
        order.get(p.get("business_category"), len(order)), -(p.get("fit_score") or 0)))
    rows = [{field: p.get(field) for field in CALL_FIELDS} for p in ranked[:size]]
    for row in rows:
        row["reason"] = row.pop("auto_skip_reason") or "No website or email listed"
    return rows


# ── Daily summary ─────────────────────────────────────────────────────

async def _names(query: dict, limit: int = 10) -> List[str]:
    rows = await get_prospects_collection().find(query, {"_id": 0, "business_name": 1}).limit(
        limit).to_list(length=limit)
    return [row.get("business_name") or "Unnamed" for row in rows]


def _list(title: str, items: List[str]) -> str:
    if not items:
        return ""
    return (f"<h3 style='margin:20px 0 6px;'>{escape(title)}</h3><ul>"
            + "".join(f"<li>{escape(item)}</li>" for item in items) + "</ul>")


async def summary_email(state: dict, now: datetime) -> tuple:
    day = local_day(now)
    since = (now - timedelta(hours=24)).isoformat()
    started = await started_today(now)
    replies = await _names({"replied_at": {"$gte": since}})
    bookings = await _names({"booked_at": {"$gte": since}})
    figures = await health(state, now)
    calls = [f"{row['business_name']}: {row['phone']} ({row['reason']})"
             for row in await call_list(now, 10)]
    html = (
        f"<p><strong>{started}</strong> new businesses were started today and "
        f"<strong>{await emails_sent_last_24h()}</strong> emails went out in the last 24 hours."
        f"</p><p>{escape(state.get('run_note') or '')}</p>"
        + (f"<p><strong>Needs attention:</strong> {escape(state['last_error'])}</p>"
           if state.get("last_error") else "")
        + _list("Asked for an inspection", bookings) + _list("Replied", replies)
        + _list("Started today", await _names({"outreach_start_day": day}, 50))
        + _list("Worth a phone call today", calls)
        + f"<p>Last 14 days: {figures['bounced']} bounced and {figures['opted_out']} opted out, "
          f"of {figures['contacted']} businesses written to.</p>")
    subject = f"Outreach today: {started} started, {len(replies)} replied, {len(bookings)} booked"
    return subject, html


async def _close_day(now: datetime) -> None:
    """Once per run day: send the summary and count the day towards the ramp-up."""
    day = local_day(now)
    await update_state(summary_day=day)
    state = await get_state()
    if await started_today(now):
        await update_state(ramp_days=int(state.get("ramp_days") or 0) + 1)
    subject, html = await summary_email(state, now)
    await email_owner(subject, html, f"outreach-summary:{day}")


# ── The scheduler's entry point ───────────────────────────────────────

def _local_hour(now: datetime) -> Optional[int]:
    """The local hour on a weekday, or None at the weekend."""
    local = now.replace(tzinfo=ZoneInfo("UTC")).astimezone(
        ZoneInfo(get_settings().OUTREACH_TIMEZONE))
    return local.hour if local.weekday() < 5 else None


async def run_tick(enrich: Enrich, now: Optional[datetime] = None) -> dict:
    """
    One slice of work. The answer is printed in public scheduler logs, so it
    holds only counts and fixed sentences, never a name or an address.
    """
    now = now or utcnow()
    summary = {"checked": 0, "started": 0, "removed": 0}
    await update_state(last_run_at=now.isoformat())
    if not instantly.is_configured():
        return {**summary, "message": "Instantly is not connected; nothing to do."}
    lock = await take_lock(now, now + timedelta(minutes=LOCK_MINUTES))
    if not lock:
        return {**summary, "message": "Another run is still working."}

    crash: Optional[Exception] = None
    problems: List[str] = []
    message = "Something went wrong."
    try:
        try:
            message = await _tick(summary, problems, enrich, now)
        except instantly.InstantlyError as exc:
            problems.append(exc.detail)
        except Exception as exc:
            logger.exception("The outreach run failed")
            crash = exc
        try:
            # Runs whatever happened above: switching off must always get through.
            await match_campaign(await get_state(), now)
        except instantly.InstantlyError as exc:
            problems.append(exc.detail)
        await update_state(last_error=problems[0] if problems else None)
    finally:
        await release_lock(lock)
    if crash:
        raise crash      # the scheduler shows a failed run, without the details
    if problems:
        message = "Instantly reported a problem. Details are in the admin."
    return {**summary, "message": message}


async def _keep_webhook_on(state: dict) -> None:
    """Instantly switches a webhook off after failures; somebody may also delete it."""
    try:
        if state.get("webhook_id") and await instantly.webhook_is_off(state["webhook_id"]):
            await instantly.resume_webhook(state["webhook_id"])
    except instantly.InstantlyError as exc:
        if exc.status != 404:
            raise
        await update_state(webhook_id=await instantly.create_webhook(state["campaign_id"]))


async def _maintain(summary: dict, problems: List[str], state: dict, now: datetime) -> bool:
    """
    The chores before anything new is started. One that fails never stops the
    next. Returns whether we are up to date on who answered or opted out.
    """
    async def attempt(chore: Awaitable) -> Optional[object]:
        try:
            return await chore
        except instantly.InstantlyError as exc:
            problems.append(exc.detail)
            return None

    cleaned = await attempt(clean_up_sender())
    summary["removed"] = cleaned["removed"] if cleaned else 0
    await attempt(settle_uncertain_starts(now))
    if (state.get("last_sync_at") or "") > (now - SYNC_EVERY).isoformat():
        return True
    await attempt(_keep_webhook_on(state))
    if await attempt(sync_from_instantly(state["campaign_id"])) is None:
        return False
    await update_state(last_sync_at=now.isoformat())
    await attempt(sync_progress(state["campaign_id"], now))
    return True


async def _tick(summary: dict, problems: List[str], enrich: Enrich, now: datetime) -> str:
    deadline = time.monotonic() + TICK_SECONDS
    state = await get_state()
    if setup_blocker(state):
        await clean_up_sender()
        return "Outreach is not set up yet."

    # Before and after the chores: what we already know must be enough to stop,
    # even when Instantly cannot be reached for news.
    state = await _check_brakes(state, now)
    up_to_date = await _maintain(summary, problems, state, now)
    state = await _check_brakes(await get_state(), now)
    if sending_blocker(state):
        return "Sending is switched off or paused."

    settings = get_settings()
    hour = _local_hour(now)
    if hour is None or hour < settings.OUTREACH_WINDOW_START_HOUR - PREPARE_HOURS:
        return "Outside working hours."
    open_now = hour < settings.OUTREACH_WINDOW_END_HOUR
    if open_now and up_to_date:
        # Nobody new is written to while replies and opt-outs cannot be read.
        try:
            await _daily_run(summary, enrich, now, deadline)
        except instantly.InstantlyError as exc:
            problems.append(exc.detail)
    state = await get_state()
    today = local_day(now)
    ran_today = state["run_day"] == today
    finished = ran_today and state["run_finished"]
    worth_reporting = ran_today or problems
    if state["summary_day"] != today and worth_reporting and (finished or not open_now):
        if problems:
            await update_state(last_error=problems[0])
        await _close_day(now)
    return "Done for today." if finished or not open_now else "More to do."


# ── Actions from the admin screen ─────────────────────────────────────

class SetupError(Exception):
    """Something the owner has to fix; the message says what."""


async def connect(now: datetime) -> dict:
    """Create the campaign and the webhook in Instantly. Safe to press again."""
    if not instantly.is_configured():
        raise SetupError("Add INSTANTLY_API_KEY and INSTANTLY_WEBHOOK_SECRET (at least "
                         f"{instantly.MIN_WEBHOOK_SECRET_LENGTH} characters) on Render first.")
    mailboxes = await refresh_mailboxes()
    if not mailboxes:
        raise SetupError(
            "Instantly has no mailbox that can be used. Add at least one that is active and "
            "not on your main domain, so your normal email stays safe.")
    state = await get_state()
    if state["campaign_id"] and await _campaign_is_gone(state["campaign_id"]):
        await update_state(campaign_id=None, webhook_id=None, synced_settings=None)
        state = await get_state()
    if not state["campaign_id"]:
        campaign_id = await instantly.create_campaign(
            "Pure Air California outreach", mailboxes, emails_per_day(state), now)
        await update_state(campaign_id=campaign_id)
        state = await get_state()
    if not state["webhook_id"]:
        await update_state(webhook_id=await instantly.create_webhook(state["campaign_id"]))
    await update_state(last_error=None)
    return await get_state()


async def _campaign_is_gone(campaign_id: str) -> bool:
    try:
        await instantly.get_campaign(campaign_id)
    except instantly.InstantlyError as exc:
        if exc.status == 404:
            return True
        raise
    return False


async def send_test(now: datetime) -> str:
    """Send the first email to the owner through Instantly, exactly as a business gets it."""
    state = await get_state()
    owner = get_settings().OWNER_NOTIFY_EMAIL
    if not state["campaign_id"]:
        raise SetupError("Press Connect first.")
    if not owner:
        raise SetupError("Set OWNER_NOTIFY_EMAIL on Render so there is somewhere to send the test.")
    token = uuid.uuid4().hex
    sample = {"id": f"test-{token}", "business_name": "Sample Property Management",
              "business_category": "property_manager", "contact_name": "Alex Sample",
              "public_token": token}
    campaign_id = await instantly.create_test_campaign(
        f"PAC test {now:%Y-%m-%d %H:%M}", await refresh_mailboxes())
    await instantly.add_lead(
        campaign_id, sample, owner,
        instantly.email_variables([compose_step(sample, 0)], footer_text(token)), allow_repeat=True)
    await instantly.activate_campaign(campaign_id)
    previous = state.get("test_campaign_id")
    await update_state(test_sent_at=now.isoformat(), test_campaign_id=campaign_id)
    if previous:
        await _pause_quietly(previous)
    return owner


async def _pause_quietly(campaign_id: str) -> None:
    try:
        await instantly.pause_campaign(campaign_id)
    except instantly.InstantlyError as exc:
        logger.info("Could not pause the old test campaign (HTTP %s)", exc.status)


async def confirm_test(now: datetime) -> None:
    state = await get_state()
    if not state["test_sent_at"]:
        raise SetupError("Send yourself the test email first.")
    await update_state(test_confirmed_at=now.isoformat())
    if state.get("test_campaign_id"):
        await _pause_quietly(state["test_campaign_id"])


async def change_switch(enabled: bool, now: datetime) -> None:
    if enabled:
        blocked = setup_blocker(await get_state())
        if blocked:
            raise SetupError(blocked)
    await update_state(enabled=enabled, run_finished=False)
    await push_to_instantly(now)


async def resume(now: datetime) -> None:
    """Clear a brake. Earlier bounces no longer count, and the slow start begins again."""
    await update_state(paused_reason=None, paused_at=None, health_since=now.isoformat(),
                       ramp_days=0, run_finished=False)
    await push_to_instantly(now)


async def push_to_instantly(now: datetime) -> None:
    """Apply a change right away; if Instantly is down, the next run does it."""
    try:
        await match_campaign(await get_state(), now)
        await update_state(last_error=None)
    except instantly.InstantlyError as exc:
        await update_state(last_error=f"{exc.detail} The change will be applied on the next run.")


async def overview(now: datetime) -> dict:
    """Everything the admin panel shows."""
    state = await get_state()
    allowed, why = daily_allowance(state, automatic=True)
    settings = get_settings()
    return {
        "connected": bool(state["campaign_id"] and state["webhook_id"]),
        "key_ready": bool(settings.INSTANTLY_API_KEY),
        "secret_ready": instantly.webhook_secret_ready(),
        # A secret being set proves little; the scheduler having called does.
        "scheduler_ready": bool(state["last_run_at"]),
        "scheduler_silent": bool(state["enabled"] and state["last_run_at"]
                                 < (now - SCHEDULER_SILENT_AFTER).isoformat()),
        "mailboxes": state["mailboxes"],
        "test_sent_at": state["test_sent_at"],
        "test_confirmed": bool(state["test_confirmed_at"]),
        "enabled": state["enabled"],
        "daily_cap": state["daily_cap"],
        "paused_reason": state["paused_reason"],
        "blocked_reason": sending_blocker(state),
        # Stopped here, but Instantly has not confirmed it yet.
        "still_sending": bool(state["campaign_running"] and sending_blocker(state)),
        "last_error": state["last_error"] or state["mailbox_warning"],
        "today": {"started": await started_today(now), "allowed": allowed, "set_by": why,
                  "finished": state["run_day"] == local_day(now) and state["run_finished"],
                  "note": state["run_note"] if state["run_day"] == local_day(now) else None},
        "emails_per_day": emails_per_day(state),
        "health": await health(state, now),
    }
