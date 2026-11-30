"""
Cut a free business list out of Overture Maps for the lead scanner.

Overture Maps publishes the businesses it knows of as open data, updated
monthly. This script runs on a computer, not the server: it reads only the
area asked for, keeps the business types the scanner sells to, drops closed
and doubtful places, and writes one file per type (in parts of at most 5,000).
Upload the files on the Lead Scanner screen under "Free business lists".

Needs DuckDB:   pip install duckdb

Examples:
    python extract_overture_places.py --out lead-lists
    python extract_overture_places.py --types hotel,hoa,property_manager
    python extract_overture_places.py --region "Orange County" --bbox=-118.13,33.38,-117.41,33.95

The first run downloads the area (about 100 MB for Greater Los Angeles) and
keeps it next to the files, so later runs for other types are quick.
"""
import argparse
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Sequence

FILE_FORMAT = "pac-open-places/1"
PART_SIZE = 5000
DEFAULT_REGION = "Greater Los Angeles"
# min lon, min lat, max lon, max lat: LA and Orange counties and their edges.
DEFAULT_BBOX = (-118.95, 33.40, -117.40, 34.82)
DEFAULT_MIN_CONFIDENCE = 0.5
BUCKET = "overturemaps-us-west-2"
RELEASES_URL = f"https://{BUCKET}.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"
RELEASE_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]+"

# Scanner business type -> Overture place categories (taxonomy.primary).
TAXONOMY: Dict[str, Sequence[str]] = {
    "hoa": ("homeowner_association", "condominium"),
    "property_manager": ("property_management", "apartment", "service_apartment"),
    "building_management": ("commercial_real_estate",),
    "hotel": ("hotel", "motel", "resort", "lodging", "hostel"),
    "senior_living": ("assisted_living_facility", "retirement_home", "nursing"),
    "medical": ("doctors_office", "urgent_care_clinic", "emergency_or_urgent_care_facility",
                "walk_in_clinic", "outpatient_care_facility", "surgery_center",
                "primary_care_or_general_clinic", "family_practice", "pediatric_clinic",
                "dialysis_clinic", "internal_medicine"),
    "dental": ("dental_clinic", "general_dentistry", "cosmetic_dentistry", "orthodontics",
               "pediatric_dentistry", "oral_and_maxillofacial_surgery"),
    "office_building": ("coworking_space", "shared_office_space"),
    "school": ("private_school", "charter_school", "montessori_school", "religious_school",
               "elementary_school", "middle_school", "high_school", "public_school", "school",
               "college_university"),
    "gym": ("gym", "yoga_studio", "pilates_studio", "boxing_gym", "gymnastics_center",
            "sport_or_fitness_facility"),
    "salon": ("hair_salon", "beauty_salon", "nail_salon", "day_spa", "spa", "medical_spa", "health_spa"),
    "retail": ("shopping_mall",),
    "warehouse": ("warehouse", "distribution_service", "manufacturer",
                  "industrial_equipment_manufacturer", "self_storage_facility", "storage_facility"),
    "daycare": ("child_care_and_day_care", "day_care_preschool", "preschool", "after_school_program"),
    "laundromat": ("laundromat", "laundry_service"),
}
# Restaurants span dozens of cuisines, so they are matched on the broad category.
BASIC_CATEGORY: Dict[str, Sequence[str]] = {"restaurant": ("restaurant",)}
# Every faith's place of worship ends the same way.
TAXONOMY_SUFFIX: Dict[str, str] = {"church": "place_of_worship"}
TYPES = sorted({*TAXONOMY, *BASIC_CATEGORY, *TAXONOMY_SUFFIX})


def type_condition(business_type: str) -> str:
    """The SQL filter for one type. Built only from the constants above."""
    if business_type in TAXONOMY:
        values = ", ".join(f"'{value}'" for value in TAXONOMY[business_type])
        return f"taxonomy.primary IN ({values})"
    if business_type in BASIC_CATEGORY:
        values = ", ".join(f"'{value}'" for value in BASIC_CATEGORY[business_type])
        return f"basic_category IN ({values})"
    return f"taxonomy.primary LIKE '%{TAXONOMY_SUFFIX[business_type]}'"


def format_address(address: Optional[dict]) -> Optional[str]:
    """{'freeform': '1 Main St', 'locality': 'Pasadena', 'region': 'US-CA', 'postcode': '91101-1234'}."""
    if not address:
        return None
    region = (address.get("region") or "").split("-")[-1]
    postcode = (address.get("postcode") or "")[:5]
    tail = " ".join(part for part in (region, postcode) if part)
    parts = [address.get("freeform"), address.get("locality"), tail]
    text = ", ".join(part.strip() for part in parts if part and part.strip())
    return text[:300] or None


def first(values: Optional[Sequence[str]], limit: int) -> Optional[str]:
    for value in values or ():
        if isinstance(value, str) and value.strip() and len(value.strip()) <= limit:
            return value.strip()
    return None


def to_record(row: dict) -> Optional[dict]:
    """One Overture row as an upload record, or None without a usable name."""
    name = " ".join((row.get("name") or "").split())[:200]
    if not name or not row.get("id"):
        return None
    confidence = row.get("confidence")
    return {
        "id": str(row["id"])[:100],
        "name": name,
        "address": format_address((row.get("addresses") or [None])[0]),
        "phone": first(row.get("phones"), 40),
        "website": first(row.get("websites"), 500),
        "email": first(row.get("emails"), 254),
        "taxonomy": (row.get("taxonomy") or "")[:60] or None,
        "confidence": round(confidence, 2) if isinstance(confidence, (int, float)) else None,
    }


