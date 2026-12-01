"""
Bulk lead import from Google Maps, through Apify's Google Maps Scraper.

Google Places search returns at most 60 places a query. Apify's scraper walks
the whole map for an area, so one import can list every hotel or property
manager in a city. Results carry Google place ids, so they line up with
anything already saved from a Google search instead of duplicating it.

Only the plain place listing is bought (name, address, phone, website, rating).
Contact emails come afterwards from the scanner's own website reader, which is
free and follows the same "never send to a guess" rules as everything else.
"""
import logging
import math
import re
from typing import Callable, Dict, Iterable, List, Optional, Tuple, TypeVar
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException

from ..config import get_settings
from ..models.prospect import BusinessCategory, ProspectCreate, normalize_website
from .google_places import CATEGORY_SEARCH_QUERIES

logger = logging.getLogger(__name__)

APIFY_BASE = "https://api.apify.com/v2"
ACTOR_ID = "compass~crawler-google-places"
# Apify's listed price per scraped place on its free tier (Nov 2026). Paid tiers
# are cheaper. Used for the estimate on screen; the real ceiling is the spend cap.
PRICE_PER_PLACE_USD = 0.004
# The actor bills a small start fee as well as per place; keep headroom so a
# cap that exactly matches the estimate does not stop the run early.
SPEND_HEADROOM = 1.25
MIN_SPEND_USD = 0.05
MIN_PLACES, MAX_PLACES = 10, 1000
REQUEST_TIMEOUT = 30
ITEM_PAGE_SIZE = 250
# Search terms overlap, so a run can return more listings than were asked for.
MAX_ITEMS_PER_RUN = MAX_PLACES * 4

# Apify run states, grouped by what the importer does next.
# ABORTING and TIMING-OUT are still writing results, so they wait like a running run.
RUNNING_STATES = frozenset({"READY", "RUNNING", "ABORTING", "TIMING-OUT"})
FINISHED_STATES = frozenset({"SUCCEEDED"})
# A run Apify stopped at the spend cap or the time limit still has results.
PARTIAL_STATES = frozenset({"ABORTED", "TIMED-OUT"})
FAILED_STATES = frozenset({"FAILED"})

# Only these fields are downloaded; the scraper returns far more.
ITEM_FIELDS = ("title,address,phone,phoneUnformatted,website,totalScore,reviewsCount,"
               "placeId,permanentlyClosed,temporarilyClosed,categoryName,categories")

# Site builders and directories host thousands of businesses; sharing one of
# these hosts proves nothing, so they are never used to match duplicates.
SHARED_HOSTS = ("facebook.com", "instagram.com", "yelp.com", "linktr.ee", "google.com",
                "business.site", "wixsite.com", "squarespace.com", "godaddysites.com",
                "weebly.com", "wordpress.com", "linkedin.com", "x.com", "twitter.com")


class ApifyError(HTTPException):
    """Apify could not be used; detail is written for the person on screen."""


def apify_ready() -> bool:
    return bool(get_settings().APIFY_API_TOKEN)


def estimate_cost(max_places: int) -> float:
    return round(max_places * PRICE_PER_PLACE_USD, 2)


def spend_cap(max_places: int) -> float:
    """What Apify may charge for one import: the estimate plus headroom, never above the setting."""
    wanted = max(estimate_cost(max_places) * SPEND_HEADROOM, MIN_SPEND_USD)
    return round(min(wanted, get_settings().LEAD_IMPORT_MAX_SPEND_USD), 2)


def search_terms(category: BusinessCategory, custom_query: Optional[str]) -> List[str]:
    """Every phrasing for the category, plus the typed search if there is one."""
    terms = list(CATEGORY_SEARCH_QUERIES.get(category, ()))
    query = " ".join((custom_query or "").split())
    if query and query.lower() not in (term.lower() for term in terms):
        terms.insert(0, query)
    if not terms:
        raise HTTPException(status_code=400,
                            detail="Type what to search for when the category is Other.")
    return terms


def build_actor_input(category: BusinessCategory, location: str, max_places: int,
                      custom_query: Optional[str] = None) -> Dict:
    terms = search_terms(category, custom_query)
    return {
        "searchStringsArray": terms,
        "locationQuery": " ".join(location.split()),
        # The limit is per search term; the importer de-duplicates across terms.
        "maxCrawledPlacesPerSearch": max(1, math.ceil(max_places / len(terms))),
        "language": "en",
        # Every add-on and filter is billed per place. Closed places are dropped
        # by the importer instead, for free.
        "scrapePlaceDetailPage": False,
        "scrapeContacts": False,
        "maximumLeadsEnrichmentRecords": 0,
        "maxReviews": 0,
        "maxImages": 0,
    }


def _headers() -> Dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().APIFY_API_TOKEN}"}


