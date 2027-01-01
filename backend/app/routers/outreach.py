"""
Outreach Router (admin)
Preview, send and automate the email sequence; report what is working.
Shares the /lead-scanner prefix so existing admin URLs keep working.
"""
import hmac
import logging
from collections import defaultdict
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query
from pydantic import BaseModel, EmailStr, Field, field_validator

from ..config import get_settings
from ..core.dependencies import get_current_user
from ..database import get_outreach_collection, get_prospects_collection
from ..models.prospect import BusinessCategory, SUPPRESSED_STATUSES, SequenceStatus
from ..services.email_outreach import footer_text, get_all_templates, get_email_template
from ..services.instantly import InstantlyError
from ..services.outreach_automation import run_tick
from ..services.outreach_composer import (
    STEP_NAMES, TOTAL_STEPS, call_script, compose_sequence, compose_step,
)
from ..services.outreach_sequence import (
    check_start, clean_up_sender_quietly, emails_sent_last_24h, ensure_public_token,
    start_sequence, stop_sequence,
)
from ..services.outreach_state import emails_per_day, get_state, setup_blocker
from ..services.subject_testing import BOOKED, REPLIED, opening_results
from .lead_scanner import enrich_prospect

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lead-scanner", tags=["Outreach"])


async def _get_prospect_or_404(prospect_id: str) -> dict:
    prospect = await get_prospects_collection().find_one({"id": prospect_id})
    if not prospect:
        raise HTTPException(status_code=404, detail="Prospect not found")
    return prospect


# ── Templates ─────────────────────────────────────────────────────────

@router.get("/templates", response_model=list)
async def list_templates(current_user: dict = Depends(get_current_user)):
    """The opening email for every business type."""
    return get_all_templates()


@router.get("/templates/{category}", response_model=dict)
async def get_template(category: BusinessCategory,
                       current_user: dict = Depends(get_current_user)):
    return get_email_template(category)


# ── Preview ───────────────────────────────────────────────────────────

class ComposeEmailRequest(BaseModel):
    prospect_id: str
    step: Optional[int] = Field(None, ge=0, lt=TOTAL_STEPS)


@router.post("/outreach/preview", response_model=dict)
async def preview_email(request: ComposeEmailRequest,
                        current_user: dict = Depends(get_current_user)):
    """Compose the next (or a chosen) touch for a prospect without sending it."""
    prospect = await ensure_public_token(await _get_prospect_or_404(request.prospect_id))
    step = request.step
    if step is None:
        step = min(int(prospect.get("sequence_step", 0)), TOTAL_STEPS - 1)
    composed = compose_step(prospect, step)
    to_email = prospect.get("contact_email")
    return {
        "prospect": {
            "id": prospect.get("id"),
            "business_name": prospect.get("business_name"),
            "contact_name": prospect.get("contact_name"),
            "contact_email": to_email,
        },
        **composed,
        "footer": footer_text(prospect.get("public_token")),
        "blocked_reason": await check_start(prospect, to_email, await get_state()),
        "sequence": [
            {"step": item["step"], "step_name": item["step_name"], "subject": item["subject"]}
            for item in compose_sequence(prospect)
        ],
    }


@router.get("/outreach/call-script/{prospect_id}", response_model=dict)
async def get_call_script(prospect_id: str, current_user: dict = Depends(get_current_user)):
    """A phone script for this prospect, matched to their industry and role."""
    return call_script(await _get_prospect_or_404(prospect_id))


# ── Send ──────────────────────────────────────────────────────────────

class SendEmailRequest(BaseModel):
    prospect_id: str
    to_email: EmailStr
    to_name: Optional[str] = Field(None, max_length=100)
    subject: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=10000)

    @field_validator("subject", "body")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Must not be empty")
        return value.strip()


