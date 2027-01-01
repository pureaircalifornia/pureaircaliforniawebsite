"""The weekday run: who it picks, when it stops, and what it tells the owner."""
import random
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_current_user
from app.routers import outreach, outreach_automation
from app.services import outreach_automation as automation
from app.services import outreach_events, subject_testing
from app.services import outreach_sequence as seq
from app.services.instantly import InstantlyError
from app.services.outreach_composer import compose_step, opening_template_ids
from app.services.outreach_state import daily_allowance, get_state, update_state

MONDAY_10AM = datetime(2027, 1, 4, 18, 0)     # Los Angeles time
SATURDAY = datetime(2027, 1, 9, 18, 0)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Everything agrees that it is Monday morning unless a test moves the time."""
    now = {"value": MONDAY_10AM}
    for module in (seq, automation, outreach_events, outreach_automation):
        monkeypatch.setattr(module, "utcnow", lambda: now["value"])
    return now


@pytest.fixture(autouse=True)
def owner_mail(monkeypatch):
    sent = []

    async def fake_send(to, subject, html, settings, **kwargs):
        sent.append({"to": to, "subject": subject, "html": html, **kwargs})
        return True

    monkeypatch.setattr(outreach_events, "send_transactional_email", fake_send)
    object.__setattr__(seq.get_settings(), "OWNER_NOTIFY_EMAIL", "owner@example.com")
    return sent


def _business(index, category="property_manager", **overrides):
    domain = f"biz{index}.example"
    return {"id": f"b{index}", "business_name": f"Business {index}", "business_category": category,
            "phone": "(310) 555-0100", "website": f"https://{domain}", "fit_score": 50,
            "contact_email": None, "found_emails": [], "outreach_status": "not_contacted",
            "emails_sent": 0, "sequence_status": "none", "sequence_step": 0,
            "public_token": f"tok_{index:016d}", **overrides}


def _website(db, clock, missing=(), broken=(), source="homepage"):
    """A stand-in for reading websites: finds manager@<domain> unless told otherwise."""
    read = []

    async def enrich(prospect_id):
        read.append(prospect_id)
        if prospect_id in broken:
            raise TimeoutError
        prospect = await db.prospects.find_one({"id": prospect_id})
        domain = prospect["website"].split("//")[1]
        found = [] if prospect_id in missing else [
            {"email": f"facilities@{domain}", "source": source, "confidence": 90}]
        update = {"found_emails": found, "email_domain": domain, "mx_valid": True,
                  "enriched_at": clock["value"].isoformat()}
        if found and not prospect["contact_email"] and source != "pattern guess":
            update["contact_email"] = found[0]["email"]
        await db.prospects.update_one({"id": prospect_id}, {"$set": update})
        return {}

    enrich.read = read
    return enrich


async def _started_ids(db):
    return [p["id"] for p in db.prospects.documents if p.get("outreach_started_at")]


# ── The run ───────────────────────────────────────────────────────────

async def test_a_day_starts_ten_businesses_in_priority_order(db, sending, clock, owner_mail):
    for index in range(4):
        await db.prospects.insert_one(_business(index, "laundromat", fit_score=99))
    for index in range(4, 9):
        await db.prospects.insert_one(_business(index, "hotel", fit_score=index))
    for index in range(9, 13):
        await db.prospects.insert_one(_business(index, "property_manager"))
    await db.prospects.insert_one(_business(13, "restaurant", fit_score=100))
    enrich = _website(db, clock)

    summary = await automation.run_tick(enrich, MONDAY_10AM)
    assert summary["started"] == 10 and summary["message"] == "Done for today."
    started = await _started_ids(db)
    assert {"b9", "b10", "b11", "b12", "b4", "b5", "b6", "b7", "b8"} < set(started)
    assert sum(1 for p in db.prospects.documents
               if p["id"] in started and p["business_category"] == "laundromat") == 1
    assert next(iter(sending.campaigns.values()))["status"] == 1      # running at Instantly

    assert len(owner_mail) == 1 and owner_mail[0]["subject"].startswith("Outreach today: 10 started")
    again = await automation.run_tick(enrich, MONDAY_10AM + timedelta(minutes=15))
    assert again["started"] == 0 and len(sending.leads) == 10 and len(owner_mail) == 1


async def test_the_public_log_never_names_anybody(db, sending, clock):
    await db.prospects.insert_one(_business(1))
    summary = await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert set(summary) == {"checked", "started", "removed", "message"}
    sending.fail["GET /campaigns/" + (await get_state())["campaign_id"]] = InstantlyError(
        "Instantly refused the request: person@biz1.example", 400)
    summary = await automation.run_tick(_website(db, clock), MONDAY_10AM + timedelta(days=1))
    assert "@" not in str(summary) and "person@" in (await get_state())["last_error"]


@pytest.mark.parametrize("moment", [SATURDAY, datetime(2027, 1, 4, 13, 0), datetime(2027, 1, 5, 1, 0)])
async def test_nothing_starts_outside_working_hours(db, sending, clock, moment):
    clock["value"] = moment
    await db.prospects.insert_one(_business(1))
    assert (await automation.run_tick(_website(db, clock), moment))["started"] == 0
    assert sending.leads == {}


async def test_switched_off_means_nothing_starts_and_follow_ups_pause(db, sending, clock):
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    campaign = next(iter(sending.campaigns.values()))
    assert campaign["status"] == 1
    await automation.change_switch(False, MONDAY_10AM)
    assert campaign["status"] == 2
    await db.prospects.insert_one(_business(2))
    await automation.run_tick(_website(db, clock), MONDAY_10AM + timedelta(days=1))
    assert await _started_ids(db) == ["b1"] and campaign["status"] == 2


async def test_switching_off_still_gets_through_when_something_else_fails(db, sending, clock):
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    campaign = next(iter(sending.campaigns.values()))
    await update_state(enabled=False)
    sending.fail["POST /leads/list"] = InstantlyError("nope", 400)
    await automation.run_tick(_website(db, clock), MONDAY_10AM + timedelta(hours=2))
    assert campaign["status"] == 2


async def test_two_runs_at_once_do_the_work_once(db, sending, clock):
    await db.prospects.insert_one(_business(1))
    inner = []
    website = _website(db, clock)

    async def enrich(prospect_id):
        inner.append(await automation.run_tick(website, MONDAY_10AM))
        return await website(prospect_id)

    assert (await automation.run_tick(enrich, MONDAY_10AM))["started"] == 1
    assert inner[0]["message"] == "Another run is still working." and len(sending.leads) == 1
    assert (await get_state())["lock_until"] == ""


async def test_a_run_that_runs_out_of_time_is_carried_on(db, sending, clock, monkeypatch, owner_mail):
    for index in range(4):
        await db.prospects.insert_one(_business(index))
    monkeypatch.setattr(automation, "TICK_SECONDS", -1)
    first = await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert first["started"] == 0 and first["message"] == "More to do." and owner_mail == []
    monkeypatch.setattr(automation, "TICK_SECONDS", 70)
    later = await automation.run_tick(_website(db, clock), MONDAY_10AM + timedelta(minutes=15))
    assert later["started"] == 4 and len(owner_mail) == 1


# ── Which contact ─────────────────────────────────────────────────────

async def test_unsafe_contacts_go_to_the_call_list(db, sending, clock):
    await db.prospects.insert_one(_business(1))
    await db.prospects.insert_one(_business(2))
    await db.prospects.insert_one(_business(3, phone=None))
    website = _website(db, clock, missing={"b1", "b3"}, broken={"b2"})
    await automation.run_tick(website, MONDAY_10AM)
    assert [row["id"] for row in await automation.call_list(MONDAY_10AM)] == ["b1"]
    # A website that does not load gets one more try, on the next day.
    clock["value"] = MONDAY_10AM + timedelta(days=1)
    await automation.run_tick(website, clock["value"])
    assert sending.leads == {} and website.read.count("b2") == 2
    calls = {row["id"]: row["reason"] for row in await automation.call_list(MONDAY_10AM)}
    assert calls == {"b1": "No email on their website", "b2": "Their website could not be read"}


async def test_a_guessed_address_is_never_started(db, sending, clock):
    await db.prospects.insert_one(_business(1, contact_email="facilities@biz1.example"))
    await automation.run_tick(_website(db, clock, source="pattern guess"), MONDAY_10AM)
    assert sending.leads == {}
    assert (await db.prospects.find_one({"id": "b1"}))["auto_skip_reason"] == (
        "Only an unconfirmed email was found")


async def test_a_directory_address_gives_way_to_a_better_one_but_a_typed_one_stays(
        db, sending, clock):
    listing = [{"email": "info@biz1.example", "source": "overture listing", "confidence": 70}]
    await db.prospects.insert_one(_business(1, contact_email="info@biz1.example", found_emails=listing))
    await db.prospects.insert_one(_business(
        2, contact_email="typed@biz2.example", contact_email_confirmed=True))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert {lead["email"] for lead in sending.leads.values()} == {
        "facilities@biz1.example", "typed@biz2.example"}


async def test_one_company_with_many_offices_is_written_to_once(db, sending, clock):
    for index in (1, 2, 3):
        await db.prospects.insert_one(_business(index, website="https://bigco.example"))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert len(sending.leads) == 1
    assert await automation.call_list(MONDAY_10AM) == []      # they already have our email


async def test_a_recently_read_website_is_not_read_again(db, sending, clock):
    await db.prospects.insert_one(_business(
        1, contact_email="facilities@biz1.example", email_domain="biz1.example",
        found_emails=[{"email": "facilities@biz1.example", "source": "homepage"}],
        enriched_at=(MONDAY_10AM - timedelta(days=2)).isoformat()))
    enrich = _website(db, clock)
    assert (await automation.run_tick(enrich, MONDAY_10AM))["started"] == 1
    assert enrich.read == []


# ── Instantly problems ────────────────────────────────────────────────

async def test_an_account_problem_ends_the_run_and_keeps_the_business(db, sending, clock):
    sending.fail["POST /leads"] = InstantlyError("plan lapsed", 402)
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    stored = await db.prospects.find_one({"id": "b1"})
    assert stored["sequence_status"] == "none" and not stored.get("auto_checked_at")
    assert (await get_state())["last_error"] == "plan lapsed"
    sending.fail.clear()
    assert (await automation.run_tick(
        _website(db, clock), MONDAY_10AM + timedelta(minutes=15)))["started"] == 1
    assert (await get_state())["last_error"] is None


async def test_one_refused_address_does_not_stop_the_rest(db, sending, clock, monkeypatch):
    await db.prospects.insert_one(_business(1, fit_score=90))
    await db.prospects.insert_one(_business(2))
    real = sending._leads

    def picky(method, identifier, action, json):
        if method == "POST" and json.get("email") == "facilities@biz1.example":
            raise InstantlyError("invalid", 422)
        return real(method, identifier, action, json)

    sending._leads = picky
    assert (await automation.run_tick(_website(db, clock), MONDAY_10AM))["started"] == 1
    assert (await db.prospects.find_one({"id": "b1"}))["auto_skip_reason"]


async def test_a_webhook_instantly_switched_off_is_switched_on_again(db, sending, clock):
    webhook = next(iter(sending.webhooks.values()))
    webhook["status"] = -1
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert webhook["status"] == 1


@pytest.mark.parametrize("status", [-1, -2, -99])
async def test_instantly_stopping_the_campaign_pulls_our_brake(db, sending, clock, owner_mail, status):
    next(iter(sending.campaigns.values()))["status"] = status
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert (await get_state())["paused_reason"]
    assert any(mail["subject"] == "Outreach paused" for mail in owner_mail)


async def test_losing_every_mailbox_pulls_the_brake(db, sending, clock):
    sending.mailboxes = [{"email": "lou@pac-mail1.example", "status": -1}]
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert "mailbox" in (await get_state())["paused_reason"] and sending.leads == {}


# ── Brakes ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("contacted,bounced,opted_out,stops", [
    (0, 0, 0, False), (10, 2, 0, False), (10, 3, 0, True), (100, 3, 0, False),
    (100, 4, 0, True), (20, 0, 3, False), (50, 0, 4, True), (200, 0, 4, False),
])
def test_when_the_brake_trips(contacted, bounced, opted_out, stops):
    reason = automation.brake_reason(
        {"contacted": contacted, "bounced": bounced, "opted_out": opted_out})
    assert bool(reason) is stops


async def test_bounces_stop_everything_until_a_person_resumes(db, sending, clock, owner_mail):
    recent = (MONDAY_10AM - timedelta(days=1)).isoformat()
    for index in range(10, 20):
        await db.prospects.insert_one(_business(
            index, outreach_status="email_sent", last_contacted_at=recent,
            bounced_at=recent if index < 13 else None, instantly_campaign_id="x"))
    await db.prospects.insert_one(_business(1))
    await update_state(ramp_days=12)
    campaign = next(iter(sending.campaigns.values()))
    campaign["status"] = 1

    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert "bounced" in (await get_state())["paused_reason"] and sending.leads == {}
    assert campaign["status"] == 2
    await automation.run_tick(_website(db, clock), MONDAY_10AM + timedelta(minutes=15))
    assert [m["subject"] for m in owner_mail] == ["Outreach paused"]     # told once

    await automation.resume(MONDAY_10AM)
    state = await get_state()
    assert state["paused_reason"] is None and state["ramp_days"] == 0
    assert (await automation.run_tick(
        _website(db, clock), MONDAY_10AM + timedelta(minutes=30)))["started"] == 1


# ── Ramp-up ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("ramp_days,mailboxes,cap,expected", [
    (0, 5, 30, 10), (4, 5, 30, 10), (5, 5, 30, 15), (15, 5, 30, 24),    # 120 emails a day / 5
    (0, 1, 30, 6), (0, 0, 30, 0), (50, 5, 8, 8), (0, 5, 0, 0),
])
def test_the_daily_allowance_grows_slowly_within_every_limit(ramp_days, mailboxes, cap, expected):
    state = {"ramp_days": ramp_days, "mailboxes": ["m"] * mailboxes, "daily_cap": cap}
    assert daily_allowance(state, automatic=True)[0] == expected


def test_a_cap_of_zero_still_allows_starting_by_hand():
    state = {"ramp_days": 0, "mailboxes": ["m"] * 5, "daily_cap": 0}
    assert daily_allowance(state, automatic=False)[0] == 10


async def test_only_days_that_started_someone_count_towards_the_ramp(db, sending, clock):
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert (await get_state())["ramp_days"] == 0
    clock["value"] = MONDAY_10AM + timedelta(days=1)
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), clock["value"])
    assert (await get_state())["ramp_days"] == 1


# ── Call list ─────────────────────────────────────────────────────────

async def test_the_call_list_is_ranked_and_rests_people_for_a_week(db, clock):
    bare = {"website": None}
    await db.prospects.insert_one(_business(1, "laundromat", fit_score=99, **bare))
    await db.prospects.insert_one(_business(2, "property_manager", fit_score=10, **bare))
    await db.prospects.insert_one(_business(3, "property_manager", fit_score=20, **bare))
    await db.prospects.insert_one(_business(4, "hoa", phone=None, **bare))
    await db.prospects.insert_one(_business(5, "hoa", outreach_status="not_interested", **bare))
    await db.prospects.insert_one(_business(6, "hoa", contact_email="a@b.example", **bare))
    await db.prospects.insert_one(_business(7, "hoa"))     # website not read yet
    await db.prospects.insert_one(_business(
        8, "hoa", last_called_at=(MONDAY_10AM - timedelta(days=2)).isoformat(), **bare))
    await db.prospects.insert_one(_business(
        9, "hoa", last_called_at=(MONDAY_10AM - timedelta(days=9)).isoformat(), **bare))
    assert [row["id"] for row in await automation.call_list(MONDAY_10AM)] == ["b3", "b2", "b9", "b1"]


# ── Subject lines ─────────────────────────────────────────────────────

def test_every_version_gets_a_fair_trial_first():
    assert subject_testing.choose([(20, 9), (3, 0), (20, 0)]) == 1


def test_a_winning_subject_gets_most_sends_and_a_weak_one_fades():
    rng = random.Random(7)
    picks = [subject_testing.choose([(100, 15), (100, 1), (100, 5)], rng) for _ in range(500)]
    assert picks.count(0) > 450 and picks.count(1) < 5


async def test_the_chosen_subject_is_the_one_sent_and_counted(db, prospect, sending, clock):
    first, *others = opening_template_ids(prospect)
    stats = {first: {"sent": 0, "replied": 0}, **{k: {"sent": 50, "replied": 20} for k in others}}
    await db.prospects.insert_one(prospect)
    assert await seq.start_sequence(prospect, opening_stats=stats) is None
    record = await db.outreach.find_one({"step": 0})
    assert record["template_id"] == first
    assert compose_step(await db.prospects.find_one({"id": "p1"}), 0)["subject"] == record["subject"]
    assert await subject_testing.opening_results() == {}       # planned is not sent
    await seq.mark_step_sent(prospect, 0)
    await db.prospects.update_one({"id": "p1"}, {"$set": {"outreach_status": "interested"}})
    assert (await subject_testing.opening_results())[first] == {
        "sent": 1, "opened": 0, "replied": 1, "booked": 0}


# ── Setting it up from the admin ──────────────────────────────────────

@pytest.fixture
async def admin(db):
    user = {"email": "lou@example.com", "role": "admin", "is_active": True}
    application = FastAPI()
    application.include_router(outreach_automation.router, prefix="/api")
    application.include_router(outreach.router, prefix="/api")
    application.dependency_overrides[get_current_user] = lambda: user
    async with AsyncClient(transport=ASGITransport(app=application),
                           base_url="http://test/api/lead-scanner/outreach") as client:
        client.user = user
        yield client


async def test_setup_from_nothing_to_switched_on(admin, db, instantly_api):
    view = (await admin.get("/automation")).json()
    assert view["enabled"] is False and view["connected"] is False
    refused = await admin.patch("/automation", json={"enabled": True})
    assert refused.status_code == 409 and "Connect" in refused.json()["detail"]

    for _ in range(2):       # pressing Connect twice must not make a second campaign
        assert (await admin.post("/automation/connect")).json()["connected"] is True
    assert len(instantly_api.campaigns) == 1 and len(instantly_api.webhooks) == 1
    webhook = next(iter(instantly_api.webhooks.values()))
    assert webhook["target_hook_url"].endswith("/api/webhooks/instantly")
    assert (await admin.patch("/automation", json={"enabled": True})).status_code == 409
    assert (await admin.patch("/automation", json={"test_confirmed": True})).status_code == 409

    assert (await admin.post("/automation/test")).json()["test_sent_to"] == "owner@example.com"
    lead = next(iter(instantly_api.leads.values()))
    assert lead["email"] == "owner@example.com" and "PO Box 3842" in lead["payload"]["pacBody1"]
    main, test = instantly_api.campaigns.values()
    assert test["status"] == 1 and main["status"] == 0

    view = (await admin.patch("/automation", json={
        "test_confirmed": True, "enabled": True, "daily_cap": 12})).json()
    assert view["enabled"] and view["daily_cap"] == 12 and view["blocked_reason"] is None
    assert test["status"] == 2


async def test_the_panel_admits_when_instantly_may_still_be_sending(admin, db, sending, clock):
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    campaign_id = (await get_state())["campaign_id"]
    sending.fail[f"GET /campaigns/{campaign_id}"] = InstantlyError("down")
    view = (await admin.patch("/automation", json={"enabled": False})).json()
    assert view["enabled"] is False and view["still_sending"] is True
    assert sending.campaigns[campaign_id]["status"] == 1
    sending.fail.clear()
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    view = (await admin.get("/automation")).json()
    assert view["still_sending"] is False and sending.campaigns[campaign_id]["status"] == 2


async def test_a_new_cap_replaces_the_old_note(admin, db, sending, clock):
    await admin.patch("/automation", json={"daily_cap": 0})
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    today = (await admin.get("/automation")).json()["today"]
    assert today["note"] == "No businesses are added automatically (set by your daily cap)."
    assert (await admin.patch("/automation", json={"daily_cap": 5})).json()["today"]["note"] is None


async def test_getting_an_email_by_phone_ends_the_calls(db, clock):
    row = _business(1, website=None, call_candidate=True)
    await db.prospects.insert_one(row)
    assert len(await automation.call_list(MONDAY_10AM)) == 1
    for change in ({"contact_email": "a@biz1.example", "contact_email_confirmed": True},
                   {"contact_email_confirmed": False, "sequence_status": "active"}):
        await db.prospects.update_one({"id": "b1"}, {"$set": change})
        assert await automation.call_list(MONDAY_10AM) == []


async def test_a_scheduler_that_went_quiet_is_reported(admin, db, sending, clock):
    view = (await admin.get("/automation")).json()
    assert view["scheduler_ready"] is False and view["scheduler_silent"] is True
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    view = (await admin.get("/automation")).json()
    assert view["scheduler_ready"] is True and view["scheduler_silent"] is False
    clock["value"] = MONDAY_10AM + timedelta(hours=7)
    assert (await admin.get("/automation")).json()["scheduler_silent"] is True


async def test_the_main_domain_is_never_used_for_cold_email(admin, db, instantly_api):
    instantly_api.mailboxes = [{"email": "lou@pureaircalifornia.com", "status": 1}]
    response = await admin.post("/automation/connect")
    assert response.status_code == 409 and "main domain" in response.json()["detail"]
    instantly_api.mailboxes.append({"email": "lou@pac-mail.example", "status": 1})
    assert (await admin.post("/automation/connect")).json()["mailboxes"] == ["lou@pac-mail.example"]


async def test_connect_rebuilds_a_campaign_deleted_in_instantly(admin, db, sending):
    sending.campaigns.clear()
    assert (await admin.post("/automation/connect")).json()["connected"] is True
    assert (await get_state())["campaign_id"] in sending.campaigns


async def test_instantly_errors_are_explained_not_crashed(admin, db, instantly_api):
    instantly_api.fail["GET /accounts"] = InstantlyError("Your plan has lapsed.", 402)
    response = await admin.post("/automation/connect")
    assert response.status_code == 502 and response.json()["detail"] == "Your plan has lapsed."


async def test_only_managers_can_change_the_switch(admin, db, sending):
    admin.user["role"] = "technician"
    for method, path, body in [("patch", "/automation", {"enabled": False}),
                               ("post", "/automation/connect", None),
                               ("post", "/automation/test", None),
                               ("post", "/automation/resume", None)]:
        response = await getattr(admin, method)(path, **({"json": body} if body else {}))
        assert response.status_code == 403, path


@pytest.mark.parametrize("cap", [-1, 51, "many"])
async def test_the_cap_is_bounded(admin, db, sending, cap):
    assert (await admin.patch("/automation", json={"daily_cap": cap})).status_code == 422


async def test_marking_a_call_takes_it_off_the_list(admin, db):
    await db.prospects.insert_one(_business(1, website=None))
    assert len((await admin.get("/call-list")).json()) == 1
    assert (await admin.post("/call-list/b1/called")).status_code == 200
    assert (await admin.get("/call-list")).json() == []
    assert (await admin.post("/call-list/nope/called")).status_code == 404


# ── Found in review ───────────────────────────────────────────────────

async def test_an_old_guess_is_not_trusted_after_their_website_was_read(db, sending, clock):
    await db.prospects.insert_one(_business(
        1, contact_email="info@biz1.example", found_emails=["info@biz1.example"]))
    await automation.run_tick(_website(db, clock, missing={"b1"}), MONDAY_10AM)
    assert sending.leads == {}


async def test_an_opted_out_business_is_not_put_on_the_call_list(db, sending, clock):
    await seq.suppress("facilities@biz1.example", "unsubscribed")
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert sending.leads == {} and await automation.call_list(MONDAY_10AM) == []


@pytest.mark.parametrize("broken", ["GET /webhooks/", "POST /leads/list"])
async def test_the_brake_works_while_instantly_is_failing(db, sending, clock, broken):
    state = await get_state()
    for index in range(3):
        await db.prospects.insert_one(_business(
            index, outreach_status="bounced", bounced_at=MONDAY_10AM.isoformat(),
            last_contacted_at=MONDAY_10AM.isoformat(), instantly_campaign_id=state["campaign_id"]))
    await db.prospects.insert_one(_business(9))
    campaign = sending.campaigns[state["campaign_id"]]
    campaign["status"] = 1
    path = broken + (state["webhook_id"] if broken.endswith("/") else "")
    sending.fail[path] = InstantlyError("bad request", 400)
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert (await get_state())["paused_reason"] and campaign["status"] == 2
    assert sending.leads == {}


async def test_nobody_new_is_started_while_replies_cannot_be_read(db, sending, clock, owner_mail):
    await db.prospects.insert_one(_business(1))
    sending.fail["POST /leads/list"] = InstantlyError("bad request", 400)
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert sending.leads == {} and (await get_state())["last_error"] == "bad request"
    # The owner hears about it at the end of the day, once.
    evening = MONDAY_10AM + timedelta(hours=7)
    for minutes in (0, 15):
        clock["value"] = evening + timedelta(minutes=minutes)
        await automation.run_tick(_website(db, clock), clock["value"])
    assert len(owner_mail) == 1 and "bad request" in owner_mail[0]["html"]


async def test_a_deleted_webhook_is_made_again(db, sending, clock):
    sending.webhooks.clear()
    await db.prospects.insert_one(_business(1))
    assert (await automation.run_tick(_website(db, clock), MONDAY_10AM))["started"] == 1
    assert (await get_state())["webhook_id"] in sending.webhooks


async def test_a_crash_still_switches_off_and_unlocks(db, sending, clock, monkeypatch):
    await db.prospects.insert_one(_business(1))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    campaign = next(iter(sending.campaigns.values()))
    await update_state(enabled=False)

    async def explode(*args):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(automation, "_tick", explode)
    with pytest.raises(RuntimeError):
        await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert campaign["status"] == 2 and (await get_state())["lock_until"] == ""


async def test_an_overtaken_run_does_not_release_the_next_ones_lock(db):
    first = await automation.take_lock(MONDAY_10AM, MONDAY_10AM + timedelta(minutes=10))
    later = MONDAY_10AM + timedelta(minutes=11)
    second = await automation.take_lock(later, later + timedelta(minutes=10))
    await automation.release_lock(first)
    assert second and await automation.take_lock(later, later) is None


async def test_switching_off_halfway_stops_the_run(db, sending, clock):
    for index in range(3):
        await db.prospects.insert_one(_business(index))
    real = sending._leads

    def off_after_the_first(method, identifier, action, json):
        answer = real(method, identifier, action, json)
        if method == "POST" and identifier is None:
            db.outreach_state.documents[0]["enabled"] = False
        return answer

    sending._leads = off_after_the_first
    assert (await automation.run_tick(_website(db, clock), MONDAY_10AM))["started"] == 1
    sending._leads = real
    await automation.change_switch(True, MONDAY_10AM)
    assert (await automation.run_tick(_website(db, clock), MONDAY_10AM))["started"] == 2


async def test_a_company_the_old_system_wrote_to_is_left_alone(db, sending, clock):
    await db.prospects.insert_one(_business(
        1, emails_sent=2, outreach_status="email_sent", email_domain="biz2.example"))
    await db.prospects.insert_one(_business(2))
    await automation.run_tick(_website(db, clock), MONDAY_10AM)
    assert sending.leads == {}


async def test_a_published_address_beats_one_nobody_can_trace(db):
    row = _business(1, contact_email="jsmith@biz1.example", email_domain="biz1.example",
                    found_emails=[{"email": "info@biz1.example", "source": "homepage",
                                   "confidence": 90}])
    await db.prospects.insert_one(row)
    assert (await automation._pick_contact(dict(row)))["contact_email"] == "info@biz1.example"
