"""
An in-memory Instantly that answers at the HTTP boundary and refuses requests
the real API would refuse, so the tests cover the exact calls we make.
"""
import itertools
import re

from app.services.instantly import InstantlyError

CAMPAIGN_FIELDS = {
    "name", "email_list", "daily_limit", "stop_on_reply", "stop_on_auto_reply", "open_tracking",
    "link_tracking", "insert_unsubscribe_header", "allow_risky_contacts",
    "disable_bounce_protect", "campaign_schedule", "sequences"}
LEAD_FIELDS = {
    "campaign", "email", "first_name", "last_name", "company_name", "website", "phone",
    "skip_if_in_workspace", "custom_variables"}
CLOCK = re.compile(r"^([01][0-9]|2[0-3]):([0-5][0-9])$")


class FakeInstantly:
    def __init__(self):
        self.mailboxes = [{"email": f"lou@pac-mail{i}.example", "status": 1} for i in (1, 2, 3)]
        self.campaigns, self.leads, self.webhooks = {}, {}, {}
        self.blocked, self.calls = [], []
        self.emails = []          # [{"lead", "email_type", "ue_type", "timestamp_email", "body"}]
        self.fail = {}            # {"POST /leads": InstantlyError(...)}
        self.lose_answer = False  # the lead is stored but the answer never arrives
        self._ids = itertools.count(1)

    def _id(self, kind):
        return f"{kind}-{next(self._ids)}"

    async def request(self, method, path, *, json=None, params=None):
        self.calls.append((method, path, json))
        if f"{method} {path}" in self.fail:
            raise self.fail[f"{method} {path}"]
        parts = path.strip("/").split("/")
        kind, identifier = parts[0], parts[1] if len(parts) > 1 else None
        action = parts[2] if len(parts) > 2 else None
        if kind == "emails":
            return {"items": [e for e in self.emails if e["lead"] == params["lead"]
                              and e["email_type"] == params["email_type"]]}
        return getattr(self, f"_{kind.replace('-', '_')}")(method, identifier, action, json)

    def _accounts(self, method, identifier, action, json):
        return {"items": self.mailboxes}

    def _campaigns(self, method, identifier, action, json):
        if json is not None:
            if set(json) - CAMPAIGN_FIELDS:
                raise InstantlyError("unknown campaign field", 400)
            for schedule in json.get("campaign_schedule", {}).get("schedules", []):
                assert CLOCK.match(schedule["timing"]["from"])
                assert CLOCK.match(schedule["timing"]["to"])
        if identifier is None:
            campaign = {**json, "id": self._id("campaign"), "status": 0}
            self.campaigns[campaign["id"]] = campaign
            return campaign
        if identifier not in self.campaigns:
            raise InstantlyError("not found", 404)
        campaign = self.campaigns[identifier]
        if action == "activate":
            campaign["status"] = 1
        elif action == "pause":
            campaign["status"] = 2
        elif method == "PATCH":
            campaign.update(json)
        return campaign

    def _leads(self, method, identifier, action, json):
        if identifier == "list":
            found = [lead for lead in self.leads.values() if lead["campaign"] == json["campaign"]]
            if json.get("contacts"):
                found = [lead for lead in found if lead["email"] in json["contacts"]]
            wanted = json.get("filter")
            if wanted:
                found = [lead for lead in found if lead.get("state") == wanted]
            return {"items": found}
        if method == "DELETE":
            if identifier not in self.leads:
                raise InstantlyError("not found", 404)
            return self.leads.pop(identifier)
        if set(json) - LEAD_FIELDS or any(v is None for v in json.values()):
            raise InstantlyError("unknown lead field", 400)
        if json["skip_if_in_workspace"] and any(
                lead["email"] == json["email"] for lead in self.leads.values()):
            return {}
        lead = {"id": self._id("lead"), "campaign": json["campaign"], "email": json["email"],
                "payload": json["custom_variables"]}
        self.leads[lead["id"]] = lead
        if self.lose_answer:
            raise InstantlyError("no answer")
        return lead

    def _block_lists_entries(self, method, identifier, action, json):
        self.blocked.append(json["bl_value"])
        return {"id": self._id("block")}

    def _webhooks(self, method, identifier, action, json):
        if identifier is None:
            webhook = {**json, "id": self._id("webhook"), "status": 1}
            self.webhooks[webhook["id"]] = webhook
            return webhook
        if identifier not in self.webhooks:
            raise InstantlyError("not found", 404)
        if action == "resume":
            self.webhooks[identifier]["status"] = 1
        return self.webhooks[identifier]
