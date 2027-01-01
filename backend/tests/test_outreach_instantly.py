"""
Cold outreach through Instantly: who may be started, what is sent, and that
everyone who answers, bounces or opts out is taken out again.
"""
import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.dependencies import get_current_user
from app.routers import lead_scanner, outreach, outreach_automation, outreach_public, webhooks
from app.services import email_outreach, instantly, outreach_events as events
from app.services import outreach_sequence as seq
from app.services.instantly import InstantlyError, WEBHOOK_HEADER
from app.services.outreach_state import get_state, update_state
from tests.conftest import INSTANTLY_SECRET

TOKEN = "tok_abcdefghijklmnop"
SEND = "/api/lead-scanner/outreach/send"
START = "/api/lead-scanner/outreach/sequence/start"


@pytest.fixture
async def client(db):
    application = FastAPI()
    for module in (lead_scanner, outreach, outreach_automation, outreach_public, webhooks):
        application.include_router(module.router, prefix="/api")
    application.dependency_overrides[get_current_user] = lambda: {
        "email": "lou@example.com", "role": "admin"}
    outreach_public._hits.clear()
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as ac:
        yield ac


@pytest.fixture
def owner_mail(monkeypatch):
    sent = []

    async def fake_send(to, subject, html, settings, **kwargs):
        sent.append({"to": to, "subject": subject, "html": html, **kwargs})
        return True

    monkeypatch.setattr(events, "send_transactional_email", fake_send)
    object.__setattr__(seq.get_settings(), "OWNER_NOTIFY_EMAIL", "owner@example.com")
    return sent


async def _stored(db):
    return await db.prospects.find_one({"id": "p1"})


async def _started(db, prospect, **overrides):
    await db.prospects.insert_one({**prospect, **overrides})
    assert await seq.start_sequence(await _stored(db)) is None
    return await _stored(db)


async def _event(client, event_type, secret=INSTANTLY_SECRET, **data):
    return await client.post(
        "/api/webhooks/instantly", headers={WEBHOOK_HEADER: secret},
        json={"event_type": event_type, "lead_email": "maria@sunsetvillas.example", **data})


# ── Never through Resend ──────────────────────────────────────────────

async def test_cold_email_is_refused_when_only_resend_is_set_up(client, db, prospect, monkeypatch):
    """Resend bans cold email and can close the account that sends our invoices."""
    async def never(*args, **kwargs):
        raise AssertionError("cold email reached the customer mail provider")

    monkeypatch.setattr(email_outreach, "_send_resend", never)
    monkeypatch.setattr(email_outreach, "_send_sendgrid", never)
    object.__setattr__(seq.get_settings(), "RESEND_API_KEY", "re_test")
    await db.prospects.insert_one(prospect)
    response = await client.post(SEND, json={
        "prospect_id": "p1", "to_email": prospect["contact_email"], "subject": "Hi", "body": "B"})
    assert response.status_code == 409 and "Instantly" in response.json()["detail"]
    body = (await client.post(START, json={"prospect_ids": ["p1"]})).json()
    assert body["queued"] == [] and "Instantly" in body["skipped"][0]["reason"]
    assert (await _stored(db))["sequence_status"] == "none" and db.outreach.documents == []


# ── Starting ──────────────────────────────────────────────────────────

async def test_starting_hands_over_four_finished_emails(db, prospect, sending):
    stored = await _started(db, prospect)
    lead = next(iter(sending.leads.values()))
    variables = lead["payload"]
    assert lead["email"] == prospect["contact_email"]
    assert variables["pacProspectId"] == "p1" and stored["instantly_lead_id"] == lead["id"]
    for step in range(1, 5):
        body = variables[f"pacBody{step}"]
        assert variables[f"pacSubject{step}"] and "<br/>" in body
        assert "PO Box 3842, Valley Village, CA 91617" in body      # required by law
        assert f"/unsubscribe/?t={TOKEN}" in body
    assert stored["sequence_status"] == "active" and stored["outreach_status"] == "not_contacted"
    assert [r["status"] for r in db.outreach.documents] == ["scheduled"] * 4
    campaign = next(iter(sending.campaigns.values()))
    steps = campaign["sequences"][0]["steps"]
    assert [s["variants"][0]["body"] for s in steps] == [
        "{{pacBody1}}", "{{pacBody2}}", "{{pacBody3}}", "{{pacBody4}}"]
    assert [s["delay"] for s in steps][:3] == [3, 4, 7]


