"""
Lead Imports Router
Bulk-load every business of a category in an area from Google Maps (via
Apify), skip the ones already saved, and read each new website for a contact.

An import is a job: Apify runs for a few minutes, so the screen starts it and
then asks for progress. The progress check that finds the run finished saves
the results; only one request can claim that, and saving twice would be
harmless anyway because saved places are skipped.
"""
import asyncio
import logging
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import BulkWriteError, DuplicateKeyError

from ..config import get_settings
from ..core.dependencies import get_current_user, require_manager_or_above
from ..database import get_database, get_prospects_collection
from ..models.prospect import BusinessCategory
from ..services import maps_import, open_places
from .lead_scanner import _background_enrich, _new_prospect_document, _rescore

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lead-scanner/imports", tags=["Lead Scanner"])

SOURCE = "google_maps_import"
# A job left "importing" this long was cut off (server restart); retry it.
STALE_IMPORT = timedelta(minutes=10)
# Apify runs take minutes; one still going after this is stopped.
MAX_RUN_AGE = timedelta(hours=2)
# A save that keeps failing (results deleted on Apify, say) stops being retried.
MAX_SAVE_ATTEMPTS = 3
DAILY_WINDOW = timedelta(hours=24)
RECENT_JOBS = 20


class ImportStatus:
    starting = "starting"    # recorded, Apify not asked yet
    running = "running"      # Apify is scraping
    importing = "importing"  # results are being saved
    done = "done"
    failed = "failed"


class ImportRequest(BaseModel):
    category: BusinessCategory
    location: str = Field(..., min_length=2, max_length=120)
    query: Optional[str] = Field(None, max_length=120)
    max_places: int = Field(200, ge=maps_import.MIN_PLACES, le=maps_import.MAX_PLACES)

    @field_validator("location", "query", mode="before")
    @classmethod
    def tidy(cls, value):
        return " ".join(value.split()) if isinstance(value, str) else value


def _imports():
    return get_database().lead_imports


def _now() -> str:
    return datetime.utcnow().isoformat()


def _public(job: dict) -> dict:
    hidden = ("_id", "prospect_ids", "active_key")
    return {key: value for key, value in job.items() if key not in hidden}


def _active_key(request: "ImportRequest") -> str:
    """Same business type, place and search: the same import."""
    parts = (request.category.value, request.location, request.query or "")
    return "|".join(part.lower() for part in parts)


async def _spent_today() -> float:
    """The most that imports started in the last 24 hours can charge between them."""
    since = (datetime.utcnow() - DAILY_WINDOW).isoformat()
    cursor = _imports().find({"created_at": {"$gte": since}}, {"_id": 0, "spend_cap_usd": 1})
    return sum(job.get("spend_cap_usd") or 0 for job in await cursor.to_list(length=None))


async def _progress(job: dict) -> dict:
    """The job, plus how far contact-finding has got for the prospects it saved."""
    prospects = get_prospects_collection()
    base = {"import_id": job["id"]}
    with_site = await prospects.count_documents({**base, "website": {"$nin": [None, ""]}})
    checked = await prospects.count_documents({**base, "enriched_at": {"$nin": [None, ""]}})
    with_email = await prospects.count_documents({**base, "contact_email": {"$nin": [None, ""]}})
    return {**_public(job), "enrichment": {
        "with_website": with_site, "checked": checked, "with_email": with_email}}


async def _enrich_all(prospect_ids: List[str]) -> None:
    """Read every new website; enrich_prospect caps how many run at once."""
    await asyncio.gather(*(_background_enrich(pid) for pid in prospect_ids))


@router.get("/config", response_model=dict)
async def import_config(current_user: dict = Depends(get_current_user)):
    """What the import form needs: whether it is set up, and what it costs."""
    return {
        "ready": maps_import.apify_ready(),
        "price_per_place_usd": maps_import.PRICE_PER_PLACE_USD,
        "max_spend_usd": get_settings().LEAD_IMPORT_MAX_SPEND_USD,
        "min_places": maps_import.MIN_PLACES,
        "max_places": maps_import.MAX_PLACES,
    }


