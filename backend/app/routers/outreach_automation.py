"""
Outreach automation (admin): connect Instantly, switch sending on or off, set
the daily cap, and work the daily call list.
"""
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..core.dependencies import get_current_user, require_manager_or_above
from ..database import get_prospects_collection
from ..services import outreach_automation as automation
from ..services.instantly import InstantlyError
from ..services.outreach_sequence import utcnow
from ..services.outreach_state import MAX_DAILY_CAP, update_state

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lead-scanner/outreach", tags=["Outreach automation"])


def _as_http(exc: Exception) -> HTTPException:
    """A plain explanation for the screen instead of a server error."""
    if isinstance(exc, InstantlyError):
        return HTTPException(status_code=502, detail=exc.detail)
    return HTTPException(status_code=409, detail=str(exc))


@router.get("/automation", response_model=dict)
async def get_automation(current_user: dict = Depends(get_current_user)):
    return await automation.overview(utcnow())


@router.post("/automation/connect", response_model=dict)
async def connect_instantly(current_user: dict = Depends(require_manager_or_above)):
    """Create our campaign and webhook in the connected Instantly account."""
    try:
        await automation.connect(utcnow())
    except (automation.SetupError, InstantlyError) as exc:
        raise _as_http(exc)
    return await automation.overview(utcnow())


@router.post("/automation/test", response_model=dict)
async def send_test_email(current_user: dict = Depends(require_manager_or_above)):
    try:
        sent_to = await automation.send_test(utcnow())
    except (automation.SetupError, InstantlyError) as exc:
        raise _as_http(exc)
    return {**await automation.overview(utcnow()), "test_sent_to": sent_to}


class AutomationUpdate(BaseModel):
    enabled: Optional[bool] = None
    daily_cap: Optional[int] = Field(None, ge=0, le=MAX_DAILY_CAP)
    test_confirmed: Optional[bool] = None


@router.patch("/automation", response_model=dict)
async def update_automation(update: AutomationUpdate,
                            current_user: dict = Depends(require_manager_or_above)):
    try:
        if update.test_confirmed:
            await automation.confirm_test(utcnow())
        if update.daily_cap is not None:
            # A higher cap can reopen today's run.
            await update_state(daily_cap=update.daily_cap, run_finished=False,
                               run_note=None)
        if update.enabled is not None:
            await automation.change_switch(update.enabled, utcnow())
            logger.info("Outreach sending switched %s by %s",
                        "on" if update.enabled else "off", current_user.get("email"))
    except automation.SetupError as exc:
        raise _as_http(exc)
    return await automation.overview(utcnow())


@router.post("/automation/resume", response_model=dict)
async def resume_sending(current_user: dict = Depends(require_manager_or_above)):
    """Clear a brake after looking into why it tripped."""
    await automation.resume(utcnow())
    return await automation.overview(utcnow())


# ── Call list ─────────────────────────────────────────────────────────

@router.get("/call-list", response_model=List[dict])
async def get_call_list(current_user: dict = Depends(get_current_user)):
    """Today's best businesses to phone: no email that is safe to use."""
    return await automation.call_list(utcnow())


@router.post("/call-list/{prospect_id}/called", response_model=dict)
async def mark_called(prospect_id: str, current_user: dict = Depends(get_current_user)):
    """No answer or a voicemail: take them off the list for a week."""
    now = utcnow().isoformat()
    result = await get_prospects_collection().update_one(
        {"id": prospect_id}, {"$set": {"last_called_at": now}, "$inc": {"calls_made": 1}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Prospect not found")
    return {"id": prospect_id, "last_called_at": now}
