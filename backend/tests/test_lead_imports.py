import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.core.dependencies import get_current_user
from app.routers import lead_imports
from app.services import maps_import


def listing(place_id, title, phone=None, website=None, **extra):
    return {"placeId": place_id, "title": title, "phone": phone, "website": website,
            "address": "Pasadena, CA", **extra}


class FakeApify:
    """Stands in for the three Apify calls; records what was asked."""

    def __init__(self):
        self.status = "RUNNING"
        self.items = []
        self.started = []
        self.fetches = 0
        self.fail_fetch = False
        self.aborted = []

    async def start_run(self, actor_input, max_charge_usd):
        self.started.append((actor_input, max_charge_usd))
        return {"id": "run1", "status": "READY", "defaultDatasetId": "ds1"}

    async def get_run(self, run_id):
        return {"id": run_id, "status": self.status, "defaultDatasetId": "ds1"}

    async def abort_run(self, run_id):
        self.aborted.append(run_id)

    async def fetch_items(self, dataset_id):
        self.fetches += 1
        if self.fail_fetch:
            raise maps_import.ApifyError(status_code=502, detail="Could not download results from Apify.")
        return list(self.items)


@pytest.fixture
def apify(monkeypatch):
    fake = FakeApify()
    object.__setattr__(get_settings(), "APIFY_API_TOKEN", "apify_test_token")
    for name in ("start_run", "get_run", "fetch_items", "abort_run"):
        monkeypatch.setattr(maps_import, name, getattr(fake, name))
    return fake


@pytest.fixture
def enriched(monkeypatch):
    queued = []

    async def fake_enrich_all(ids):
        queued.extend(ids)

    monkeypatch.setattr(lead_imports, "_enrich_all", fake_enrich_all)
    return queued