def _raise_for_apify(response: httpx.Response, action: str) -> None:
    if response.status_code < 400:
        return
    logger.warning("Apify could not %s: %s %s", action, response.status_code, response.text[:300])
    if response.status_code == 401:
        raise ApifyError(status_code=502, detail="Apify rejected the API token. Check APIFY_API_TOKEN.")
    if response.status_code in (402, 403):
        raise ApifyError(status_code=502, detail=(
            "Apify refused the run. The account may be out of credit or over its "
            "monthly limit; check the Apify billing page."))
    raise ApifyError(status_code=502, detail=f"Apify could not {action} (error {response.status_code}).")


def _require_token() -> None:
    if not apify_ready():
        raise ApifyError(status_code=503, detail=(
            "Bulk import is not set up. Add APIFY_API_TOKEN on the server "
            "(Apify console, Settings, API & Integrations)."))


class _client:
    """Use the caller's client (tests) or a short-lived one."""

    def __init__(self, client: Optional[httpx.AsyncClient]):
        self._given = client
        self._owned: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> httpx.AsyncClient:
        if self._given is not None:
            return self._given
        self._owned = httpx.AsyncClient(timeout=REQUEST_TIMEOUT)
        return self._owned

    async def __aexit__(self, *exc) -> None:
        if self._owned is not None:
            await self._owned.aclose()


def _data(response: httpx.Response) -> Dict:
    try:
        payload = response.json()
    except ValueError as exc:
        raise ApifyError(status_code=502, detail="Apify sent a reply that could not be read.") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise ApifyError(status_code=502, detail="Apify sent a reply in an unexpected shape.")
    return data


async def start_run(actor_input: Dict, max_charge_usd: float,
                    client: Optional[httpx.AsyncClient] = None) -> Dict:
    """Start the scraper. Returns Apify's run record (id, status, defaultDatasetId)."""
    _require_token()
    url = f"{APIFY_BASE}/acts/{ACTOR_ID}/runs"
    params = {"maxTotalChargeUsd": f"{max_charge_usd:.2f}"}
    try:
        async with _client(client) as http:
            response = await http.post(url, params=params, json=actor_input, headers=_headers())
    except httpx.HTTPError as exc:
        raise ApifyError(status_code=502, detail="Could not reach Apify. Try again in a minute.") from exc
    _raise_for_apify(response, "start the run")
    return _data(response)


async def get_run(run_id: str, client: Optional[httpx.AsyncClient] = None) -> Dict:
    _require_token()
    try:
        async with _client(client) as http:
            response = await http.get(f"{APIFY_BASE}/actor-runs/{run_id}", headers=_headers())
    except httpx.HTTPError as exc:
        raise ApifyError(status_code=502, detail="Could not reach Apify. Try again in a minute.") from exc
    _raise_for_apify(response, "check the run")
    return _data(response)


async def abort_run(run_id: str, client: Optional[httpx.AsyncClient] = None) -> None:
    """Stop a run so it charges nothing more. Already-finished runs are left alone."""
    _require_token()
    try:
        async with _client(client) as http:
            response = await http.post(f"{APIFY_BASE}/actor-runs/{run_id}/abort", headers=_headers())
    except httpx.HTTPError as exc:
        raise ApifyError(status_code=502, detail="Could not reach Apify. Try again in a minute.") from exc
    _raise_for_apify(response, "stop the run")


async def fetch_items(dataset_id: str, client: Optional[httpx.AsyncClient] = None,
                      page_size: int = ITEM_PAGE_SIZE,
                      max_items: int = MAX_ITEMS_PER_RUN) -> List[Dict]:
    """Download every result of a run, a page at a time."""
    _require_token()
    items: List[Dict] = []
    async with _client(client) as http:
        while len(items) < max_items:
            params = {"clean": "true", "format": "json", "fields": ITEM_FIELDS,
                      "offset": str(len(items)), "limit": str(page_size)}
            try:
                response = await http.get(f"{APIFY_BASE}/datasets/{dataset_id}/items",
                                          params=params, headers=_headers())
            except httpx.HTTPError as exc:
                raise ApifyError(status_code=502, detail="Could not download results from Apify.") from exc
            _raise_for_apify(response, "download the results")
            try:
                page = response.json()
            except ValueError as exc:
                raise ApifyError(status_code=502, detail="Apify sent results that could not be read.") from exc
            if not isinstance(page, list):
                raise ApifyError(status_code=502, detail="Apify sent results in an unexpected shape.")
            items.extend(item for item in page if isinstance(item, dict))
            if len(page) < page_size:
                break
    return items[:max_items]


# ── Turning listings into prospects ───────────────────────────────────

