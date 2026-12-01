"""
Free business lists: places from the Overture Maps open dataset, as prospects.

The dataset is far too big to query from this server, so a script run on a
computer (extract_overture_places.py) cuts out one area and business type and
writes a file, and the scanner screen uploads that file here. The file comes
from outside, so every record is checked: lengths, types, and a business type
the scanner knows. Nothing here sends email or starts a sequence.
"""
from typing import Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, Field

from ..models.prospect import BusinessCategory, ProspectCreate
from .maps_import import _website, dedupe, site_key
from .prospect_quality import SENDABLE_GRADES, grade_email, normalize_phone

FILE_FORMAT = "pac-open-places/1"
SOURCE = "overture"
# How an address printed in the listing is labelled among a prospect's emails.
EMAIL_SOURCE = "overture listing"
EMAIL_CONFIDENCE = 70
# Listing emails that may become the contact: on the business's own domain.
LISTING_CONTACT_GRADES = frozenset(SENDABLE_GRADES) - {"free_mail"}
# One upload; the script splits bigger lists into parts of this size.
MAX_PLACES_PER_UPLOAD = 5000


class OpenPlace(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=200)
    address: Optional[str] = Field(None, max_length=300)
    phone: Optional[str] = Field(None, max_length=40)
    website: Optional[str] = Field(None, max_length=500)
    email: Optional[str] = Field(None, max_length=254)
    taxonomy: Optional[str] = Field(None, max_length=60)
    confidence: Optional[float] = Field(None, ge=0, le=1)


class OpenPlacesUpload(BaseModel):
    format: Literal["pac-open-places/1"]
    source: Literal["overture"]
    release: str = Field(..., min_length=1, max_length=40)
    region: str = Field(..., min_length=2, max_length=120)
    category: BusinessCategory
    part: int = Field(1, ge=1, le=1000)
    parts: int = Field(1, ge=1, le=1000)
    places: List[OpenPlace] = Field(..., min_length=1, max_length=MAX_PLACES_PER_UPLOAD)


def display_phone(phone: Optional[str]) -> Optional[str]:
    """+12135550100 becomes (213) 555-0100, like numbers saved from Google."""
    dialable = normalize_phone(phone)
    if not dialable:
        return None
    digits = dialable[2:]
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def place_to_prospect(place: OpenPlace, category: BusinessCategory) -> Optional[ProspectCreate]:
    name = " ".join(place.name.split())
    if not name:
        return None
    return ProspectCreate(
        business_name=name,
        business_category=category,
        address=" ".join(place.address.split()) if place.address else None,
        phone=display_phone(place.phone),
        website=_website(place.website),
        place_id=f"{SOURCE}:{place.id}",
        business_status="OPERATIONAL",
        types=[place.taxonomy] if place.taxonomy else [],
    )


def email_fields(place: OpenPlace, prospect: ProspectCreate) -> Dict:
    """
    The listing's own email, graded like one read off the website. It becomes
    the contact only when that grade may be sent to; otherwise it is kept for
    a person to judge.
    """
    if not place.email:
        return {}
    address = place.email.strip().lower()
    domain = site_key(prospect.website)
    grade = grade_email(address, domain, EMAIL_SOURCE)
    if grade == "invalid":
        return {}
    fields: Dict = {"found_emails": [{"email": address, "source": EMAIL_SOURCE,
                                      "confidence": EMAIL_CONFIDENCE, "grade": grade}]}
    # A directory listing is weaker than the business's own site: only an
    # address on the business's own web domain becomes the contact. Without
    # one (no site, or only a Facebook page) the domain cannot be checked,
    # and a free-mail address waits for the website read to confirm it.
    if domain and grade in LISTING_CONTACT_GRADES:
        fields.update(contact_email=address, email_quality=grade)
    return fields


def new_places(upload: OpenPlacesUpload, known_place_ids: set, known_phones: set, known_sites: set
               ) -> Tuple[List[Tuple[ProspectCreate, Dict]], Dict[str, int]]:
    """The places not already saved, each with its email fields."""
    fresh, counts = dedupe(upload.places, lambda place: place_to_prospect(place, upload.category),
                           known_place_ids, known_phones, known_sites, need_both=True)
    return [(prospect, email_fields(place, prospect)) for place, prospect in fresh], counts