async def test_a_business_name_cannot_inject_markup_or_template_code(db, prospect, sending):
    await _started(db, prospect, business_name="<b>Evil</b> {{RANDOM|a|b}} Condos",
                   personal_note="I saw {{{{firstName}}}} & <script>x</script> today.")
    for value in next(iter(sending.leads.values()))["payload"].values():
        assert "{{" not in value and "}}" not in value and "<script>" not in value
    assert "&lt;script&gt;" in next(iter(sending.leads.values()))["payload"]["pacBody1"]


async def test_an_edited_first_email_is_sent_as_written(client, db, prospect, sending):
    await db.prospects.insert_one(prospect)
    response = await client.post(SEND, json={
        "prospect_id": "p1", "to_email": prospect["contact_email"],
        "subject": "My own subject", "body": "My own words"})
    assert response.status_code == 200
    variables = next(iter(sending.leads.values()))["payload"]
    assert variables["pacSubject1"] == "My own subject"
    assert variables["pacBody1"].startswith("My own words<br/>") and "PO Box 3842" in variables["pacBody1"]
    # A hand-written subject says nothing about how well our own versions do.
    assert (await db.outreach.find_one({"step": 0}))["template_id"] is None


async def test_a_double_click_starts_a_business_once(db, prospect, sending):
    await db.prospects.insert_one(prospect)
    copy = await _stored(db)
    answers = await asyncio.gather(seq.start_sequence(copy), seq.start_sequence(copy))
    assert sorted(a is None for a in answers) == [False, True]
    assert len(sending.leads) == 1 and len(db.outreach.documents) == 4


@pytest.mark.parametrize("change,expected", [
    ({"contact_email": None}, "No contact email"),
    ({"outreach_status": "unsubscribed"}, "not be emailed again"),
    ({"outreach_status": "bounced"}, "not be emailed again"),
    ({"outreach_status": "replied"}, "Already replied"),
    ({"outreach_status": "meeting_scheduled"}, "Already replied or booked"),
    ({"emails_sent": 1, "sequence_status": "paused"}, "already received the first email"),
    ({"found_emails": [{"email": "maria@sunsetvillas.example", "source": "pattern guess"}]}, "guess"),
])
async def test_unsafe_businesses_are_never_started(db, prospect, sending, change, expected):
    await db.prospects.insert_one({**prospect, **change})
    assert expected in await seq.start_sequence(await _stored(db))
    assert sending.leads == {}


async def test_an_address_listed_for_two_buildings_is_written_to_once(db, prospect, sending):
    await _started(db, prospect)
    await db.prospects.insert_one({**prospect, "id": "p2", "public_token": "tok_2222222222222222"})
    second = await db.prospects.find_one({"id": "p2"})
    assert "another listing" in await seq.start_sequence(second)


@pytest.mark.parametrize("change,expected", [
    ({"enabled": False}, "switched off"),
    ({"paused_reason": "Too many bounces."}, "paused"),
    ({"test_confirmed_at": None}, "test email"),
    ({"campaign_id": None}, "not set up"),
])
async def test_nothing_starts_until_everything_is_ready(db, prospect, sending, change, expected):
    await update_state(**change)
    await db.prospects.insert_one(prospect)
    assert expected in await seq.start_sequence(await _stored(db))
    assert sending.leads == {}


async def test_manual_starts_also_stop_at_the_daily_limit(client, db, prospect, sending):
    for index in range(14):
        await db.prospects.insert_one({
            **prospect, "id": f"p{index}", "contact_email": f"person@biz{index}.example",
            "contact_email_confirmed": True, "public_token": f"tok_{index:016d}"})
    body = (await client.post(START, json={
        "prospect_ids": [f"p{i}" for i in range(14)]})).json()
    assert len(body["queued"]) == 10 and len(body["skipped"]) == 4
    assert "Today's limit of 10" in body["skipped"][0]["reason"]


