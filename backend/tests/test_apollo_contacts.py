import json

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import get_settings
from app.core.dependencies import get_current_user
from app.models.prospect import BusinessCategory
from app.routers import lead_scanner
from app.services import apollo_contacts as ac
from app.services.outreach_sequence import email_grade_for
from app.services.prospect_quality import SENDABLE_GRADES

PLAN_REFUSAL = json.dumps({"error": "The api/v1/mixed_people/api_search API is not included in your Free plan",
                           "error_code": "API_INACCESSIBLE"})


@pytest.fixture
def key():
    object.__setattr__(get_settings(), "APOLLO_API_KEY", "apollo_test_key")


def apollo(people=None, person=None, search_status=200, search_body=None):
    """A fake Apollo: one people search, then one match. Records the calls."""
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append((request.url.path, body, request.headers.get("x-api-key")))
        if request.url.path.endswith("/mixed_people/api_search"):
            if search_status != 200:
                return httpx.Response(search_status, text=search_body or "")
            return httpx.Response(200, json={"people": people or []})
        if request.url.path.endswith("/people/match"):
            return httpx.Response(200, json={"person": person})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


# ── Choosing the person ───────────────────────────────────────────────

def test_people_are_ranked_by_how_close_their_title_is_to_the_buyer():
    people = [{"id": "1", "title": "Front Desk Agent"},
              {"id": "2", "title": "General Manager"},
              {"id": "3", "title": "Director of Engineering"},
              {"title": "Chief Engineer"}]                 # no id, cannot be looked up
    ranked = ac.rank_people(people, ac.titles_for(BusinessCategory.hotel))
    assert [p["id"] for p in ranked] == ["3", "2"]


def test_every_category_has_buyer_titles():
    for category in BusinessCategory:
        assert ac.titles_for(category)


@pytest.mark.parametrize("email, status, expected", [
    ("maria@grand.example", "verified", ("maria@grand.example", "named")),
    ("Facilities@Grand.example", "verified", ("facilities@grand.example", "buyer_role")),
    ("maria@grand.example", "guessed", None),
    ("maria@grand.example", "unavailable", None),
    ("maria@gmail.com", "verified", None),               # personal address
    ("maria@agency.example", "verified", None),          # someone else's domain
    (None, "verified", None),
])
def test_only_verified_work_addresses_are_used(email, status, expected):
    assert ac.usable_email(email, status, "grand.example") == expected


# ── Talking to Apollo ─────────────────────────────────────────────────

async def test_finds_the_buyer_and_their_verified_email(key):
    client, calls = apollo(
        people=[{"id": "p9", "title": "General Manager"}, {"id": "p7", "title": "Chief Engineer"}],
        person={"id": "p7", "name": "Sam Ortiz", "title": "Chief Engineer",
                "email": "sam@grand.example", "email_status": "verified",
                "linkedin_url": "https://www.linkedin.com/in/sam"})
    async with client:
        contact = await ac.find_decision_maker("grand.example", BusinessCategory.hotel, client=client)
    assert contact["name"] == "Sam Ortiz"
    assert contact["email"] == "sam@grand.example"
    assert contact["email_grade"] == "named"
    search, match = calls
    assert search[1]["q_organization_domains_list"] == ["grand.example"]
    assert "chief engineer" in search[1]["person_titles"]
    assert search[2] == "apollo_test_key"
    assert match[1] == {"id": "p7", "reveal_personal_emails": False}


async def test_nobody_suitable_spends_no_credit(key):
    client, calls = apollo(people=[{"id": "1", "title": "Housekeeper"}])
    async with client:
        assert await ac.find_decision_maker("grand.example", BusinessCategory.hotel, client=client) is None
    assert len(calls) == 1          # the search only; no match, so no credit


async def test_the_free_plan_refusal_is_explained(key):
    client, _ = apollo(search_status=403, search_body=PLAN_REFUSAL)
    async with client:
        with pytest.raises(ac.ApolloError) as caught:
            await ac.find_decision_maker("grand.example", BusinessCategory.hotel, client=client)
    assert caught.value.status_code == 402
    assert "paid plan" in caught.value.detail


async def test_no_key_means_a_setup_message():
    object.__setattr__(get_settings(), "APOLLO_API_KEY", None)
    with pytest.raises(ac.ApolloError) as caught:
        await ac.find_decision_maker("grand.example", BusinessCategory.hotel)
    assert "APOLLO_API_KEY" in caught.value.detail


# ── Storing what was found ────────────────────────────────────────────

CONTACT = {"name": "Sam Ortiz", "title": "Chief Engineer", "email": "sam@grand.example",
           "email_grade": "named", "email_status": "verified", "apollo_id": "p7"}


def test_empty_fields_are_filled_and_the_address_is_sendable():
    prospect = {"id": "p", "website": "https://grand.example", "found_emails": []}
    updates = ac.apply_contact(prospect, CONTACT, "2026-11-29T10:00:00")
    assert updates["contact_name"] == "Sam Ortiz"
    assert updates["contact_title"] == "Chief Engineer"
    assert updates["contact_email"] == "sam@grand.example"
    merged = {**prospect, **updates}
    assert email_grade_for(merged, "sam@grand.example") in SENDABLE_GRADES


def test_nothing_a_person_entered_is_replaced():
    prospect = {"id": "p", "contact_name": "Lou's contact", "contact_email": "gm@grand.example",
                "found_emails": [{"email": "info@grand.example", "source": "website"}]}
    updates = ac.apply_contact(prospect, CONTACT, "2026-11-29T10:00:00")
    assert "contact_name" not in updates and "contact_email" not in updates
    # Apollo's address is kept as an option alongside what the website showed.
    assert [e["email"] for e in updates["found_emails"]] == ["info@grand.example", "sam@grand.example"]
    assert updates["apollo_contact"] == CONTACT


