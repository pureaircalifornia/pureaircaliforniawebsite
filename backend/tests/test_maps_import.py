import json

import httpx
import pytest
from fastapi import HTTPException

from app.config import get_settings
from app.models.prospect import BusinessCategory
from app.services import maps_import as mi


def listing(**overrides):
    item = {
        "title": "Grand Hotel", "placeId": "ChIJgrand", "address": "1 Main St, Pasadena, CA",
        "phone": "(626) 555-0100", "website": "https://www.grand.example/",
        "totalScore": 4.4, "reviewsCount": 312, "categories": ["Hotel", "Event venue"],
        "permanentlyClosed": False, "temporarilyClosed": False,
    }
    item.update(overrides)
    return item


@pytest.fixture
def token():
    object.__setattr__(get_settings(), "APIFY_API_TOKEN", "apify_test_token")


# ── Building the scrape ───────────────────────────────────────────────

def test_actor_input_searches_every_phrasing_and_buys_no_add_ons():
    actor_input = mi.build_actor_input(BusinessCategory.hotel, "  Pasadena,   CA ", 200)
    assert actor_input["searchStringsArray"] == ["hotel", "boutique hotel", "extended stay hotel"]
    assert actor_input["locationQuery"] == "Pasadena, CA"
    assert actor_input["maxCrawledPlacesPerSearch"] == 67  # 200 over three terms, rounded up
    for paid in ("scrapePlaceDetailPage", "scrapeContacts"):
        assert actor_input[paid] is False
    for paid in ("maximumLeadsEnrichmentRecords", "maxReviews", "maxImages"):
        assert actor_input[paid] == 0


def test_a_typed_search_goes_first_and_is_not_repeated():
    assert mi.search_terms(BusinessCategory.hotel, "luxury hotel")[0] == "luxury hotel"
    assert mi.search_terms(BusinessCategory.hotel, "Hotel").count("hotel") == 1


def test_other_needs_a_typed_search():
    with pytest.raises(HTTPException) as caught:
        mi.search_terms(BusinessCategory.other, "  ")
    assert caught.value.status_code == 400
    assert mi.search_terms(BusinessCategory.other, "dry cleaner") == ["dry cleaner"]


def test_spend_cap_has_headroom_but_never_passes_the_setting():
    object.__setattr__(get_settings(), "LEAD_IMPORT_MAX_SPEND_USD", 5.0)
    assert mi.estimate_cost(200) == 0.8
    assert mi.spend_cap(200) == 1.0
    assert mi.spend_cap(1000) == 5.0      # 4.00 estimate, 5.00 with headroom, capped at 5
    assert mi.spend_cap(10) == mi.MIN_SPEND_USD
    object.__setattr__(get_settings(), "LEAD_IMPORT_MAX_SPEND_USD", 2.0)
    assert mi.spend_cap(1000) == 2.0


# ── Listings to prospects ─────────────────────────────────────────────

def test_a_listing_becomes_a_prospect():
    prospect = mi.item_to_prospect(listing(), BusinessCategory.hotel)
    assert prospect.business_name == "Grand Hotel"
    assert prospect.place_id == "ChIJgrand"
    assert prospect.website == "https://www.grand.example/"
    assert (prospect.rating, prospect.total_ratings) == (4.4, 312)
    assert prospect.types == ["Hotel", "Event venue"]
    assert prospect.business_status == "OPERATIONAL"


@pytest.mark.parametrize("overrides", [
    {"permanentlyClosed": True}, {"placeId": None}, {"title": "   "}, {"title": 42}])
def test_listings_not_worth_saving_are_dropped(overrides):
    assert mi.item_to_prospect(listing(**overrides), BusinessCategory.hotel) is None


def test_odd_values_are_cleaned_rather_than_crashing():
    prospect = mi.item_to_prospect(listing(
        website="javascript:alert(1)", totalScore=True, reviewsCount="many", categories="Hotel",
        categoryName="Hotel", temporarilyClosed=True, phone=None, phoneUnformatted="+16265550100",
    ), BusinessCategory.hotel)
    assert prospect.website is None
    assert prospect.rating is None and prospect.total_ratings is None
    assert prospect.types == ["Hotel"]
    assert prospect.business_status == "CLOSED_TEMPORARILY"
    assert prospect.phone == "+16265550100"


def test_phone_and_site_keys_ignore_formatting_and_shared_hosts():
    assert mi.phone_key("+1 (626) 555-0100") == mi.phone_key("626.555.0100") == "6265550100"
    assert mi.phone_key("555-0100") is None
    assert mi.site_key("http://www.Grand.example/rooms") == mi.site_key("grand.example") == "grand.example"
    assert mi.site_key("https://www.facebook.com/grandhotel") is None
    assert mi.site_key("https://grand.wixsite.com/home") is None