def split_parts(records: List[dict], size: int = PART_SIZE) -> List[List[dict]]:
    return [records[start:start + size] for start in range(0, len(records), size)] or []


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def sql_path(path: Path) -> str:
    """A file path as a SQL string literal (a quote in a folder name must not end it)."""
    return "'" + path.as_posix().replace("'", "''") + "'"


def parse_release(text: str) -> str:
    if not re.fullmatch(RELEASE_PATTERN, text):
        raise argparse.ArgumentTypeError("release looks like 2026-11-18.0")
    return text


def cache_path(out: Path, release: str, region: str, bbox: tuple) -> Path:
    """One download per release, region and box: a different box is a different file."""
    box = hashlib.sha1(",".join(f"{value:.4f}" for value in bbox).encode()).hexdigest()[:8]
    return out / f"overture-{release}-{slug(region)}-{box}.parquet"


def latest_release() -> str:
    with urllib.request.urlopen(RELEASES_URL, timeout=30) as response:
        listing = response.read().decode("utf-8")
    releases = re.findall(rf"<Prefix>release/({RELEASE_PATTERN})/</Prefix>", listing)
    if not releases:
        raise SystemExit("Could not find an Overture release. Pass --release, e.g. 2026-11-18.0")
    return max(releases)


def parse_bbox(text: str) -> tuple:
    try:
        values = tuple(float(part) for part in text.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("bbox must be four numbers") from exc
    if len(values) != 4 or not (values[0] < values[2] and values[1] < values[3]):
        raise argparse.ArgumentTypeError("bbox is min_lon,min_lat,max_lon,max_lat")
    return values


def parse_types(text: str) -> List[str]:
    chosen = [part.strip() for part in text.split(",") if part.strip()]
    unknown = sorted(set(chosen) - set(TYPES))
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown types: {', '.join(unknown)}. Known: {', '.join(TYPES)}")
    return chosen


def download_area(con, release: str, bbox: tuple, cache: Path) -> None:
    source = f"s3://{BUCKET}/release/{release}/theme=places/type=place/*"
    min_lon, min_lat, max_lon, max_lat = bbox
    print(f"Downloading places from Overture {release} (once per area)...")
    # Written beside the cache and renamed when complete, so a stopped
    # download never leaves a broken file that later runs would trust.
    partial = cache.with_suffix(".partial")
    con.execute(f"""
        COPY (
            SELECT id, names.primary AS name, confidence, websites, emails, phones, addresses,
                   operating_status, basic_category, taxonomy.primary AS taxonomy
            FROM read_parquet('{source}')
            WHERE bbox.xmin BETWEEN {min_lon} AND {max_lon} AND bbox.ymin BETWEEN {min_lat} AND {max_lat}
        ) TO {sql_path(partial)} (FORMAT parquet)
    """)
    partial.replace(cache)


def extract(con, cache: Path, business_type: str, min_confidence: float) -> List[dict]:
    condition = type_condition(business_type).replace("taxonomy.primary", "taxonomy")
    cursor = con.execute(f"""
        SELECT id, name, addresses, phones, websites, emails, taxonomy, confidence
        FROM read_parquet({sql_path(cache)})
        WHERE coalesce(operating_status, 'open') = 'open' AND confidence >= ? AND ({condition})
        ORDER BY confidence DESC
    """, [min_confidence])
    columns = [column[0] for column in cursor.description]
    records = (to_record(dict(zip(columns, row))) for row in cursor.fetchall())
    return [record for record in records if record]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", default=DEFAULT_REGION, help="name shown on the import")
    parser.add_argument("--bbox", type=parse_bbox, default=DEFAULT_BBOX, help="min_lon,min_lat,max_lon,max_lat")
    parser.add_argument("--types", type=parse_types, default=TYPES, help="comma-separated; default all")
    parser.add_argument("--release", type=parse_release, help="Overture release, default the newest")
    parser.add_argument("--min-confidence", type=float, default=DEFAULT_MIN_CONFIDENCE)
    parser.add_argument("--out", type=Path, default=Path("lead-lists"))
    args = parser.parse_args(argv)

    try:
        import duckdb
    except ImportError:
        print("This needs DuckDB. Install it with:  pip install duckdb", file=sys.stderr)
        return 1

    release = args.release or latest_release()
    args.out.mkdir(parents=True, exist_ok=True)
    cache = cache_path(args.out, release, args.region, args.bbox)
    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2';")
    if not cache.exists():
        download_area(con, release, args.bbox, cache)

    for business_type in args.types:
        records = extract(con, cache, business_type, args.min_confidence)
        parts = split_parts(records)
        for number, part in enumerate(parts, start=1):
            name = f"{slug(args.region)}-{business_type}-part{number}of{len(parts)}.json"
            payload = {"format": FILE_FORMAT, "source": "overture", "release": release,
                       "region": args.region, "category": business_type,
                       "part": number, "parts": len(parts), "places": part}
            (args.out / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with_email = sum(1 for record in records if record["email"])
        print(f"{business_type:20} {len(records):6} places, {with_email:6} with an email, {len(parts)} file(s)")
    print(f"Files are in {args.out.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