async def test_a_refused_contact_goes_back_to_how_it_was(db, prospect, sending):
    sending.fail["POST /leads"] = InstantlyError("bad address", 400)
    await db.prospects.insert_one(prospect)
    with pytest.raises(InstantlyError):
        await seq.start_sequence(await _stored(db))
    stored = await _stored(db)
    assert stored["sequence_status"] == "none" and stored["outreach_start_day"] is None
    sending.fail.clear()
    assert await seq.start_sequence(stored) is None


async def test_a_lost_answer_is_looked_up_instead_of_sent_again(db, prospect, sending):
    sending.lose_answer = True
    await db.prospects.insert_one(prospect)
    with pytest.raises(InstantlyError):
        await seq.start_sequence(await _stored(db))
    sending.lose_answer = False
    assert "Already in the sequence" in await seq.start_sequence(await _stored(db))
    assert await seq.settle_uncertain_starts(seq.utcnow()) == 0          # too soon to tell
    assert await seq.settle_uncertain_starts(seq.utcnow() + timedelta(hours=1)) == 1
    stored = await _stored(db)
    assert stored["instantly_lead_id"] in sending.leads and stored["sequence_status"] == "active"
    assert len(sending.leads) == 1


async def test_a_record_queued_by_the_old_system_is_released(db, prospect, sending):
    await db.prospects.insert_one({**prospect, "sequence_status": "active"})
    await seq.settle_uncertain_starts(seq.utcnow())
    assert (await _stored(db))["sequence_status"] == "none"


# ── Webhook ───────────────────────────────────────────────────────────

async def test_webhook_needs_our_secret(client, db, prospect, sending):
    await _started(db, prospect)
    for secret in ("", "wrong", b"\xc3\xa9"):
        assert (await _event(client, "email_bounced", secret=secret)).status_code == 401
    object.__setattr__(webhooks.get_settings(), "INSTANTLY_WEBHOOK_SECRET", "short")
    assert (await _event(client, "email_bounced", secret="short")).status_code == 503
    assert (await _stored(db))["outreach_status"] == "not_contacted"


async def test_webhook_data_cannot_become_a_query(client, db, prospect, sending):
    await _started(db, prospect)
    for data in ({"lead_email": {"$ne": None}}, {"lead_email": None, "pacProspectId": {"$ne": ""}}):
        response = await _event(client, "email_bounced", **data)
        assert response.status_code == 200 and response.json() == {"status": "ignored"}
    assert (await _event(client, {"$ne": 1})).json() == {"status": "ignored"}
    assert (await _stored(db))["outreach_status"] == "not_contacted"


async def test_each_sent_email_is_recorded_once(client, db, prospect, sending):
    await _started(db, prospect)
    for _ in range(2):      # Instantly may deliver an event twice
        await _event(client, "email_sent", step=1)
    stored = await _stored(db)
    assert stored["emails_sent"] == 1 and stored["sequence_step"] == 1
    assert stored["outreach_status"] == "email_sent" and stored["next_touch_at"]
    assert await seq.emails_sent_last_24h() == 1
    for step in (2, 3, 4):
        await _event(client, "email_sent", step=step)
    stored = await _stored(db)
    assert stored["emails_sent"] == 4 and stored["sequence_status"] == "completed"
    assert stored["next_touch_at"] is None
    for step in (None, "x", 0, 9):
        assert (await _event(client, "email_sent", step=step)).status_code == 200
    assert (await _stored(db))["emails_sent"] == 4


async def test_a_reply_stops_everything_and_tells_the_owner(client, db, prospect, sending, owner_mail):
    await _started(db, prospect)
    await _event(client, "email_sent", step=1)
    reply = ("Sure, can you come by Tuesday? <b>Maria</b>\n\nOn Mon, Jan 4, 2027 at 9:00 AM Lou "
             "<lou@x.example> wrote:\n> To stop these emails, unsubscribe here")
    for _ in range(2):
        await _event(client, "reply_received", reply_text=reply)
    stored = await _stored(db)
    assert stored["outreach_status"] == "replied" and stored["sequence_status"] == "stopped"
    assert stored["replied_at"] and not await seq.is_suppressed(prospect["contact_email"])
    assert {r["status"] for r in db.outreach.documents} == {"sent", "cancelled"}
    assert len(owner_mail) == 1 and owner_mail[0]["to"] == "owner@example.com"
    assert "come by Tuesday" in owner_mail[0]["html"] and "<b>Maria" not in owner_mail[0]["html"]
    # Instantly stopped by itself; deleting the contact would lose the conversation.
    assert db.outreach_removals.documents == []


