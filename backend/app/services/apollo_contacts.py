"""
Find the person to write to at a prospect, through Apollo.

Two calls per business: a people search limited to the business's website
domain and to the titles that buy duct cleaning for that kind of property
(free on paid Apollo plans), then a match on the best person to reveal their
work email (about one Apollo credit).

Only an address Apollo marks "verified" is ever made the contact email, and
never over one a person entered. Apollo's free plan refuses people search
through the API; that comes back as a plain message, not a crash.
"""
import logging
from typing import Dict, List, Optional, Tuple

import httpx
from fastapi import HTTPException

from ..config import get_settings
from ..models.prospect import BusinessCategory
from .prospect_quality import FREE_MAIL_DOMAINS, SENDABLE_GRADES, grade_email

logger = logging.getLogger(__name__)

APOLLO_BASE = "https://api.apollo.io/api/v1"
REQUEST_TIMEOUT = 20
SEARCH_PAGE_SIZE = 10
MAX_TOP_LOOKUPS = 25
APOLLO_SOURCE = "apollo (verified)"

DEFAULT_TITLES = ("owner", "general manager", "facilities manager",
                  "operations manager", "office manager")

# Who decides on duct cleaning, most likely first.
TITLES_BY_CATEGORY: Dict[BusinessCategory, Tuple[str, ...]] = {
    BusinessCategory.hoa: ("community manager", "hoa manager", "board president", "property manager"),
    BusinessCategory.property_manager: (
        "property manager", "facilities manager", "maintenance director", "regional manager", "owner"),
    BusinessCategory.building_management: (
        "building manager", "facilities manager", "chief engineer", "property manager"),
    BusinessCategory.hotel: (
        "director of engineering", "chief engineer", "general manager", "director of operations"),
    BusinessCategory.senior_living: (
        "maintenance director", "facilities director", "executive director", "administrator"),
    BusinessCategory.medical: ("facilities manager", "practice manager", "office manager", "administrator"),
    BusinessCategory.dental: ("office manager", "practice manager", "owner"),
    BusinessCategory.school: ("facilities director", "director of operations", "business manager", "principal"),
    BusinessCategory.office_building: (
        "building engineer", "facilities manager", "property manager", "chief engineer"),
    BusinessCategory.restaurant: ("general manager", "owner", "director of operations"),
    BusinessCategory.church: ("facilities manager", "business administrator", "executive pastor"),
    BusinessCategory.daycare: ("director", "owner", "center director"),
    BusinessCategory.warehouse: ("facilities manager", "plant manager", "operations manager"),
    BusinessCategory.gym: ("general manager", "owner", "facilities manager"),
}


class ApolloError(HTTPException):
    """Apollo could not be used; detail is written for the person on screen."""


def apollo_ready() -> bool:
    return bool(get_settings().APOLLO_API_KEY)


def titles_for(category: BusinessCategory) -> Tuple[str, ...]:
    return TITLES_BY_CATEGORY.get(category, DEFAULT_TITLES)


def _headers() -> Dict[str, str]:
    return {"x-api-key": get_settings().APOLLO_API_KEY or "", "Content-Type": "application/json",
            "Cache-Control": "no-cache"}


def _raise_for_apollo(response: httpx.Response, action: str) -> None:
    if response.status_code < 400:
        return
    body = response.text[:400]
    logger.warning("Apollo could not %s: %s %s", action, response.status_code, body)
    if response.status_code == 401:
        raise ApolloError(status_code=502, detail="Apollo rejected the API key. Check APOLLO_API_KEY.")
    if response.status_code == 403 and ("API_INACCESSIBLE" in body or "not included" in body):
        raise ApolloError(status_code=402, detail=(
            "Your Apollo plan does not allow people search through the API (the free "
            "plan refuses it). Upgrade Apollo to a paid plan to use this."))
    if response.status_code == 422 and "credit" in body.lower():
        raise ApolloError(status_code=402, detail="Apollo is out of credits for this month.")
    if response.status_code == 429:
        raise ApolloError(status_code=429, detail="Apollo's rate limit was hit. Wait a minute and try again.")
    raise ApolloError(status_code=502, detail=f"Apollo could not {action} (error {response.status_code}).")