@pytest.fixture
async def client(db):
    app = FastAPI()
    app.include_router(lead_imports.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"email": "lou@example.com", "role": "admin"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


async def start(client, **body):
    payload = {"category": "hotel", "location": "Pasadena, CA", "max_places": 100, **body}
    response = await client.post("/api/lead-scanner/imports", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


async def refresh(client, job_id):
    return await client.post(f"/api/lead-scanner/imports/{job_id}/refresh")


async def test_imports_need_a_login(db):
    app = FastAPI()
    app.include_router(lead_imports.router, prefix="/api")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for method, path in [("get", "/api/lead-scanner/imports"),
                             ("post", "/api/lead-scanner/imports"),
                             ("post", "/api/lead-scanner/imports/x/refresh")]:
            assert (await getattr(ac, method)(path)).status_code in (401, 403), path


async def test_without_a_token_the_form_says_so_and_nothing_starts(client):
    object.__setattr__(get_settings(), "APIFY_API_TOKEN", None)
    config = (await client.get("/api/lead-scanner/imports/config")).json()
    assert config["ready"] is False
    response = await client.post("/api/lead-scanner/imports",
                                 json={"category": "hotel", "location": "Pasadena, CA"})
    assert response.status_code == 503
    assert "APIFY_API_TOKEN" in response.json()["detail"]


async def test_place_count_is_bounded(client, apify):
    for bad in (5, 5000):
        response = await client.post("/api/lead-scanner/imports",
                                     json={"category": "hotel", "location": "LA", "max_places": bad})
        assert response.status_code == 422
    assert apify.started == []


async def test_start_records_the_job_with_its_cost_cap(client, apify):
    job = await start(client)
    assert job["status"] == "running"
    assert job["estimate_usd"] == 0.4
    assert apify.started[0][1] == job["spend_cap_usd"] == 0.5
    assert apify.started[0][0]["searchStringsArray"][0] == "hotel"
    listed = (await client.get("/api/lead-scanner/imports")).json()
    assert [j["id"] for j in listed] == [job["id"]]


async def test_a_running_scrape_is_left_alone(client, apify, db):
    job = await start(client)
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "running"
    assert apify.fetches == 0
    assert db.prospects.documents == []


async def test_a_finished_scrape_saves_only_new_businesses(client, apify, db, enriched):
    db.prospects.documents.append({"id": "old1", "place_id": "ChIJsaved", "business_name": "Saved"})
    db.prospects.documents.append({"id": "old2", "place_id": "osm:node/1", "phone": "(626) 555-0177",
                                   "business_name": "From the map backup"})
    job = await start(client)
    apify.status = "SUCCEEDED"
    apify.items = [
        listing("ChIJnew1", "Grand Hotel", "(626) 555-0100", "https://grand.example"),
        listing("ChIJnew2", "Small Inn", "(626) 555-0101"),
        listing("ChIJsaved", "Saved"),
        listing("ChIJdup", "Same Phone As OSM Record", "626.555.0177"),
        listing("ChIJclosed", "Closed Inn", permanentlyClosed=True),
    ]
    body = (await refresh(client, job["id"])).json()

    assert body["status"] == "done"
    assert body["partial"] is False
    assert body["counts"] == {"found": 5, "created": 2, "duplicates": 2, "skipped": 1}
    saved = {p["place_id"]: p for p in db.prospects.documents if p.get("import_id") == job["id"]}
    assert set(saved) == {"ChIJnew1", "ChIJnew2"}
    assert all(p["source"] == "google_maps_import" for p in saved.values())
    assert saved["ChIJnew1"]["fit_score"] > 0 and saved["ChIJnew1"]["public_token"]
    assert saved["ChIJnew1"]["outreach_status"] == "not_contacted"
    assert saved["ChIJnew1"]["sequence_status"] == "none"   # importing never starts emails
    # Only the business with a website is queued for contact-finding.
    assert enriched == [saved["ChIJnew1"]["id"]]
    assert body["enrichment"]["with_website"] == 1
    assert "prospect_ids" not in body


async def test_checking_again_does_not_import_twice(client, apify, db, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    apify.items = [listing("ChIJnew1", "Grand Hotel")]
    await refresh(client, job["id"])
    again = (await refresh(client, job["id"])).json()
    assert again["status"] == "done"
    assert apify.fetches == 1
    assert len(db.prospects.documents) == 1


async def test_a_scrape_stopped_at_the_spend_cap_still_saves_what_it_found(client, apify, db, enriched):
    job = await start(client)
    apify.status = "ABORTED"
    apify.items = [listing("ChIJnew1", "Grand Hotel")]
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "done"
    assert body["partial"] is True
    assert body["counts"]["created"] == 1


async def test_a_failed_scrape_is_reported(client, apify, db):
    job = await start(client)
    apify.status = "FAILED"
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "failed"
    assert "failed on Apify" in body["error"]
    assert apify.fetches == 0


async def test_a_failed_save_is_retried_on_the_next_check(client, apify, db, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    apify.items = [listing("ChIJnew1", "Grand Hotel")]
    apify.fail_fetch = True
    response = await refresh(client, job["id"])
    assert response.status_code == 502
    assert "retry" in response.json()["detail"]
    assert db.lead_imports.documents[0]["status"] == "running"

    apify.fail_fetch = False
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "done"
    assert body["counts"]["created"] == 1


async def test_a_job_another_request_is_saving_is_not_saved_again(client, apify, db, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    db.lead_imports.documents[0]["status"] = "importing"
    db.lead_imports.documents[0]["updated_at"] = "2999-01-01T00:00:00"
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "importing"
    assert apify.fetches == 0


async def test_a_save_cut_off_by_a_restart_is_picked_up_again(client, apify, db, enriched):
    job = await start(client)
    apify.items = [listing("ChIJnew1", "Grand Hotel")]
    db.lead_imports.documents[0]["status"] = "importing"
    db.lead_imports.documents[0]["apify_status"] = "SUCCEEDED"
    db.lead_imports.documents[0]["updated_at"] = "2000-01-01T00:00:00"
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "done"
    assert apify.fetches == 1


async def test_resume_queues_only_websites_not_yet_read(client, apify, db, enriched):
    job = await start(client)
    db.prospects.documents.extend([
        {"id": "a", "import_id": job["id"], "website": "https://a.example"},
        {"id": "b", "import_id": job["id"], "website": "https://b.example",
         "enriched_at": "2026-11-29T10:00:00"},
        {"id": "c", "import_id": job["id"], "website": None},
        {"id": "d", "import_id": "other", "website": "https://d.example"},
    ])
    body = (await client.post(f"/api/lead-scanner/imports/{job['id']}/enrich")).json()
    assert body["queued"] == 1
    assert enriched == ["a"]


async def test_unknown_import_is_a_404(client, apify):
    assert (await refresh(client, "nope")).status_code == 404


# ── Cost and reliability guards ───────────────────────────────────────

async def test_a_run_still_stopping_is_waited_for(client, apify):
    job = await start(client)
    for state in ("ABORTING", "TIMING-OUT"):
        apify.status = state
        assert (await refresh(client, job["id"])).json()["status"] == "running"
    assert apify.fetches == 0


async def test_the_same_search_cannot_be_started_twice_at_once(client, apify):
    await start(client)
    response = await client.post("/api/lead-scanner/imports",
                                 json={"category": "hotel", "location": "pasadena,  CA", "max_places": 100})
    assert response.status_code == 409
    assert len(apify.started) == 1


async def test_the_same_search_can_run_again_once_finished(client, apify, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    await refresh(client, job["id"])
    again = await start(client)
    assert again["id"] != job["id"]
    assert len(apify.started) == 2


async def test_imports_stop_at_the_daily_spend_limit(client, apify):
    settings = get_settings()
    original = settings.LEAD_IMPORT_DAILY_SPEND_USD
    object.__setattr__(settings, "LEAD_IMPORT_DAILY_SPEND_USD", 1.0)
    try:
        await start(client, location="Pasadena, CA")
        await start(client, location="Glendale, CA")
        response = await client.post("/api/lead-scanner/imports",
                                     json={"category": "hotel", "location": "Burbank, CA", "max_places": 100})
        assert response.status_code == 429
        assert "daily limit" in response.json()["detail"]
        assert len(apify.started) == 2
    finally:
        object.__setattr__(settings, "LEAD_IMPORT_DAILY_SPEND_USD", original)


async def test_a_run_apify_refused_leaves_no_job_behind(client, apify, db, monkeypatch):
    async def refuse(actor_input, max_charge_usd):
        raise maps_import.ApifyError(status_code=402, detail="The Apify account is out of credit.")

    monkeypatch.setattr(maps_import, "start_run", refuse)
    response = await client.post("/api/lead-scanner/imports",
                                 json={"category": "hotel", "location": "Pasadena, CA", "max_places": 100})
    assert response.status_code == 402
    assert db.lead_imports.documents == []


async def test_a_save_that_keeps_failing_gives_up(client, apify, db, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    apify.fail_fetch = True
    for _ in range(lead_imports.MAX_SAVE_ATTEMPTS - 1):
        response = await refresh(client, job["id"])
        assert response.status_code == 502
        assert "retry" in response.json()["detail"]
    response = await refresh(client, job["id"])
    assert response.status_code == 502
    assert "Gave up" in response.json()["detail"]
    stored = db.lead_imports.documents[0]
    assert stored["status"] == "failed"
    assert "active_key" not in stored
    assert (await refresh(client, job["id"])).json()["status"] == "failed"
    assert apify.fetches == lead_imports.MAX_SAVE_ATTEMPTS


async def test_a_scrape_running_for_hours_is_stopped(client, apify, db):
    job = await start(client)
    db.lead_imports.documents[0]["created_at"] = "2026-01-01T00:00:00"
    body = (await refresh(client, job["id"])).json()
    assert body["status"] == "failed"
    assert "two hours" in body["error"]
    assert apify.aborted == ["run1"]


async def test_a_job_that_never_reached_apify_is_cleared(client, apify, db):
    db.lead_imports.documents.append({
        "id": "stuck", "status": "starting", "active_key": "hotel|la|", "counts": {},
        "created_at": "2026-01-01T00:00:00", "updated_at": "2026-01-01T00:00:00"})
    body = (await refresh(client, "stuck")).json()
    assert body["status"] == "failed"
    assert "active_key" not in db.lead_imports.documents[0]


async def test_a_retry_counts_and_reads_what_an_earlier_attempt_saved(client, apify, db, enriched):
    job = await start(client)
    apify.status = "SUCCEEDED"
    apify.items = [listing("ChIJa", "A Hotel", "(626) 555-0100", "https://a.example"),
                   listing("ChIJb", "B Hotel", "(626) 555-0101", "https://b.example")]
    # The first attempt saved A, then the server stopped before it finished.
    db.prospects.documents.append({"id": "a1", "place_id": "ChIJa", "phone": "(626) 555-0100",
                                   "website": "https://a.example", "business_name": "A Hotel",
                                   "import_id": job["id"]})
    body = (await refresh(client, job["id"])).json()
    assert body["counts"]["created"] == 2
    assert body["counts"]["duplicates"] == 0
    b_id = next(p["id"] for p in db.prospects.documents if p.get("place_id") == "ChIJb")
    assert sorted(enriched) == sorted(["a1", b_id])


async def test_starting_a_paid_import_needs_a_manager(db, apify):
    app = FastAPI()
    app.include_router(lead_imports.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"email": "tech@example.com", "role": "technician"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/api/lead-scanner/imports",
                                 json={"category": "hotel", "location": "Pasadena, CA", "max_places": 100})
    assert response.status_code == 403
    assert apify.started == []
