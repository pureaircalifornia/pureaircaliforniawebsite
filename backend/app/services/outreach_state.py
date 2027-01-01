"""
The outreach on/off switch and everything it depends on, kept in one record so
the admin screen, the daily run and a manual send all follow the same rules.
"""
import uuid
from datetime import datetime
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

from ..config import get_settings
from ..database import get_outreach_state_collection
from . import instantly
from .outreach_composer import TOTAL_STEPS

KEY = {"_id": "automation"}

# New businesses per weekday: start at 10 and add 5 after every 5 run days.
RAMP_START = 10
RAMP_STEP = 5
RAMP_EVERY_DAYS = 5
MAX_DAILY_CAP = 50
# A cold mailbox that sends more than this a day starts landing in spam.
EMAILS_PER_MAILBOX = 30

DEFAULTS = {
    "enabled": False,
    "daily_cap": 30,            # new businesses per weekday; 0 = only the ones started by hand
    "campaign_id": None,
    "campaign_running": False,  # last confirmed by Instantly, not what we asked for
    "webhook_id": None,
    "mailboxes": [],
    "test_sent_at": None,
    "test_campaign_id": None,
    "test_confirmed_at": None,
    "paused_reason": None,      # set by a brake; a person has to clear it
    "paused_at": None,
    "health_since": "",         # bounces before this were already dealt with
    "ramp_days": 0,
    "lock_until": "",
    "lock_owner": None,
    "slot_day": None,           # businesses claimed on this local date
    "slots_used": 0,
    "run_day": None,            # local date of the latest daily run
    "run_finished": False,
    "run_note": None,
    "summary_day": None,
    "last_sync_at": "",
    "last_run_at": "",          # the scheduler's latest call
    "last_error": None,
    "mailbox_warning": None,
    "synced_settings": None,    # what Instantly was last told about window and limits
}


async def get_state() -> dict:
    stored = await get_outreach_state_collection().find_one(dict(KEY))
    if stored is None:
        await get_outreach_state_collection().update_one(
            dict(KEY), {"$setOnInsert": dict(DEFAULTS)}, upsert=True)
        stored = {}
    return {**DEFAULTS, **{k: v for k, v in stored.items() if k != "_id"}}


async def update_state(**fields) -> None:
    await get_state()
    await get_outreach_state_collection().update_one(dict(KEY), {"$set": fields})


async def take_lock(now: datetime, until: datetime) -> Optional[str]:
    """One run at a time, even if the scheduler calls twice. Returns the key to release it."""
    await get_state()
    owner = uuid.uuid4().hex
    result = await get_outreach_state_collection().update_one(
        {**KEY, "lock_until": {"$lte": now.isoformat()}},
        {"$set": {"lock_until": until.isoformat(), "lock_owner": owner}})
    return owner if result.modified_count == 1 else None


async def release_lock(owner: str) -> None:
    """Does nothing if a later run has taken over in the meantime."""
    await get_outreach_state_collection().update_one(
        {**KEY, "lock_owner": owner}, {"$set": {"lock_until": "", "lock_owner": None}})


async def reserve_slot(day: str, allowed: int) -> bool:
    """
    Claim one of today's starts in a single step, so that several requests at
    the same moment cannot go over the limit together.
    """
    await get_state()
    collection = get_outreach_state_collection()
    await collection.update_one(
        {**KEY, "slot_day": {"$ne": day}}, {"$set": {"slot_day": day, "slots_used": 0}})
    result = await collection.update_one(
        {**KEY, "slot_day": day, "slots_used": {"$lt": allowed}}, {"$inc": {"slots_used": 1}})
    return result.modified_count == 1


async def release_slot(day: Optional[str]) -> None:
    await get_outreach_state_collection().update_one(
        {**KEY, "slot_day": day, "slots_used": {"$gt": 0}}, {"$inc": {"slots_used": -1}})


def local_day(now_utc: datetime) -> str:
    zone = ZoneInfo(get_settings().OUTREACH_TIMEZONE)
    return now_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(zone).date().isoformat()


def setup_blocker(state: dict) -> Optional[str]:
    """What still has to be set up before any cold email can go out, or None."""
    if not instantly.is_configured():
        return ("Cold emails go out through Instantly, which is not connected yet. Add "
                "INSTANTLY_API_KEY and INSTANTLY_WEBHOOK_SECRET on the server.")
    if not state.get("campaign_id"):
        return "Instantly is not set up yet. Press Connect under Automatic outreach."
    if not state.get("test_confirmed_at"):
        return "Send yourself a test email and confirm it looks right first."
    return None


def sending_blocker(state: dict) -> Optional[str]:
    """Why no business may be emailed right now, or None."""
    blocked = setup_blocker(state)
    if blocked:
        return blocked
    if state.get("paused_reason"):
        return f"Sending is paused. {state['paused_reason']}"
    if not state.get("enabled"):
        return "Outreach sending is switched off. Turn it on under Automatic outreach."
    return None


def emails_per_day(state: dict) -> int:
    return min(get_settings().OUTREACH_DAILY_LIMIT,
               EMAILS_PER_MAILBOX * len(state.get("mailboxes") or []))


def daily_allowance(state: dict, *, automatic: bool) -> Tuple[int, str]:
    """
    How many new businesses may be started today, and what sets that number.

    Every business started today also needs its follow-ups sent later, and
    Instantly sends on four weekdays out of five, so new starts may use only a
    fifth of the daily emails. Otherwise follow-ups would go out late.
    """
    ramp = RAMP_START + RAMP_STEP * (int(state.get("ramp_days") or 0) // RAMP_EVERY_DAYS)
    limits = [
        (ramp, "the slow start"),
        (emails_per_day(state) // (TOTAL_STEPS + 1), "the number of mailboxes and the daily email limit"),
        (MAX_DAILY_CAP, "the safety maximum"),
    ]
    if automatic:
        limits.append((int(state.get("daily_cap") or 0), "your daily cap"))
    return min(limits, key=lambda item: item[0])
