"""
Chooses which opening email (subject line) a business gets, from real replies.

Each version first gets a fair trial. After that, a version is picked in
proportion to how likely it is to be the best one, so a winner gets most of
the sends and a weak one fades out without anybody deciding when.
"""
import random
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

from ..database import get_outreach_collection, get_prospects_collection
from .outreach_composer import opening_template_ids

# Sends each version gets before replies start to count.
TRIAL_SENDS = 20

REPLIED = frozenset({"replied", "interested", "not_interested", "meeting_scheduled", "converted"})
BOOKED = frozenset({"meeting_scheduled", "converted"})


async def opening_results() -> Dict[str, dict]:
    """{template_id: {sent, opened, replied, booked}} for first emails that went out."""
    records = await get_outreach_collection().find(
        {"step": 0, "status": "sent", "dry_run": {"$ne": True}},
        {"_id": 0, "prospect_id": 1, "template_id": 1, "opened_at": 1}).to_list(length=20000)
    contacted = await get_prospects_collection().find(
        {"emails_sent": {"$gt": 0}},
        {"_id": 0, "id": 1, "outreach_status": 1}).to_list(length=20000)
    status_of = {p["id"]: p.get("outreach_status") for p in contacted}

    results: Dict[str, dict] = defaultdict(
        lambda: {"sent": 0, "opened": 0, "replied": 0, "booked": 0})
    for record in records:
        if not record.get("template_id"):
            continue
        row = results[record["template_id"]]
        status = status_of.get(record["prospect_id"])
        row["sent"] += 1
        row["opened"] += 1 if record.get("opened_at") else 0
        row["replied"] += 1 if status in REPLIED else 0
        row["booked"] += 1 if status in BOOKED else 0
    return dict(results)


def choose(results: List[Tuple[int, int]], rng: Optional[random.Random] = None) -> int:
    """Pick a version from [(sent, replied), ...]."""
    rng = rng or random
    fewest = min(sent for sent, _ in results)
    if fewest < TRIAL_SENDS:
        return rng.choice([i for i, (sent, _) in enumerate(results) if sent == fewest])
    draws = [rng.betavariate(1 + replied, 1 + max(0, sent - replied))
             for sent, replied in results]
    return draws.index(max(draws))


def choose_opening(prospect: dict, results: Dict[str, dict]) -> int:
    """Which opening email this business should get."""
    versions = opening_template_ids(prospect)
    return choose([(results.get(key, {}).get("sent", 0), results.get(key, {}).get("replied", 0))
                   for key in versions])