def test_dedupe_skips_saved_places_and_overlap_between_search_terms():
    items = [
        listing(),                                                    # new
        listing(placeId="ChIJother", phone="626-555-0100"),           # same phone, other id
        listing(placeId="ChIJsaved", title="Saved Inn", phone=None, website=None),
        listing(placeId="ChIJsite", title="Site Inn", phone=None, website="http://grand.example"),
        listing(placeId="ChIJphone", title="Phone Inn", phone="(818) 555-0199", website=None),
        listing(placeId="ChIJfb", title="FB Inn", phone=None, website="https://facebook.com/x"),
        listing(placeId="ChIJfb2", title="FB Inn 2", phone=None, website="https://facebook.com/y"),
        listing(permanentlyClosed=True, placeId="ChIJclosed"),
    ]
    fresh, counts = mi.dedupe_items(items, BusinessCategory.hotel,
                                    known_place_ids={"ChIJsaved"}, known_phones={"8185550199"},
                                    known_sites=set())
    assert [p.place_id for p in fresh] == ["ChIJgrand", "ChIJfb", "ChIJfb2"]
    assert counts == {"found": 8, "duplicates": 4, "skipped": 1}


# ── Talking to Apify ──────────────────────────────────────────────────

def mock_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_no_token_means_a_setup_message_not_a_call():
    object.__setattr__(get_settings(), "APIFY_API_TOKEN", None)
    with pytest.raises(mi.ApifyError) as caught:
        await mi.start_run({}, 1.0, client=mock_client(lambda r: pytest.fail("called Apify")))
    assert caught.value.status_code == 503
    assert "APIFY_API_TOKEN" in caught.value.detail


async def test_start_run_sends_the_spend_cap_and_token(token):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(201, json={"data": {"id": "run1", "status": "READY",
                                                  "defaultDatasetId": "ds1"}})

    async with mock_client(handler) as client:
        run = await mi.start_run({"searchStringsArray": ["hotel"]}, 1.25, client=client)
    assert run["id"] == "run1"
    assert "acts/compass~crawler-google-places/runs" in seen["url"]
    assert "maxTotalChargeUsd=1.25" in seen["url"]
    assert seen["auth"] == "Bearer apify_test_token"
    assert seen["body"] == {"searchStringsArray": ["hotel"]}


@pytest.mark.parametrize("status_code, phrase", [
    (401, "rejected the API token"), (402, "out of credit"), (500, "error 500")])
async def test_apify_errors_read_plainly(token, status_code, phrase):
    async with mock_client(lambda r: httpx.Response(status_code, text="nope")) as client:
        with pytest.raises(mi.ApifyError) as caught:
            await mi.start_run({}, 1.0, client=client)
    assert phrase in caught.value.detail


async def test_unreachable_apify_is_a_plain_error(token):
    def handler(request):
        raise httpx.ConnectError("down")

    async with mock_client(handler) as client:
        with pytest.raises(mi.ApifyError) as caught:
            await mi.get_run("run1", client=client)
    assert "Could not reach Apify" in caught.value.detail


async def test_fetch_items_reads_every_page(token):
    pages = {"0": [{"placeId": str(i)} for i in range(3)], "3": [{"placeId": "3"}, "junk"]}
    offsets = []

    def handler(request):
        offsets.append(request.url.params["offset"])
        assert request.url.params["fields"] == mi.ITEM_FIELDS
        return httpx.Response(200, json=pages[request.url.params["offset"]])

    async with mock_client(handler) as client:
        items = await mi.fetch_items("ds1", client=client, page_size=3)
    assert offsets == ["0", "3"]
    assert [item["placeId"] for item in items] == ["0", "1", "2", "3"]


async def test_fetch_items_refuses_an_unexpected_shape(token):
    async with mock_client(lambda r: httpx.Response(200, json={"error": "x"})) as client:
        with pytest.raises(mi.ApifyError):
            await mi.fetch_items("ds1", client=client)


def test_page_key_tells_chain_locations_apart_but_not_the_same_page():
    assert mi.page_key("https://www.marriott.com/hotels/laxmc") != mi.page_key("https://marriott.com/hotels/burmc")
    same = {mi.page_key(url) for url in ("https://www.hotelx.com/", "http://hotelx.com",
                                         "hotelx.com/?utm_source=gmb", "https://hotelx.com/index.html")}
    assert same == {"hotelx.com"}
    assert mi.page_key("https://facebook.com/hotelx") is None


def test_each_location_of_a_chain_is_kept():
    items = [
        listing(placeId="ChIJ1", title="Marriott LAX", phone="(310) 555-0001",
                website="https://www.marriott.com/en-us/hotels/laxmc"),
        listing(placeId="ChIJ2", title="Marriott Burbank", phone="(818) 555-0002",
                website="https://www.marriott.com/en-us/hotels/burmc"),
    ]
    fresh, counts = mi.dedupe_items(items, BusinessCategory.hotel, set(), set(), {"marriott.com"})
    assert [p.place_id for p in fresh] == ["ChIJ1", "ChIJ2"]
    assert counts["duplicates"] == 0


async def test_abort_run_asks_apify_to_stop(token):
    seen = {}

    def handler(request):
        seen["method"], seen["url"] = request.method, str(request.url)
        return httpx.Response(200, json={"data": {"id": "run1", "status": "ABORTING"}})

    async with mock_client(handler) as client:
        await mi.abort_run("run1", client=client)
    assert seen["method"] == "POST"
    assert seen["url"].endswith("/actor-runs/run1/abort")