@pytest.mark.parametrize("reply,stop", [
    ("Please remove me from your list", True),
    ("STOP", True),
    ("No thanks.", True),
    ("We are not interested at this time", True),
    ("Don't email me again", True),
    ("Don’t contact us", True),
    ("unsubscribe\n\nOn Mon Lou wrote:\n> hi", True),
    ("No", False),                                  # answers "would it be a bad idea?": a yes
    ("No, that wouldn't be a bad idea", False),
    ("Can you remove our old duct work too?", False),
    ("Yes!\n> unsubscribe", False),
    ("Call me\nOn Mon, Jan 4, 2027 at 9:00 AM Lou Example\n<lou@x.example> wrote:\nunsubscribe", False),
    ("", False),
])
def test_reading_an_opt_out_from_a_reply(reply, stop):
    assert events.asks_to_stop(events.own_words(reply)) is stop


async def test_asking_to_stop_in_a_reply_is_honoured_for_good(client, db, prospect, sending, owner_mail):
    await _started(db, prospect)
    await _event(client, "reply_received", reply_text="Please stop emailing me")
    assert (await _stored(db))["outreach_status"] == "not_interested"
    assert await seq.is_suppressed(prospect["contact_email"])
    assert "do-not-contact" in owner_mail[0]["html"]


async def test_a_hard_bounce_suppresses_and_a_full_mailbox_does_not(client, db, prospect, sending):
    await _started(db, prospect)
    await _event(client, "email_bounced", bounce_type="soft")
    assert (await _stored(db))["sequence_status"] == "active"
    await _event(client, "email_bounced", bounce_type="hard")
    stored = await _stored(db)
    assert stored["outreach_status"] == "bounced" and stored["bounced_at"]
    assert await seq.is_suppressed(prospect["contact_email"])


async def test_opting_out_through_instantly_is_recorded(client, db, prospect, sending):
    await _started(db, prospect)
    await _event(client, "lead_unsubscribed")
    assert (await _stored(db))["outreach_status"] == "unsubscribed"
    assert await seq.is_suppressed(prospect["contact_email"])


async def test_an_out_of_office_answer_changes_nothing(client, db, prospect, sending):
    await _started(db, prospect)
    for event in ("auto_reply_received", "lead_out_of_office", "something_new"):
        assert (await _event(client, event)).json() == {"status": "ignored"}
    assert (await _stored(db))["sequence_status"] == "active"


@pytest.mark.parametrize("status", ["interested", "meeting_scheduled", "converted", "unsubscribed"])
async def test_a_late_reply_does_not_erase_a_better_outcome(client, db, prospect, sending, status):
    await _started(db, prospect)
    await db.prospects.update_one({"id": "p1"}, {"$set": {"outreach_status": status}})
    await _event(client, "reply_received", reply_text="Thanks, see you then")
    assert (await _stored(db))["outreach_status"] == status


async def test_missed_webhooks_are_caught_up(db, prospect, sending, owner_mail):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["state"] = "FILTER_VAL_REPLIED"
    campaign_id = (await get_state())["campaign_id"]
    assert (await events.sync_from_instantly(campaign_id))["replied"] == 1
    assert (await _stored(db))["outreach_status"] == "replied"
    assert (await events.sync_from_instantly(campaign_id))["replied"] == 0 and len(owner_mail) == 1


# ── Taking people out again ───────────────────────────────────────────

async def test_unsubscribing_on_our_page_removes_them_from_instantly(client, db, prospect, sending):
    await _started(db, prospect)
    await client.post(f"/api/outreach/unsubscribe/{TOKEN}")
    assert sending.leads == {} and sending.blocked == [prospect["contact_email"]]
    assert db.outreach_removals.documents == []