@router.post("", response_model=dict, status_code=201)
async def start_import(request: ImportRequest, current_user: dict = Depends(require_manager_or_above)):
    """Start scraping. Apify stops charging at the spend cap whatever happens."""
    actor_input = maps_import.build_actor_input(
        request.category, request.location, request.max_places, request.query)
    if not maps_import.apify_ready():
        raise HTTPException(status_code=503, detail=(
            "Bulk import is not set up. Add APIFY_API_TOKEN on the server."))
    cap = maps_import.spend_cap(request.max_places)
    daily = get_settings().LEAD_IMPORT_DAILY_SPEND_USD
    committed = await _spent_today()
    if committed + cap > daily + 1e-9:
        raise HTTPException(status_code=429, detail=(
            f"Imports started in the last 24 hours could already cost up to ${committed:.2f} "
            f"of the ${daily:.2f} daily limit, and this one could add ${cap:.2f}. "
            "Choose fewer places, wait, or raise LEAD_IMPORT_DAILY_SPEND_USD on the server."))

    now = _now()
    job = {
        "id": str(uuid.uuid4()),
        "active_key": _active_key(request),
        "category": request.category.value,
        "location": request.location,
        "query": request.query or None,
        "search_terms": actor_input["searchStringsArray"],
        "max_places": request.max_places,
        "estimate_usd": maps_import.estimate_cost(request.max_places),
        "spend_cap_usd": cap,
        "status": ImportStatus.starting,
        "apify_run_id": None,
        "apify_status": None,
        "dataset_id": None,
        "counts": {"found": 0, "created": 0, "duplicates": 0, "skipped": 0},
        "partial": False,
        "save_attempts": 0,
        "error": None,
        "started_by": current_user.get("email"),
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
    }
    # Recorded before Apify is asked, so a paid run always has a job to find it
    # by. The unique index on active_key stops two clicks starting it twice.
    if await _imports().find_one({"active_key": job["active_key"]}):
        raise _already_running()
    try:
        await _imports().insert_one(dict(job))
    except DuplicateKeyError as exc:
        raise _already_running() from exc

    try:
        run = await maps_import.start_run(actor_input, cap)
        if not run.get("id"):
            raise HTTPException(status_code=502, detail="Apify did not return a run id.")
    except Exception:
        # Nothing was started, so nothing is owed: forget the job.
        await _imports().delete_one({"id": job["id"]})
        raise

    started = {"status": ImportStatus.running, "apify_run_id": run["id"],
               "apify_status": run.get("status"), "dataset_id": run.get("defaultDatasetId"),
               "updated_at": _now()}
    try:
        await _imports().update_one({"id": job["id"]}, {"$set": started})
    except Exception as exc:
        logger.exception("Recording Apify run %s failed; stopping it", run["id"])
        await _abort_quietly(run["id"])
        raise HTTPException(status_code=503, detail=(
            "The import could not be recorded, so the scrape was stopped. Try again shortly.")) from exc
    return await _progress({**job, **started})


def _already_running() -> HTTPException:
    return HTTPException(status_code=409, detail=(
        "This search is already being imported. Wait for it to finish before starting it again."))


async def _abort_quietly(run_id: Optional[str]) -> None:
    """Stop a paid run; a failure here is logged, not shown, since the job is ending anyway."""
    if not run_id:
        return
    try:
        await maps_import.abort_run(run_id)
    except Exception:
        logger.exception("Stopping Apify run %s failed", run_id)


@router.get("", response_model=List[dict])
async def list_imports(current_user: dict = Depends(get_current_user)):
    cursor = _imports().find({}).sort("created_at", -1).limit(RECENT_JOBS)
    return [_public(job) for job in await cursor.to_list(length=RECENT_JOBS)]


# ── Free business lists (Overture Maps) ───────────────────────────────

OPEN_DATA_FAILED = ("Saving the list stopped part way. Upload the same file again: "
                    "places already saved are skipped.")