def test_no_result_is_remembered_so_it_is_not_paid_for_again():
    updates = ac.apply_contact({"id": "p"}, None, "2026-11-29T10:00:00")
    assert updates == {"apollo_checked_at": "2026-11-29T10:00:00", "apollo_contact": None}


# ── Endpoints ─────────────────────────────────────────────────────────

@pytest.fixture
async def client(db):
    app = FastAPI()
    app.include_router(lead_scanner.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"email": "lou@example.com", "role": "admin"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield http


def saved(pid, score, website="https://site.example", **extra):
    return {"id": pid, "business_name": pid.upper(), "business_category": "hotel",
            "website": website, "fit_score": score, "outreach_status": "not_contacted", **extra}


async def test_top_lookup_goes_best_first_and_skips_ones_not_worth_a_credit(client, db, monkeypatch):
    db.prospects.documents.extend([
        saved("low", 40, "https://low.example"),
        saved("best", 90, "https://best.example"),
        saved("facebook", 95, "https://facebook.com/x"),
        saved("named", 99, "https://named.example", contact_name="Already Known"),
        saved("checked", 98, "https://checked.example", apollo_checked_at="2026-11-01T00:00:00"),
        saved("emailed", 97, "https://emailed.example", outreach_status="email_sent"),
    ])
    looked_up = []

    async def fake_find(domain, category):
        looked_up.append(domain)
        return {**CONTACT, "email": f"gm@{domain}", "name": f"GM of {domain}"}

    monkeypatch.setattr(ac, "find_decision_maker", fake_find)
    body = (await client.post("/api/lead-scanner/apollo/top", json={"limit": 2})).json()
    assert looked_up == ["best.example", "low.example"]
    assert body["checked"] == 2 and body["found_emails"] == 2 and body["stopped"] is None
    best = next(p for p in db.prospects.documents if p["id"] == "best")
    assert best["contact_name"] == "GM of best.example"
    assert best["apollo_checked_at"]


async def test_top_lookup_stops_at_an_account_problem(client, db, monkeypatch):
    db.prospects.documents.extend([saved("a", 90, "https://a.example"), saved("b", 80, "https://b.example")])

    async def refused(domain, category):
        raise ac.ApolloError(status_code=402, detail="Your Apollo plan does not allow people search")

    monkeypatch.setattr(ac, "find_decision_maker", refused)
    body = (await client.post("/api/lead-scanner/apollo/top", json={"limit": 5})).json()
    assert body["checked"] == 0
    assert "Apollo plan" in body["stopped"]
    assert not any(p.get("apollo_checked_at") for p in db.prospects.documents)


async def test_top_lookup_is_capped(client, db):
    response = await client.post("/api/lead-scanner/apollo/top", json={"limit": ac.MAX_TOP_LOOKUPS + 1})
    assert response.status_code == 422


async def test_single_lookup_needs_a_real_website(client, db):
    db.prospects.documents.append(saved("fb", 50, "https://www.facebook.com/x"))
    response = await client.post("/api/lead-scanner/prospects/fb/apollo")
    assert response.status_code == 400
    assert (await client.post("/api/lead-scanner/prospects/missing/apollo")).status_code == 404


async def test_a_prospect_another_lookup_claimed_is_not_paid_for_twice(client, db, monkeypatch):
    db.prospects.documents.extend([saved("a", 90, "https://a.example"), saved("b", 80, "https://b.example")])
    looked_up = []

    async def fake_find(domain, category):
        looked_up.append(domain)
        if domain == "a.example":
            # A second click claims b while a is being looked up.
            next(p for p in db.prospects.documents if p["id"] == "b")["apollo_checked_at"] = "now"
        return None

    monkeypatch.setattr(ac, "find_decision_maker", fake_find)
    body = (await client.post("/api/lead-scanner/apollo/top", json={"limit": 5})).json()
    assert looked_up == ["a.example"]
    assert body["checked"] == 1


async def test_an_email_typed_during_the_lookup_is_kept(client, db, monkeypatch):
    db.prospects.documents.append(saved("a", 90, "https://grand.example"))

    async def fake_find(domain, category):
        db.prospects.documents[0]["contact_email"] = "owner-typed@grand.example"
        return CONTACT

    monkeypatch.setattr(ac, "find_decision_maker", fake_find)
    response = await client.post("/api/lead-scanner/prospects/a/apollo")
    assert response.status_code == 200
    stored = db.prospects.documents[0]
    assert stored["contact_email"] == "owner-typed@grand.example"
    assert stored["contact_name"] == "Sam Ortiz"
    assert "sam@grand.example" in [e["email"] for e in stored["found_emails"]]


async def test_reading_the_website_again_keeps_the_apollo_address(db, monkeypatch):
    db.prospects.documents.append({
        "id": "p", "business_name": "Grand", "business_category": "hotel", "website": "https://grand.example",
        "found_emails": [{"email": "sam@grand.example", "source": ac.APOLLO_SOURCE, "confidence": 90}]})

    async def fake_finder(website, name, phone):
        return {"emails": [{"email": "info@grand.example", "source": "website", "confidence": 60}],
                "contacts": [], "domain": "grand.example", "mx_valid": True, "best": None}

    monkeypatch.setattr(lead_scanner, "find_emails_for_business", fake_finder)
    await lead_scanner.enrich_prospect("p")
    emails = [e["email"] for e in db.prospects.documents[0]["found_emails"]]
    assert emails == ["info@grand.example", "sam@grand.example"]
