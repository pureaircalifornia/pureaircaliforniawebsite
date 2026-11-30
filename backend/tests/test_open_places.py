import argparse

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

import extract_overture_places as extract
from app.core.dependencies import get_current_user
from app.models.prospect import BusinessCategory
from app.routers import lead_imports, lead_scanner
from app.services import maps_import
from app.services import open_places as op

URL = "/api/lead-scanner/imports/open-data"


def place(pid, name, phone=None, website=None, email=None, **extra):
    return {"id": pid, "name": name, "address": "1 Main St, Pasadena, CA 91101",
            "phone": phone, "website": website, "email": email, "taxonomy": "hotel",
            "confidence": 0.9, **extra}


def upload(places, **extra):
    return {"format": op.FILE_FORMAT, "source": "overture", "release": "2026-11-18.0",
            "region": "Greater Los Angeles", "category": "hotel", "places": places, **extra}


@pytest.fixture
def enriched(monkeypatch):
    queued = []

    async def fake_enrich_all(ids):
        queued.extend(ids)

    monkeypatch.setattr(lead_imports, "_enrich_all", fake_enrich_all)
    return queued


def app_for(role):
    app = FastAPI()
    app.include_router(lead_imports.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"email": "lou@example.com", "role": role}
    return app


@pytest.fixture
async def client(db):
    async with AsyncClient(transport=ASGITransport(app=app_for("admin")), base_url="http://test") as ac:
        yield ac


# ── Mapping ───────────────────────────────────────────────────────────

def test_phones_read_like_the_ones_saved_from_google():
    assert op.display_phone("+12135550100") == "(213) 555-0100"
    assert op.display_phone("213.555.0100") == "(213) 555-0100"
    assert op.display_phone("+44 20 7946 0958") is None
    assert op.display_phone(None) is None


def test_a_place_becomes_a_prospect_with_its_own_id_space():
    prospect = op.place_to_prospect(op.OpenPlace(**place(
        "abc", "  Grand   Hotel ", "+16265550100", "grand.example")), BusinessCategory.hotel)
    assert prospect.business_name == "Grand Hotel"
    assert prospect.place_id == "overture:abc"
    assert prospect.phone == "(626) 555-0100"
    assert prospect.website.startswith("https://grand.example")
    assert prospect.types == ["hotel"]


@pytest.mark.parametrize("email, contact", [
    ("info@grand.example", True),           # role inbox on its own domain
    ("sam.ortiz@grand.example", True),      # a person on its own domain
    ("grandhotel@gmail.com", False),        # free mail: waits for the website to confirm it
    ("hello@webdesigner.example", False),   # someone else: kept, never the contact
])
def test_the_listing_email_is_the_contact_only_when_it_may_be_sent_to(email, contact):
    item = op.OpenPlace(**place("abc", "Grand", website="https://grand.example", email=email))
    fields = op.email_fields(item, op.place_to_prospect(item, BusinessCategory.hotel))
    assert fields["found_emails"][0]["email"] == email
    assert fields["found_emails"][0]["source"] == op.EMAIL_SOURCE
    assert ("contact_email" in fields) is contact


@pytest.mark.parametrize("website", [None, "https://www.facebook.com/grandhotel"])
def test_without_a_website_of_its_own_the_listing_email_is_never_the_contact(website):
    item = op.OpenPlace(**place("abc", "Grand", website=website, email="bob@someotherco.example"))
    fields = op.email_fields(item, op.place_to_prospect(item, BusinessCategory.hotel))
    assert fields["found_emails"][0]["email"] == "bob@someotherco.example"
    assert "contact_email" not in fields


def test_branches_sharing_a_homepage_or_an_office_phone_are_all_kept():
    upload_ = op.OpenPlacesUpload(**upload([
        place("a", "Smile Dental Pasadena", "+16265550100", "https://smile.example"),
        place("b", "Smile Dental Glendale", "+18185550100", "https://smile.example"),
        place("c", "Oak HOA", "+16265550199", "https://oak.example"),
        place("d", "Elm HOA", "+16265550199", "https://elm.example"),
        place("e", "Smile Dental Pasadena again", "+16265550100", "https://smile.example/"),
        place("f", "Same phone, no website", "+16265550199"),
    ]))
    fresh, counts = op.new_places(upload_, set(), set(), set())
    assert [p.place_id for p, _ in fresh] == ["overture:a", "overture:b", "overture:c", "overture:d"]
    assert counts["duplicates"] == 2