OPEN_DATA_BUSY = "Another list is still saving. Wait for it to finish, then upload this one."
INSERT_BATCH = 500
DUPLICATE_KEY = 11000
# Held by the list being saved, so two uploads never both pass the duplicate
# check (only place ids have a unique index; phones and websites do not).
OPEN_DATA_KEY = "open-data"


async def _hold_open_data_slot(job: dict) -> None:
    """Record the job as the one list saving now, or refuse with 409."""
    stale_before = (datetime.utcnow() - STALE_IMPORT).isoformat()
    holder = await _imports().find_one({"active_key": OPEN_DATA_KEY})
    if holder and (holder.get("updated_at") or "") < stale_before:
        # The server stopped part way through saving it.
        await _mark_failed(holder["id"], OPEN_DATA_FAILED)
        holder = None
    if holder:
        raise HTTPException(status_code=409, detail=OPEN_DATA_BUSY)
    try:
        await _imports().insert_one({**job, "active_key": OPEN_DATA_KEY})
    except DuplicateKeyError as exc:
        raise HTTPException(status_code=409, detail=OPEN_DATA_BUSY) from exc


async def _unread_websites(import_id: str) -> List[str]:
    """Prospects saved by this job whose website has not been read yet."""
    cursor = get_prospects_collection().find(
        {"import_id": import_id, "website": {"$nin": [None, ""]}, "enriched_at": {"$in": [None, ""]}},
        {"_id": 0, "id": 1})
    return [p["id"] for p in await cursor.to_list(length=None)]


@router.post("/open-data", response_model=dict, status_code=201)
async def import_open_data(upload: open_places.OpenPlacesUpload, background_tasks: BackgroundTasks,
                           current_user: dict = Depends(require_manager_or_above)):
    """
    Save a free business list cut out of Overture Maps by
    extract_overture_places.py. Free, so there is no spend to guard; places
    already saved are skipped, and nothing is emailed.
    """
    now = _now()
    job = {
        "id": str(uuid.uuid4()),
        "source": open_places.SOURCE,
        "release": upload.release,
        "category": upload.category.value,
        "location": upload.region,
        "query": None,
        "part": upload.part,
        "parts": upload.parts,
        "max_places": len(upload.places),
        "estimate_usd": 0.0,
        "spend_cap_usd": 0.0,
        "status": ImportStatus.importing,
        "counts": {"found": 0, "created": 0, "duplicates": 0, "skipped": 0},
        "partial": False,
        "error": None,
        "started_by": current_user.get("email"),
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
    }
    await _hold_open_data_slot(job)
    try:
        to_enrich = await _save_open_places(job, upload)
    except Exception:
        logger.exception("Saving free business list %s failed", job["id"])
        await _mark_failed(job["id"], OPEN_DATA_FAILED)
        # Batches saved before the failure count as duplicates on the
        # re-upload, so their websites are queued now or never. Tasks added
        # to background_tasks are dropped when the route raises, so the
        # error goes back as a response that carries the task.
        saved = await _unread_websites(job["id"])
        return JSONResponse(status_code=500, content={"detail": OPEN_DATA_FAILED},
                            background=BackgroundTask(_enrich_all, saved) if saved else None)
    if to_enrich:
        background_tasks.add_task(_enrich_all, to_enrich)
    return await _progress(await _imports().find_one({"id": job["id"]}))