async def test_a_removal_survives_instantly_being_down(client, db, prospect, sending):
    stored = await _started(db, prospect)
    path = f"DELETE /leads/{stored['instantly_lead_id']}"
    sending.fail[path] = InstantlyError("down")
    await client.post(f"/api/outreach/unsubscribe/{TOKEN}")
    assert len(sending.leads) == 1 and len(db.outreach_removals.documents) == 1
    sending.fail.clear()
    assert (await seq.clean_up_sender())["removed"] == 1
    assert sending.leads == {} and sending.blocked == [prospect["contact_email"]]


@pytest.mark.parametrize("status", ["replied", "interested", "converted", "not_interested"])
async def test_recording_an_outcome_by_hand_stops_instantly(client, db, prospect, sending, status):
    await _started(db, prospect)
    await client.patch("/api/lead-scanner/prospects/p1", json={"outreach_status": status})
    stored = await _stored(db)
    assert sending.leads == {} and stored["outreach_status"] == status
    assert stored["sequence_status"] == "stopped"


async def test_booking_stopping_deleting_and_a_new_address_all_stop_instantly(
        client, db, prospect, sending, monkeypatch):
    async def quiet(_lead):
        return None

    monkeypatch.setattr(outreach_public, "send_lead_notifications", quiet)
    url = "/api/lead-scanner/prospects/p1"
    actions = [
        lambda: client.post("/api/outreach/book", json={
            "token": TOKEN, "name": "Maria Lopez", "phone": "310-555-0142"}),
        lambda: client.post("/api/lead-scanner/outreach/sequence/stop", json={"prospect_ids": ["p1"]}),
        lambda: client.patch(url, json={"contact_email": "new@sunsetvillas.example"}),
        lambda: client.delete(url),
    ]
    for action in actions:
        db.prospects.documents.clear()
        await _started(db, prospect)
        assert len(sending.leads) == 1
        assert (await action()).status_code < 300
        assert sending.leads == {}


async def test_editing_a_note_does_not_stop_the_emails(client, db, prospect, sending):
    await _started(db, prospect)
    await client.patch("/api/lead-scanner/prospects/p1", json={"notes": "call Tuesday"})
    assert len(sending.leads) == 1 and (await _stored(db))["sequence_status"] == "active"


async def test_a_stopped_business_can_start_again_only_once_it_is_out(db, prospect, sending):
    await _started(db, prospect)
    await seq.stop_sequence("p1", sequence_status=seq.SequenceStatus.paused)
    assert "earlier sequence" in await seq.start_sequence(await _stored(db))
    await seq.clean_up_sender()
    assert await seq.start_sequence(await _stored(db)) is None
    # Only the new plan counts when the first email goes out.
    await seq.mark_step_sent(await _stored(db), 0)
    first = [r["status"] for r in db.outreach.documents if r["step"] == 0]
    assert first == ["replaced", "sent"]


async def test_planned_emails_are_not_shown_as_history(client, db, prospect, sending):
    await _started(db, prospect)
    url = "/api/lead-scanner/outreach/history?prospect_id=p1"
    assert (await client.get(url)).json() == []
    await _event(client, "email_sent", step=1)
    assert [r["step"] for r in (await client.get(url)).json()] == [0]


# ── Schedule ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("moment,start,end", [
    (datetime(2027, 1, 4, 18, 0), "09:00", "17:00"),    # winter: Creston is an hour ahead
    (datetime(2027, 7, 5, 18, 0), "08:00", "16:00"),    # summer: the same clock
])
def test_the_window_is_8_to_4_in_los_angeles_all_year(moment, start, end):
    schedule = instantly.schedule_for(moment)["schedules"][0]
    assert schedule["timing"] == {"from": start, "to": end}


def test_no_email_can_go_out_at_the_weekend_however_days_are_numbered():
    on = {int(day) for day, active in instantly.SCHEDULE_DAYS.items() if active}
    sunday_first, monday_first = {0, 6}, {5, 6}
    assert on and not on & (sunday_first | monday_first)