def test_a_broken_listing_email_is_ignored():
    item = op.OpenPlace(**place("abc", "Grand", website="https://grand.example", email="not-an-email"))
    assert op.email_fields(item, op.place_to_prospect(item, BusinessCategory.hotel)) == {}


# ── Upload ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("change", [
    {"format": "something-else"},
    {"source": "google"},
    {"category": "spaceport"},
    {"places": []},
    {"places": [{"name": "No id"}]},
    {"places": [place("x", "A" * 201)]},
])
async def test_files_that_are_not_ours_are_refused(client, db, change):
    response = await client.post(URL, json={**upload([place("a", "A")]), **change})
    assert response.status_code == 422
    assert db.prospects.documents == []


async def test_an_upload_is_capped(client):
    places = [place(str(i), f"Hotel {i}") for i in range(op.MAX_PLACES_PER_UPLOAD + 1)]
    assert (await client.post(URL, json=upload(places))).status_code == 422


async def test_new_places_are_saved_and_saved_ones_skipped(client, db, enriched):
    db.prospects.documents.append({"id": "g1", "place_id": "ChIJsaved", "phone": "(626) 555-0177",
                                   "business_name": "Saved from Google"})
    body = (await client.post(URL, json=upload([
        place("a", "Grand Hotel", "+16265550100", "https://grand.example", "info@grand.example"),
        place("b", "Small Inn", "+16265550101"),
        place("c", "Same phone as a Google record", "+16265550177"),
        place("d", "Grand Hotel again", "+16265550100"),
    ]))).json()
    assert body["status"] == "done"
    assert body["source"] == "overture"
    assert body["counts"] == {"found": 4, "created": 2, "duplicates": 2, "skipped": 0}
    saved = {p["place_id"]: p for p in db.prospects.documents if p.get("source") == "overture"}
    assert set(saved) == {"overture:a", "overture:b"}
    grand = saved["overture:a"]
    assert grand["contact_email"] == "info@grand.example"
    assert grand["email_quality"] == "role"
    assert grand["import_id"] == body["id"]
    assert grand["sequence_status"] == "none"
    assert enriched == [grand["id"]]


async def test_uploading_the_same_file_twice_saves_nothing_new(client, db, enriched):
    places = [place("a", "Grand Hotel", "+16265550100", "https://grand.example")]
    await client.post(URL, json=upload(places))
    again = (await client.post(URL, json=upload(places))).json()
    assert again["counts"]["created"] == 0
    assert again["counts"]["duplicates"] == 1
    assert len(db.prospects.documents) == 1


async def test_a_free_list_is_never_checked_on_apify(client, db, enriched, monkeypatch):
    async def no_apify(run_id):
        raise AssertionError("a free list has no Apify run")

    monkeypatch.setattr(maps_import, "get_run", no_apify)
    job = (await client.post(URL, json=upload([place("a", "A")]))).json()
    db.lead_imports.documents[0]["status"] = "importing"  # as if cut off part way
    response = await client.post(f"/api/lead-scanner/imports/{job['id']}/refresh")
    assert response.status_code == 200


async def test_one_list_saves_at_a_time(client, db, enriched):
    await client.post(URL, json=upload([place("a", "A")]))
    assert "active_key" not in db.lead_imports.documents[0]  # released when done
    db.lead_imports.documents.append({"id": "busy", "active_key": lead_imports.OPEN_DATA_KEY,
                                      "status": "importing", "updated_at": lead_imports._now()})
    response = await client.post(URL, json=upload([place("b", "B")]))
    assert response.status_code == 409
    assert [p["place_id"] for p in db.prospects.documents] == ["overture:a"]


async def test_a_list_left_saving_by_a_restart_does_not_block_the_next(client, db, enriched):
    db.lead_imports.documents.append({"id": "old", "active_key": lead_imports.OPEN_DATA_KEY,
                                      "status": "importing", "updated_at": "2026-01-01T00:00:00"})
    assert (await client.post(URL, json=upload([place("b", "B")]))).status_code == 201
    old = next(job for job in db.lead_imports.documents if job["id"] == "old")
    assert old["status"] == "failed"
    assert "active_key" not in old