async def _save_open_places(job: dict, upload: open_places.OpenPlacesUpload) -> List[str]:
    """Save the new places in batches. Returns the new prospects with a website to read."""
    keys = await _known_keys()
    fresh, counts = open_places.new_places(upload, keys["place_ids"], keys["phones"], keys["sites"])
    documents = []
    for prospect, email in fresh:
        document = {**_new_prospect_document(prospect), **email,
                    "source": open_places.SOURCE, "import_id": job["id"]}
        if email:
            document["fit_score"] = _rescore(document)
        documents.append(document)

    collection = get_prospects_collection()
    for start in range(0, len(documents), INSERT_BATCH):
        batch = [dict(d) for d in documents[start:start + INSERT_BATCH]]
        try:
            await collection.insert_many(batch, ordered=False)
        except BulkWriteError as exc:
            errors = exc.details.get("writeErrors", [])
            if any(error.get("code") != DUPLICATE_KEY for error in errors):
                raise
            # Saved from another tab or upload since the duplicate check ran.
            counts["duplicates"] += len(errors)

    cursor = collection.find({"import_id": job["id"]}, {"_id": 0, "id": 1, "website": 1})
    mine = await cursor.to_list(length=None)
    counts["created"] = len(mine)
    await _imports().update_one({"id": job["id"]}, {"$unset": {"active_key": ""}, "$set": {
        "status": ImportStatus.done,
        "counts": counts,
        "prospect_ids": [p["id"] for p in mine],
        "updated_at": _now(),
        "finished_at": _now(),
    }})
    return [p["id"] for p in mine if p.get("website")]


async def _claim(job: dict) -> bool:
    """Take the job for saving. Only one request wins."""
    result = await _imports().update_one(
        {"id": job["id"], "status": ImportStatus.running},
        {"$set": {"status": ImportStatus.importing, "updated_at": _now()}})
    if result.matched_count:
        return True
    stale_before = (datetime.utcnow() - STALE_IMPORT).isoformat()
    if job.get("status") == ImportStatus.importing and (job.get("updated_at") or "") < stale_before:
        result = await _imports().update_one(
            {"id": job["id"], "status": ImportStatus.importing, "updated_at": job.get("updated_at")},
            {"$set": {"updated_at": _now()}})
        return bool(result.matched_count)
    return False


async def _known_keys() -> Dict[str, set]:
    """Place ids, phones and website hosts of everything already saved."""
    cursor = get_prospects_collection().find({}, {"_id": 0, "place_id": 1, "phone": 1, "website": 1})
    keys: Dict[str, set] = {"place_ids": set(), "phones": set(), "sites": set()}
    for prospect in await cursor.to_list(length=None):
        if prospect.get("place_id"):
            keys["place_ids"].add(prospect["place_id"])
        phone = maps_import.phone_key(prospect.get("phone"))
        if phone:
            keys["phones"].add(phone)
        site = maps_import.page_key(prospect.get("website"))
        if site:
            keys["sites"].add(site)
    return keys


async def _save_results(job: dict, partial: bool) -> List[str]:
    """Download, de-duplicate and save. Returns the new prospects still to be read."""
    items = await maps_import.fetch_items(job["dataset_id"])
    collection = get_prospects_collection()
    # An earlier attempt may have saved some before failing; those are this
    # import's own, not duplicates of something saved before.
    saved_earlier = await collection.count_documents({"import_id": job["id"]})
    keys = await _known_keys()
    fresh, counts = maps_import.dedupe_items(
        items, BusinessCategory(job["category"]), keys["place_ids"], keys["phones"], keys["sites"])

    for prospect in fresh:
        document = {**_new_prospect_document(prospect), "source": SOURCE, "import_id": job["id"]}
        try:
            await collection.insert_one(dict(document))
        except DuplicateKeyError:
            # Saved from a search in another tab since the duplicate check ran.
            counts["duplicates"] += 1

    cursor = collection.find({"import_id": job["id"]}, {"_id": 0, "id": 1, "website": 1, "enriched_at": 1})
    mine = await cursor.to_list(length=None)
    created_ids = [p["id"] for p in mine]
    to_enrich = [p["id"] for p in mine if p.get("website") and not p.get("enriched_at")]
    counts["created"] = len(created_ids)
    counts["duplicates"] = max(0, counts["duplicates"] - saved_earlier)
    await _imports().update_one({"id": job["id"]}, {"$unset": {"active_key": ""}, "$set": {
        "status": ImportStatus.done,
        "counts": counts,
        "partial": partial,
        "prospect_ids": created_ids,
        "updated_at": _now(),
        "finished_at": _now(),
    }})
    return to_enrich