def phone_key(phone: Optional[str]) -> Optional[str]:
    """Last ten digits, so +1 (213) 555-0100 and 213.555.0100 match."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-10:] if len(digits) >= 10 else None


def site_key(website: Optional[str]) -> Optional[str]:
    """Host without www., so http://www.x.com/about and https://x.com match."""
    if not website:
        return None
    candidate = website if "://" in website else "https://" + website
    try:
        host = (urlparse(candidate).hostname or "").lower()
    except ValueError:
        return None
    host = host[4:] if host.startswith("www.") else host
    if not host or any(host == shared or host.endswith("." + shared) for shared in SHARED_HOSTS):
        return None
    return host


def page_key(website: Optional[str]) -> Optional[str]:
    """
    Host plus path, for spotting a business saved twice. The path matters for
    chains: every Marriott shares marriott.com, but each hotel has its own page.
    """
    host = site_key(website)
    if not host:
        return None
    candidate = website if "://" in website else "https://" + website
    try:
        path = urlparse(candidate).path.lower().rstrip("/")
    except ValueError:
        return host
    for index in ("/index.html", "/index.htm", "/index.php", "/home"):
        if path.endswith(index):
            path = path[: -len(index)]
    return host + path


def _text(value, limit: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    return cleaned[:limit] or None


def _website(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    try:
        website = normalize_website(value)
    except ValueError:
        return None
    return website if website and len(website) <= 500 else None


def item_to_prospect(item: Dict, category: BusinessCategory) -> Optional[ProspectCreate]:
    """
    Convert one scraped listing. Returns None for listings not worth saving:
    no name, no place id, or permanently closed.
    """
    name = _text(item.get("title"), 200)
    place_id = _text(item.get("placeId"), 300)
    if not name or not place_id or item.get("permanentlyClosed") is True:
        return None

    rating = item.get("totalScore")
    reviews = item.get("reviewsCount")
    raw_types = item.get("categories") if isinstance(item.get("categories"), list) else []
    if not raw_types and isinstance(item.get("categoryName"), str):
        raw_types = [item["categoryName"]]
    types = [t for t in (_text(value, 60) for value in raw_types[:10]) if t]

    return ProspectCreate(
        business_name=name,
        business_category=category,
        address=_text(item.get("address"), 300),
        phone=_text(item.get("phone") or item.get("phoneUnformatted"), 40),
        website=_website(item.get("website")),
        rating=float(rating) if isinstance(rating, (int, float)) and not isinstance(rating, bool) else None,
        total_ratings=int(reviews) if isinstance(reviews, (int, float)) and not isinstance(reviews, bool) else None,
        place_id=place_id,
        business_status="CLOSED_TEMPORARILY" if item.get("temporarilyClosed") is True else "OPERATIONAL",
        types=types,
    )


T = TypeVar("T")


def _seen(place_id: str, phone: Optional[str], site: Optional[str],
          place_ids: set, phones: set, sites: set, need_both: bool) -> bool:
    if place_id in place_ids:
        return True
    phone_seen, site_seen = bool(phone and phone in phones), bool(site and site in sites)
    if not need_both:
        return phone_seen or site_seen
    # A shared office phone or a chain's one homepage is not enough on its
    # own: both have to match, or the one that is there has to.
    if phone and site:
        return phone_seen and site_seen
    return phone_seen or site_seen


def dedupe(entries: Iterable[T], to_prospect: Callable[[T], Optional[ProspectCreate]],
           known_place_ids: set, known_phones: set, known_sites: set, need_both: bool = False
           ) -> Tuple[List[Tuple[T, ProspectCreate]], Dict[str, int]]:
    """
    Keep the entries that are new, in order, each with its prospect. An entry
    is a duplicate when its place id, phone number or website page already
    belongs to a saved prospect or to an earlier entry in the same batch.
    With need_both, a place with both a phone and a website is a duplicate
    only when both match. Entries that convert to None (closed, nameless)
    are counted as skipped.
    """
    counts = {"found": 0, "duplicates": 0, "skipped": 0}
    place_ids, phones, sites = set(known_place_ids), set(known_phones), set(known_sites)
    fresh: List[Tuple[T, ProspectCreate]] = []
    for entry in entries:
        counts["found"] += 1
        prospect = to_prospect(entry)
        if prospect is None:
            counts["skipped"] += 1
            continue
        phone, site = phone_key(prospect.phone), page_key(prospect.website)
        if _seen(prospect.place_id, phone, site, place_ids, phones, sites, need_both):
            counts["duplicates"] += 1
            continue
        place_ids.add(prospect.place_id)
        if phone:
            phones.add(phone)
        if site:
            sites.add(site)
        fresh.append((entry, prospect))
    return fresh, counts


def dedupe_items(items: Iterable[Dict], category: BusinessCategory,
                 known_place_ids: set, known_phones: set, known_sites: set
                 ) -> Tuple[List[ProspectCreate], Dict[str, int]]:
    """The new Google Maps listings (search terms overlap, so the batch repeats itself)."""
    fresh, counts = dedupe(items, lambda item: item_to_prospect(item, category),
                           known_place_ids, known_phones, known_sites)
    return [prospect for _, prospect in fresh], counts