async def _post(http: httpx.AsyncClient, path: str, payload: Dict, action: str) -> Dict:
    try:
        response = await http.post(f"{APOLLO_BASE}{path}", json=payload, headers=_headers())
    except httpx.HTTPError as exc:
        raise ApolloError(status_code=502, detail="Could not reach Apollo. Try again in a minute.") from exc
    _raise_for_apollo(response, action)
    try:
        data = response.json()
    except ValueError as exc:
        raise ApolloError(status_code=502, detail="Apollo sent a reply that could not be read.") from exc
    if not isinstance(data, dict):
        raise ApolloError(status_code=502, detail="Apollo sent a reply in an unexpected shape.")
    return data


def rank_people(people: List[Dict], titles: Tuple[str, ...]) -> List[Dict]:
    """People whose title matches a buyer title, best match first."""
    ranked: List[Tuple[int, int, Dict]] = []
    for position, person in enumerate(people):
        if not isinstance(person, dict) or not person.get("id"):
            continue
        title = (person.get("title") or "").lower()
        rank = next((i for i, wanted in enumerate(titles) if wanted in title), None)
        if rank is not None:
            ranked.append((rank, position, person))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [person for _, _, person in ranked]


def usable_email(email: Optional[str], email_status: Optional[str], domain: Optional[str]) -> Optional[Tuple[str, str]]:
    """(address, grade) when Apollo verified it and it is a sendable work address."""
    if not email or (email_status or "").lower() != "verified":
        return None
    address = email.strip().lower()
    if address.partition("@")[2] in FREE_MAIL_DOMAINS:
        return None
    grade = grade_email(address, domain, APOLLO_SOURCE)
    return (address, grade) if grade in SENDABLE_GRADES else None


async def find_decision_maker(domain: str, category: BusinessCategory,
                              client: Optional[httpx.AsyncClient] = None) -> Optional[Dict]:
    """
    The best-titled person Apollo knows at this domain, with their verified
    work email when Apollo has one. None when Apollo knows nobody suitable.
    """
    if not apollo_ready():
        raise ApolloError(status_code=503, detail="Apollo is not set up. Add APOLLO_API_KEY on the server.")
    titles = titles_for(category)
    owned = client is None
    http = client or httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
    try:
        search = await _post(http, "/mixed_people/api_search", {
            "q_organization_domains_list": [domain],
            "person_titles": list(titles),
            "include_similar_titles": True,
            "per_page": SEARCH_PAGE_SIZE,
        }, "search for people")
        candidates = rank_people(search.get("people") or [], titles)
        if not candidates:
            return None
        match = await _post(http, "/people/match", {
            "id": candidates[0]["id"], "reveal_personal_emails": False,
        }, "look up the contact")
    finally:
        if owned:
            await http.aclose()

    person = match.get("person") if isinstance(match.get("person"), dict) else {}
    name = (person.get("name") or " ".join(
        part for part in (person.get("first_name"), person.get("last_name")) if part)).strip()
    if not name:
        return None
    email = usable_email(person.get("email"), person.get("email_status"), domain)
    return {
        "name": name[:100],
        "title": (person.get("title") or candidates[0].get("title") or "")[:100] or None,
        "email": email[0] if email else None,
        "email_grade": email[1] if email else None,
        "email_status": person.get("email_status"),
        "linkedin_url": person.get("linkedin_url"),
        "apollo_id": person.get("id") or candidates[0]["id"],
    }


def apply_contact(prospect: Dict, contact: Optional[Dict], checked_at: str) -> Dict:
    """
    The updates to store. Fills only empty contact fields, so nothing a
    person typed is replaced; the full Apollo record is kept alongside.
    """
    updates: Dict = {"apollo_checked_at": checked_at, "apollo_contact": contact}
    if not contact:
        return updates
    if not prospect.get("contact_name"):
        updates["contact_name"] = contact["name"]
        if contact.get("title") and not prospect.get("contact_title"):
            updates["contact_title"] = contact["title"]
    if contact.get("email"):
        found = [e for e in (prospect.get("found_emails") or [])
                 if isinstance(e, dict) and (e.get("email") or "").lower() != contact["email"]]
        updates["found_emails"] = found + [{
            "email": contact["email"], "source": APOLLO_SOURCE, "confidence": 90,
            "grade": contact["email_grade"]}]
        if not prospect.get("contact_email"):
            updates["contact_email"] = contact["email"]
            updates["email_quality"] = contact["email_grade"]
    return updates