async def _mark_failed(import_id: str, message: str) -> dict:
    await _imports().update_one({"id": import_id}, {"$unset": {"active_key": ""}, "$set": {
        "status": ImportStatus.failed, "error": message,
        "updated_at": _now(), "finished_at": _now()}})
    return await _imports().find_one({"id": import_id})


@router.post("/{import_id}/refresh", response_model=dict)
async def refresh_import(import_id: str, background_tasks: BackgroundTasks,
                         current_user: dict = Depends(get_current_user)):
    """Check on the scrape; once it has finished, save what it found."""
    job = await _imports().find_one({"id": import_id})
    if not job:
        raise HTTPException(status_code=404, detail="Import not found")
    if job["status"] in (ImportStatus.done, ImportStatus.failed) or job.get("source") == open_places.SOURCE:
        # A free list has no Apify run to check; it is saved when uploaded.
        return await _progress(job)
    if job["status"] == ImportStatus.starting:
        stale_before = (datetime.utcnow() - STALE_IMPORT).isoformat()
        if (job.get("updated_at") or "") < stale_before:
            # The server stopped between recording the job and starting Apify.
            return await _progress(await _mark_failed(import_id, "The import did not start. Start it again."))
        return await _progress(job)

    too_old = (datetime.utcnow() - MAX_RUN_AGE).isoformat()
    if job["status"] == ImportStatus.running and (job.get("created_at") or "") < too_old:
        await _abort_quietly(job.get("apify_run_id"))
        return await _progress(await _mark_failed(import_id, (
            "Apify was still scraping after two hours, so the import was stopped. "
            "Try a smaller area or fewer places.")))

    if job["status"] == ImportStatus.running:
        run = await maps_import.get_run(job["apify_run_id"])
        state = run.get("status") or ""
        dataset_id = run.get("defaultDatasetId") or job.get("dataset_id")
        await _imports().update_one({"id": import_id}, {"$set": {
            "apify_status": state, "dataset_id": dataset_id, "updated_at": _now()}})
        job = {**job, "apify_status": state, "dataset_id": dataset_id}
        if state in maps_import.FAILED_STATES:
            return await _progress(await _mark_failed(import_id, (
                "The Google Maps scrape failed on Apify. Try a smaller area or fewer places.")))
        if state not in maps_import.FINISHED_STATES | maps_import.PARTIAL_STATES:
            return await _progress(job)
        if not dataset_id:
            return await _progress(await _mark_failed(import_id, "Apify finished without any results."))

    if not await _claim(job):
        return await _progress(await _imports().find_one({"id": import_id}) or job)

    partial = (job.get("apify_status") or "") in maps_import.PARTIAL_STATES
    try:
        to_enrich = await _save_results(job, partial)
    except Exception as exc:
        logger.exception("Saving lead import %s failed", import_id)
        detail = exc.detail if isinstance(exc, HTTPException) else "Saving the results failed."
        attempts = (job.get("save_attempts") or 0) + 1
        if attempts >= MAX_SAVE_ATTEMPTS:
            message = f"{detail} Gave up after {attempts} tries."
            await _mark_failed(import_id, message)
            raise HTTPException(status_code=502, detail=message) from exc
        # Hand it back so the next progress check retries; saved places are skipped.
        await _imports().update_one({"id": import_id}, {"$set": {
            "status": ImportStatus.running, "save_attempts": attempts, "updated_at": _now()}})
        raise HTTPException(status_code=502, detail=f"{detail} It will retry on the next check.") from exc

    if to_enrich:
        background_tasks.add_task(_enrich_all, to_enrich)
    return await _progress(await _imports().find_one({"id": import_id}))


@router.post("/{import_id}/enrich", response_model=dict)
async def resume_enrichment(import_id: str, background_tasks: BackgroundTasks,
                            current_user: dict = Depends(get_current_user)):
    """Finish reading websites if the server restarted part way through."""
    job = await _imports().find_one({"id": import_id})
    if not job:
        raise HTTPException(status_code=404, detail="Import not found")
    pending = await _unread_websites(import_id)
    if pending:
        background_tasks.add_task(_enrich_all, pending)
    return {**await _progress(job), "queued": len(pending)}