# ── Found in review ───────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["meeting_scheduled", "replied", "unsubscribed", "bounced"])
async def test_an_answer_that_arrives_just_before_the_start_wins(db, prospect, sending, status):
    await db.prospects.insert_one(prospect)
    read_earlier = await _stored(db)
    await seq.stop_sequence("p1", seq.OutreachStatus(status))
    assert await seq.start_sequence(read_earlier)
    assert sending.leads == {} and (await get_state())["slots_used"] == 0


async def test_a_booking_while_instantly_answers_takes_them_out_again(db, prospect, sending):
    await db.prospects.insert_one(prospect)
    real = sending.request

    async def booked_meanwhile(method, path, **kwargs):
        answer = await real(method, path, **kwargs)
        if (method, path) == ("POST", "/leads"):
            await seq.stop_sequence("p1", seq.OutreachStatus.meeting_scheduled)
        return answer

    instantly._request = booked_meanwhile     # put back by the fixture
    assert "stopped" in await seq.start_sequence(await _stored(db))
    assert sending.leads == {} and (await _stored(db))["outreach_status"] == "meeting_scheduled"


async def test_requests_at_the_same_moment_cannot_pass_the_limit(db, prospect, sending, monkeypatch):
    async def slow():
        await asyncio.sleep(0.01)
        return {}

    monkeypatch.setattr(seq, "opening_results", slow)
    object.__setattr__(seq.get_settings(), "OUTREACH_DAILY_LIMIT", 10)       # two starts a day
    for index in range(5):
        await db.prospects.insert_one({
            **prospect, "id": f"p{index}", "contact_email": f"a@biz{index}.example",
            "contact_email_confirmed": True})
    rows = [await db.prospects.find_one({"id": f"p{index}"}) for index in range(5)]
    await asyncio.gather(*(seq.start_sequence(row) for row in rows))
    assert len(sending.leads) == 2


async def test_opting_out_counts_after_the_business_was_deleted(client, db, prospect, sending):
    await _started(db, prospect)
    await _event(client, "email_sent", step=1)
    await client.delete("/api/lead-scanner/prospects/p1")
    await client.post(f"/api/outreach/unsubscribe/{TOKEN}")
    assert await seq.is_suppressed(prospect["contact_email"])
    await db.prospects.insert_one({**prospect, "id": "again"})
    assert "do-not-contact" in await seq.start_sequence(await db.prospects.find_one({"id": "again"}))


@pytest.mark.parametrize("event,data,stopped", [
    ("lead_unsubscribed", {}, True), ("email_bounced", {"bounce_type": "hard"}, True),
    ("email_bounced", {"bounce_type": "soft"}, False),
    ("reply_received", {"reply_text": "stop emailing me"}, True),
    ("reply_received", {"reply_text": "Yes please"}, False), ("email_sent", {"step": 1}, False),
])
async def test_news_about_a_deleted_business(client, db, sending, event, data, stopped):
    await _event(client, event, **data)
    assert await seq.is_suppressed("maria@sunsetvillas.example") is stopped


async def test_a_deleted_business_that_got_an_email_is_not_written_to_again(
        client, db, prospect, sending):
    await _started(db, prospect)
    await _event(client, "email_sent", step=1)
    await client.delete("/api/lead-scanner/prospects/p1")
    await db.prospects.insert_one({**prospect, "id": "again"})
    assert "already emailed" in await seq.start_sequence(await db.prospects.find_one({"id": "again"}))


async def test_an_unreported_email_still_prevents_a_second_first_email(db, prospect, sending):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["timestamp_last_contact"] = "2027-01-04T18:00:00.000Z"
    await seq.stop_sequence("p1", sequence_status=seq.SequenceStatus.paused)
    await seq.clean_up_sender()
    stored = await _stored(db)
    assert stored["emails_sent"] == 1 and stored["last_contacted_at"] == "2027-01-04T18:00:00"
    assert "cannot be restarted" in await seq.start_sequence(stored)


async def test_a_contact_that_vanished_from_instantly_is_not_restarted(db, prospect, sending):
    await _started(db, prospect)
    sending.leads.clear()
    await seq.stop_sequence("p1", sequence_status=seq.SequenceStatus.paused)
    await seq.clean_up_sender()
    assert "no longer confirm" in await seq.start_sequence(await _stored(db))