@router.post("/outreach/send", response_model=dict)
async def send_outreach_email(request: SendEmailRequest,
                              current_user: dict = Depends(get_current_user)):
    """Start one business with a first email a person reviewed; the follow-ups are ours."""
    prospect = await _get_prospect_or_404(request.prospect_id)
    try:
        refused = await start_sequence(
            {**prospect, "contact_name": request.to_name or prospect.get("contact_name")},
            to_email=str(request.to_email),
            first_email={"subject": request.subject, "body": request.body},
            started_by=current_user.get("email"))
    except InstantlyError as exc:
        raise HTTPException(status_code=502, detail=exc.detail)
    if refused:
        raise HTTPException(status_code=409, detail=refused)
    return {"success": True,
            "message": "Queued. The first email goes out in the next weekday sending window."}


# ── Sequence control ──────────────────────────────────────────────────

class ProspectIdsRequest(BaseModel):
    prospect_ids: List[str] = Field(..., min_length=1, max_length=200)


@router.post("/outreach/sequence/start", response_model=dict)
async def start_sequences(request: ProspectIdsRequest,
                          current_user: dict = Depends(get_current_user)):
    """
    Start the four-email sequence for these businesses, as far as today's limit
    allows. The rest are reported back with the reason.
    """
    queued, skipped = [], []
    stats = await opening_results()
    for prospect_id in dict.fromkeys(request.prospect_ids):
        # Read one at a time: starting many takes a while, and somebody may
        # answer, or the switch be turned off, in the meantime.
        prospect = await get_prospects_collection().find_one({"id": prospect_id})
        if not prospect:
            continue
        try:
            refused = await start_sequence(prospect, opening_stats=stats,
                                           started_by=current_user.get("email"))
        except InstantlyError as exc:
            refused = exc.detail
            if exc.account_problem:
                # Every other one would fail the same way.
                skipped.append({"id": prospect["id"],
                                "business_name": prospect.get("business_name"), "reason": refused})
                break
        if refused:
            skipped.append({"id": prospect["id"], "business_name": prospect.get("business_name"),
                            "reason": refused})
        else:
            queued.append(prospect["id"])
    return {"queued": queued, "skipped": skipped}


@router.post("/outreach/sequence/stop", response_model=dict)
async def stop_sequences(request: ProspectIdsRequest, background_tasks: BackgroundTasks,
                         current_user: dict = Depends(get_current_user)):
    """Stop the remaining emails for these businesses."""
    active = await get_prospects_collection().find(
        {"id": {"$in": request.prospect_ids}, "sequence_status": SequenceStatus.active.value},
        {"_id": 0, "id": 1}).to_list(length=len(request.prospect_ids))
    for prospect in active:
        await stop_sequence(prospect["id"], sequence_status=SequenceStatus.paused)
    background_tasks.add_task(clean_up_sender_quietly)
    return {"paused": len(active)}


# ── History & stats ───────────────────────────────────────────────────

@router.get("/outreach/history", response_model=List[dict])
async def get_outreach_history(
    prospect_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(get_current_user),
):
    query = {"prospect_id": prospect_id} if prospect_id else {}
    # Only emails that went out (or failed); planned ones are not history yet.
    query["status"] = {"$nin": ["scheduled", "cancelled", "replaced"]}
    cursor = get_outreach_collection().find(query, {"_id": 0}).sort("sent_at", -1).limit(limit)
    return await cursor.to_list(length=limit)


def _rate(part: int, whole: int) -> float:
    return round(100 * part / whole, 1) if whole else 0.0