async def test_places_saved_before_a_failure_still_get_their_websites_read(client, db, enriched, monkeypatch):
    real_find = db.prospects.find

    def failing_find(query, *args, **kwargs):
        if query.get("import_id") and "website" not in query:
            raise RuntimeError("connection dropped")
        return real_find(query, *args, **kwargs)

    monkeypatch.setattr(db.prospects, "find", failing_find)
    response = await client.post(URL, json=upload([place("a", "Grand", website="https://grand.example")]))
    assert response.status_code == 500
    assert enriched == [db.prospects.documents[0]["id"]]
    assert db.lead_imports.documents[0]["status"] == "failed"


async def test_uploading_needs_a_manager(db):
    async with AsyncClient(transport=ASGITransport(app=app_for("technician")), base_url="http://test") as ac:
        response = await ac.post(URL, json=upload([place("a", "A")]))
    assert response.status_code == 403
    assert db.prospects.documents == []


# ── Reading the website later ─────────────────────────────────────────

async def test_reading_the_website_keeps_the_listing_email_and_copes_with_old_records(db, monkeypatch):
    db.prospects.documents.append({
        "id": "p", "business_name": "Grand", "business_category": "hotel",
        "website": "https://grand.example",
        "found_emails": ["legacy@grand.example",
                         {"email": "info@grand.example", "source": op.EMAIL_SOURCE, "confidence": 70}]})

    async def fake_finder(website, name, phone):
        return {"emails": [{"email": "gm@grand.example", "source": "website", "confidence": 80}],
                "contacts": [], "domain": "grand.example", "mx_valid": True, "best": None}

    monkeypatch.setattr(lead_scanner, "find_emails_for_business", fake_finder)
    await lead_scanner.enrich_prospect("p")
    emails = [e["email"] for e in db.prospects.documents[0]["found_emails"]]
    assert emails == ["gm@grand.example", "info@grand.example"]


# ── The extract script ────────────────────────────────────────────────

def test_every_scanner_type_but_other_has_overture_categories():
    assert set(extract.TYPES) == {c.value for c in BusinessCategory} - {"other"}
    for business_type in extract.TYPES:
        assert extract.type_condition(business_type)


def test_addresses_read_like_a_postal_address():
    assert extract.format_address({"freeform": "1 Main St", "locality": "Pasadena",
                                   "region": "US-CA", "postcode": "91101-1234"}) == "1 Main St, Pasadena, CA 91101"
    assert extract.format_address({"freeform": "1 Main St"}) == "1 Main St"
    assert extract.format_address(None) is None


def test_a_row_becomes_an_upload_record_the_server_accepts():
    record = extract.to_record({
        "id": "08f2", "name": "  Grand   Hotel ", "addresses": [{"freeform": "1 Main St", "locality": "Pasadena"}],
        "phones": ["", "+16265550100"], "websites": ["https://grand.example"], "emails": None,
        "taxonomy": "hotel", "confidence": 0.8765})
    assert record["name"] == "Grand Hotel"
    assert record["phone"] == "+16265550100"
    assert record["email"] is None
    assert record["confidence"] == 0.88
    op.OpenPlace(**record)
    assert extract.to_record({"id": "x", "name": "   "}) is None


def test_big_lists_are_split_to_what_one_upload_takes():
    parts = extract.split_parts([{"n": i} for i in range(12001)])
    assert [len(p) for p in parts] == [5000, 5000, 2001]
    assert extract.PART_SIZE == op.MAX_PLACES_PER_UPLOAD


def test_paths_and_releases_cannot_break_the_query(tmp_path):
    assert extract.sql_path(tmp_path / "O'Brien" / "x.parquet").endswith("O''Brien/x.parquet'")
    assert extract.parse_release("2026-11-18.0") == "2026-11-18.0"
    with pytest.raises(argparse.ArgumentTypeError):
        extract.parse_release("2026-11-18.0'; DROP")
    la = extract.cache_path(tmp_path, "2026-11-18.0", "LA", extract.DEFAULT_BBOX)
    other = extract.cache_path(tmp_path, "2026-11-18.0", "LA", (-118.5, 33.9, -118.1, 34.2))
    assert la != other


def test_unknown_types_are_refused_by_name():
    with pytest.raises(argparse.ArgumentTypeError, match="spaceport"):
        extract.parse_types("hotel,spaceport")