async def test_two_clean_ups_at_once_do_not_confuse_each_other(db, prospect, sending):
    await _started(db, prospect)
    await seq.stop_sequence("p1", sequence_status=seq.SequenceStatus.paused)
    real = sending.request

    async def slow(method, path, **kwargs):
        await asyncio.sleep(0)
        return await real(method, path, **kwargs)

    instantly._request = slow                 # put back by the fixture
    await asyncio.gather(seq.clean_up_sender(), seq.clean_up_sender())
    assert sending.leads == {} and not (await _stored(db)).get("outreach_unconfirmed")


async def test_missed_sends_are_caught_up(db, prospect, sending):
    await _started(db, prospect)
    for day in ("04", "07"):
        sending.emails.append({
            "lead": prospect["contact_email"], "email_type": "sent", "ue_type": 1,
            "timestamp_email": f"2027-01-{day}T18:00:00.000Z"})
    sending.emails.append({"lead": prospect["contact_email"], "email_type": "sent", "ue_type": 3,
                           "timestamp_email": "2027-01-08T18:00:00.000Z"})    # typed by a person
    later = seq.utcnow() + timedelta(days=2)
    campaign_id = (await get_state())["campaign_id"]
    assert await events.sync_progress(campaign_id, later) == 2
    stored = await _stored(db)
    assert stored["emails_sent"] == 2 and stored["sequence_step"] == 2


async def test_a_stop_in_a_missed_reply_is_still_honoured(db, prospect, sending, owner_mail):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["state"] = "FILTER_VAL_REPLIED"
    for text in ("Please stop emailing me", "Thanks"):
        sending.emails.append({
            "lead": prospect["contact_email"], "email_type": "received", "ue_type": 2,
            "timestamp_email": f"2027-01-0{4 + len(sending.emails)}T18:00:00Z", "body": {"text": text}})
    await events.sync_from_instantly((await get_state())["campaign_id"])
    assert await seq.is_suppressed(prospect["contact_email"])
    assert (await _stored(db))["outreach_status"] == "not_interested"


async def test_a_label_without_a_reply_takes_them_out(client, db, prospect, sending, owner_mail):
    await _started(db, prospect)
    await _event(client, "lead_meeting_booked")
    assert len(db.outreach_removals.documents) == 1
    assert (await _stored(db))["outreach_status"] == "meeting_scheduled"


async def test_an_address_the_old_system_wrote_to_is_not_used_again(db, prospect, sending):
    await db.prospects.insert_one({**prospect, "id": "old", "emails_sent": 2})
    await db.prospects.insert_one(prospect)
    assert "already emailed" in await seq.start_sequence(await _stored(db))


async def test_a_new_address_waits_until_the_old_one_is_out(db, prospect, sending):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["timestamp_last_contact"] = "2027-01-04T18:00:00.000Z"
    await seq.stop_sequence("p1", sequence_status=seq.SequenceStatus.paused)
    other = "other@sunsetvillas.example"
    assert "being taken out" in await seq.start_sequence(await _stored(db), to_email=other)
    await seq.clean_up_sender()
    assert "cannot be restarted" in await seq.start_sequence(await _stored(db), to_email=other)
    assert sending.leads == {}


async def test_an_unreported_email_to_a_deleted_business_is_remembered(
        client, db, prospect, sending):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["timestamp_last_contact"] = "2027-01-04T18:00:00.000Z"
    await client.delete("/api/lead-scanner/prospects/p1")
    await seq.clean_up_sender()
    await db.prospects.insert_one({**prospect, "id": "again"})
    assert "already emailed" in await seq.start_sequence(await db.prospects.find_one({"id": "again"}))


async def test_a_reply_counts_even_when_its_text_cannot_be_read(db, prospect, sending, owner_mail):
    await _started(db, prospect)
    next(iter(sending.leads.values()))["state"] = "FILTER_VAL_REPLIED"
    sending.fail["GET /emails"] = InstantlyError("missing scope", 403)
    campaign_id = (await get_state())["campaign_id"]
    assert (await events.sync_from_instantly(campaign_id))["replied"] == 1
    stored = await _stored(db)
    assert stored["replied_at"] and stored["sequence_status"] != "active"