@router.get("/outreach/stats", response_model=dict)
async def get_outreach_stats(current_user: dict = Depends(get_current_user)):
    """The funnel from email sent to inspection booked, overall and by segment."""
    settings = get_settings()
    collection = get_prospects_collection()
    # Imports can hold tens of thousands of businesses. Only the ones written to
    # matter for the funnel; the rest are counted, not read.
    prospects = await collection.find(
        {"emails_sent": {"$gt": 0}},
        {"_id": 0, "id": 1, "business_category": 1, "outreach_status": 1,
         "emails_sent": 1, "opened_at": 1, "clicked_at": 1}).to_list(length=20000)

    def tally(group: List[dict]) -> dict:
        contacted = [p for p in group if p.get("emails_sent", 0) > 0]
        opened = sum(1 for p in contacted if p.get("opened_at"))
        clicked = sum(1 for p in contacted if p.get("clicked_at"))
        replied = sum(1 for p in contacted if p.get("outreach_status") in REPLIED)
        booked = sum(1 for p in contacted if p.get("outreach_status") in BOOKED)
        total = len(contacted)
        return {"contacted": total, "opened": opened, "clicked": clicked,
                "replied": replied, "booked": booked,
                "open_rate": _rate(opened, total), "click_rate": _rate(clicked, total),
                "reply_rate": _rate(replied, total), "booking_rate": _rate(booked, total)}

    categories = defaultdict(list)
    for prospect in prospects:
        categories[prospect.get("business_category", "other")].append(prospect)

    templates = await opening_results()
    state = await get_state()
    limit = emails_per_day(state)
    sent_24h = await emails_sent_last_24h()
    return {
        "totals": {
            "prospects": await collection.count_documents({}),
            "with_email": await collection.count_documents({"contact_email": {"$nin": [None, ""]}}),
            "in_sequence": await collection.count_documents(
                {"sequence_status": SequenceStatus.active.value}),
            "emails_sent": await get_outreach_collection().count_documents(
                {"status": "sent", "dry_run": {"$ne": True}}),
            "suppressed": await collection.count_documents(
                {"outreach_status": {"$in": list(SUPPRESSED_STATUSES)}}),
            **tally(prospects),
        },
        "by_category": sorted(
            ({"category": key, **tally(group)} for key, group in categories.items()),
            key=lambda row: row["contacted"], reverse=True),
        "by_template": sorted(
            ({"template_id": key, **value,
              "open_rate": _rate(value["opened"], value["sent"]),
              "reply_rate": _rate(value["replied"], value["sent"])}
             for key, value in templates.items()),
            key=lambda row: row["sent"], reverse=True),
        "sending": {
            "sent_last_24h": sent_24h,
            "daily_limit": limit,
            "remaining_today": max(0, limit - sent_24h),
            "steps": list(STEP_NAMES),
        },
        # What has to be configured for each part of the system to work.
        "readiness": {
            "email_provider": setup_blocker(state) is None,
            "automation_secret": len(settings.CRON_SECRET or "") >= MIN_CRON_SECRET_LENGTH,
            "google_places": bool(settings.GOOGLE_PLACES_API_KEY),
            "owner_alerts": bool(settings.OWNER_NOTIFY_EMAIL),
            "bulk_import": bool(settings.APIFY_API_TOKEN),
            "apollo": bool(settings.APOLLO_API_KEY),
        },
    }


# ── Automation ────────────────────────────────────────────────────────

MIN_CRON_SECRET_LENGTH = 24


@router.post("/outreach/run-drip", response_model=dict)
async def run_drip_campaign(x_cron_key: Optional[str] = Header(None)):
    """
    Do the next slice of the daily outreach work. Called by a scheduler every
    15 minutes. Authorised by a shared secret sent in the X-Cron-Key header; it is
    never accepted in the URL, where it would end up in access logs. There is
    no built-in default, so an unconfigured server refuses to run.
    """
    settings = get_settings()
    # Deliberately not ADMIN_SECRET: a scheduler URL is the wrong place for an
    # admin credential to travel.
    expected = settings.CRON_SECRET
    if not expected or len(expected) < MIN_CRON_SECRET_LENGTH:
        raise HTTPException(
            status_code=503,
            detail=f"Automation is not configured. Set CRON_SECRET to a random string "
                   f"of at least {MIN_CRON_SECRET_LENGTH} characters.")
    supplied = x_cron_key or ""
    if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return await run_tick(enrich_prospect)
