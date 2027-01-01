from datetime import datetime

import pytest

from app.services import email_outreach, outreach_sequence as seq
from app.services.outreach_composer import TOTAL_STEPS

MONDAY_10AM_PT = datetime(2026, 11, 23, 18, 0)   # Monday 10:00 in Los Angeles


# ── Scheduling ────────────────────────────────────────────────────────

def test_follow_ups_land_on_day_3_7_and_14():
    start = datetime(2026, 11, 23, 18, 0)  # Monday
    first = seq.next_touch_at(0, start)
    second = seq.next_touch_at(1, first)
    third = seq.next_touch_at(2, second)
    assert (first - start).days == 3
    assert (second - start).days == 7
    assert (third - start).days == 14
    assert seq.next_touch_at(TOTAL_STEPS - 1, third) is None


def test_a_touch_due_on_a_weekend_moves_to_monday():
    thursday = datetime(2026, 11, 26, 18, 0)
    due = seq.next_touch_at(0, thursday)  # +3 days = Sunday
    assert due.weekday() == 0


# ── Send gate ─────────────────────────────────────────────────────────

async def test_a_published_address_may_be_sent_to(db, prospect):
    assert await seq.check_sendable(prospect, prospect["contact_email"]) is None


@pytest.mark.parametrize("status", ["not_interested", "bounced", "unsubscribed"])
async def test_opted_out_prospects_are_never_emailed(db, prospect, status):
    reason = await seq.check_sendable({**prospect, "outreach_status": status},
                                      prospect["contact_email"])
    assert reason and "not be emailed again" in reason


async def test_suppression_follows_the_address_not_the_record(db, prospect):
    await seq.suppress("Maria@SunsetVillas.example", "unsubscribed")
    await seq.suppress("maria@sunsetvillas.example", "again")  # idempotent
    assert len(db.outreach_suppressions.documents) == 1
    other_record = {**prospect, "id": "p2"}
    assert "do-not-contact" in await seq.check_sendable(other_record, prospect["contact_email"])


async def test_a_guessed_address_is_blocked_until_a_person_confirms_it(db, prospect):
    guess = "info@sunsetvillas.example"
    guessed = {**prospect, "contact_email": guess,
               "found_emails": [{"email": guess, "source": "pattern guess"}]}
    assert "guess" in await seq.check_sendable(guessed, guess)
    assert await seq.check_sendable({**guessed, "contact_email_confirmed": True}, guess) is None


async def test_a_dead_mailbox_is_blocked_even_when_typed_in(db, prospect):
    assert await seq.check_sendable(
        {**prospect, "contact_email_confirmed": True, "contact_email": "noreply@x.com"},
        "noreply@x.com") is not None


async def test_a_management_company_address_on_another_domain_is_allowed(db, prospect):
    assert await seq.check_sendable(prospect, "jane@bigmanagementco.example") is None


# ── Engagement ────────────────────────────────────────────────────────

async def test_tracking_events_only_move_status_upward(db, prospect):
    from app.models.prospect import OutreachStatus
    await db.prospects.insert_one({**prospect, "outreach_status": "email_sent"})
    stored = await db.prospects.find_one({"id": "p1"})
    await seq.mark_engaged(stored, OutreachStatus.link_clicked, "clicked_at")
    stored = await db.prospects.find_one({"id": "p1"})
    assert stored["outreach_status"] == "link_clicked" and stored["clicked_at"]

    await seq.mark_engaged(stored, OutreachStatus.email_opened, "opened_at")
    stored = await db.prospects.find_one({"id": "p1"})
    assert stored["outreach_status"] == "link_clicked" and stored["opened_at"]

    await db.prospects.update_one({"id": "p1"}, {"$set": {"outreach_status": "replied"}})
    stored = await db.prospects.find_one({"id": "p1"})
    await seq.mark_engaged(stored, OutreachStatus.link_clicked, "clicked_at")
    assert (await db.prospects.find_one({"id": "p1"}))["outreach_status"] == "replied"


# ── Rendering ─────────────────────────────────────────────────────────

def test_footer_carries_postal_address_and_unsubscribe_link():
    footer = email_outreach.footer_text("tok_abcdefghijklmnop")
    assert "PO Box 3842, Valley Village, CA 91617" in footer
    assert "https://www.pureaircalifornia.com/unsubscribe/?t=tok_abcdefghijklmnop" in footer


def test_one_click_unsubscribe_headers():
    headers = email_outreach.list_unsubscribe_headers("tok_abcdefghijklmnop")
    assert "/outreach/unsubscribe/tok_abcdefghijklmnop>" in headers["List-Unsubscribe"]
    assert "mailto:" in headers["List-Unsubscribe"]
    assert headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_html_part_escapes_markup_and_links_only_urls():
    html = email_outreach.render_html("Hi <b>Maria</b>\nBook: https://x.example/a?t=1&u=2", "footer")
    assert "<b>" not in html and "&lt;b&gt;" in html
    assert '<a href="https://x.example/a?t=1&amp;u=2">' in html
    assert "<img" not in html and "<script" not in html


def test_legacy_br_markup_becomes_plain_text():
    assert email_outreach.to_plain_text("Hi<br>there<br/><b>x</b>") == "Hi\nthere\nx"


async def test_without_a_provider_nothing_is_sent(monkeypatch):
    settings = email_outreach.get_settings()
    object.__setattr__(settings, "RESEND_API_KEY", None)
    object.__setattr__(settings, "SENDGRID_API_KEY", None)
    result = await email_outreach.send_email("a@b.co", "A", "s", "b")
    assert result["dry_run"] is True and result["provider_id"] is None


async def test_resend_payload_is_plain_tagged_and_header_safe(monkeypatch):
    import resend

    captured = {}
    monkeypatch.setattr(resend.Emails, "send", lambda payload: captured.update(payload) or {"id": "re_9"})
    settings = email_outreach.get_settings()
    object.__setattr__(settings, "RESEND_API_KEY", "re_test")
    result = await email_outreach.send_email(
        "maria@x.example", "Maria", "hello\r\nBcc: evil@x.example", "Body text",
        unsubscribe_token="tok_abcdefghijklmnop", prospect_id="p1", template_id="hoa.s0.v1",
        attachments=[{"filename": "w9.pdf", "content_base64": "QQ==", "content_type": "application/pdf"}])

    assert result == {"success": True, "dry_run": False, "provider_id": "re_9", "message": "Email sent."}
    assert "\r" not in captured["subject"] and "\n" not in captured["subject"]
    assert captured["from"] == "Lou at Pure Air California <lou@pureaircalifornia.com>"
    assert captured["text"].startswith("Body text") and "PO Box 3842" in captured["text"]
    assert captured["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert {"name": "prospect_id", "value": "p1"} in captured["tags"]
    assert {"name": "template", "value": "hoa_s0_v1"} in captured["tags"]
    assert captured["attachments"] == [{"filename": "w9.pdf", "content": "QQ=="}]
