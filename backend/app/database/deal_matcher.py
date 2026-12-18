"""Deterministic marketplace deal-alert matching helpers for Rusti AI Calling."""

from dataclasses import dataclass
import re

_CITY_ALIASES: dict[str, str] = {
    "bangalore": "bengaluru",
    "bengaluru": "bengaluru",
    "blr": "bengaluru",
    "bombay": "mumbai",
    "mumbai": "mumbai",
    "madras": "chennai",
    "chennai": "chennai",
    "calcutta": "kolkata",
    "kolkata": "kolkata",
    "gurgaon": "gurugram",
    "gurugram": "gurugram",
    "poona": "pune",
    "pune": "pune",
    "mysore": "mysuru",
    "mysuru": "mysuru",
    "cochin": "kochi",
    "kochi": "kochi",
    "trivandrum": "thiruvananthapuram",
    "thiruvananthapuram": "thiruvananthapuram",
    "new delhi": "delhi",
    "delhi": "delhi",
}

_STOP_WORDS = {
    "a",
    "an",
    "the",
    "in",
    "at",
    "on",
    "for",
    "of",
    "to",
    "from",
    "with",
    "under",
    "below",
    "less",
    "than",
    "max",
    "upto",
    "up",
    "around",
    "near",
    "rs",
    "inr",
    "rupee",
    "rupees",
    "price",
    "drop",
    "drops",
    "alert",
    "call",
    "me",
    "when",
    "if",
    "any",
    "some",
    "new",
    "good",
    "available",
    "listing",
    "listings",
    "comes",
    "come",
}

_GENERIC_SYNONYMS: dict[str, set[str]] = {
    "phone": {
        "phone",
        "phones",
        "mobile",
        "mobiles",
        "smartphone",
        "smartphones",
        "iphone",
        "android",
        "samsung",
        "oneplus",
        "xiaomi",
        "redmi",
        "realme",
        "vivo",
        "oppo",
        "pixel",
    },
    "mobile": {
        "mobile",
        "mobiles",
        "phone",
        "phones",
        "smartphone",
        "smartphones",
        "iphone",
        "android",
        "samsung",
        "oneplus",
        "xiaomi",
        "redmi",
        "realme",
        "vivo",
        "oppo",
        "pixel",
    },
    "mobiles": {
        "mobile",
        "mobiles",
        "phone",
        "phones",
        "smartphone",
        "smartphones",
        "iphone",
        "android",
        "samsung",
        "oneplus",
        "xiaomi",
        "redmi",
        "realme",
        "vivo",
        "oppo",
        "pixel",
    },
    "smartphone": {
        "smartphone",
        "smartphones",
        "mobile",
        "mobiles",
        "phone",
        "phones",
        "iphone",
        "samsung",
        "oneplus",
        "pixel",
    },
    "bike": {
        "bike",
        "bikes",
        "motorcycle",
        "motorcycles",
        "scooter",
        "scooters",
        "scooty",
        "activa",
        "enfield",
        "bullet",
        "pulsar",
        "apache",
        "yamaha",
        "ktm",
    },
    "bikes": {
        "bike",
        "bikes",
        "motorcycle",
        "motorcycles",
        "scooter",
        "scooters",
        "scooty",
        "activa",
        "enfield",
        "bullet",
        "pulsar",
        "apache",
        "yamaha",
        "ktm",
    },
    "scooter": {"scooter", "scooters", "scooty", "activa", "jupiter", "access", "vespa"},
    "scooty": {"scooty", "scooter", "scooters", "activa", "jupiter", "access", "vespa"},
    "car": {
        "car",
        "cars",
        "sedan",
        "suv",
        "hatchback",
        "swift",
        "creta",
        "baleno",
        "i20",
        "nexon",
        "innova",
        "fortuner",
        "maruti",
        "hyundai",
        "tata",
    },
    "cars": {
        "car",
        "cars",
        "sedan",
        "suv",
        "hatchback",
        "swift",
        "creta",
        "baleno",
        "i20",
        "nexon",
        "innova",
        "fortuner",
        "maruti",
        "hyundai",
        "tata",
    },
    "laptop": {
        "laptop",
        "laptops",
        "notebook",
        "macbook",
        "thinkpad",
        "ideapad",
        "inspiron",
        "pavilion",
    },
    "laptops": {
        "laptop",
        "laptops",
        "notebook",
        "macbook",
        "thinkpad",
        "ideapad",
        "inspiron",
        "pavilion",
    },
    "tv": {"tv", "tvs", "television", "oled", "qled", "bravia"},
    "television": {"television", "tv", "tvs", "oled", "qled", "bravia"},
    "fridge": {"fridge", "fridges", "refrigerator", "refrigerators", "freezer"},
    "refrigerator": {"refrigerator", "refrigerators", "fridge", "fridges", "freezer"},
    "ac": {"ac", "aircon", "conditioner"},
    "sofa": {"sofa", "sofas", "couch", "couches", "settee", "recliner"},
    "couch": {"couch", "couches", "sofa", "sofas", "settee"},
    "flat": {"flat", "flats", "apartment", "apartments", "bhk", "1bhk", "2bhk", "3bhk"},
    "apartment": {"apartment", "apartments", "flat", "flats", "bhk", "1bhk", "2bhk", "3bhk"},
    "house": {"house", "houses", "villa", "home", "flat", "bhk"},
}


@dataclass(frozen=True)
class ListingMatchCandidate:
    """Normalized product attributes extracted from a Rusti catalog event."""

    title: str
    description: str = ""
    brand: str = ""
    category_slug: str = ""
    category_name: str = ""
    location: str = ""
    price: float = 0.0


def normalize_city_name(value: str | None) -> str:
    """Normalize Indian city aliases (e.g. Bangalore -> bengaluru)."""
    cleaned = " ".join(re.findall(r"[a-z0-9]+", (value or "").lower()))
    if not cleaned:
        return ""
    return _CITY_ALIASES.get(cleaned, cleaned)


def _tokenize_normalized(text: str | None) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [_CITY_ALIASES.get(tok, tok) for tok in tokens]


def _token_matches_haystack(token: str, haystack_tokens: set[str]) -> bool:
    if token in haystack_tokens:
        return True
    synonyms = _GENERIC_SYNONYMS.get(token)
    if synonyms and (synonyms & haystack_tokens):
        return True
    if len(token) >= 4:
        for word in haystack_tokens:
            if word.startswith(token) or (token.startswith(word) and len(word) >= 4):
                return True
    return False


def alert_matches_listing(
    *,
    alert_query: str,
    alert_category_slug: str | None,
    alert_location: str | None,
    alert_max_price: float | None,
    listing: ListingMatchCandidate,
) -> bool:
    """Return True when an active buyer deal alert matches a newly posted or discounted listing."""
    if alert_max_price is not None and listing.price > float(alert_max_price):
        return False

    listing_cat_slug = (listing.category_slug or "").strip().lower()
    listing_cat_name = (listing.category_name or "").strip().lower()
    if alert_category_slug and alert_category_slug.strip():
        target_cat = alert_category_slug.strip().lower()
        cat_haystack = f"{listing_cat_slug} {listing_cat_name}".strip()
        if cat_haystack and target_cat not in cat_haystack and listing_cat_slug not in target_cat:
            return False

    location_tokens = set(_tokenize_normalized(f"{listing.location} {listing.title} {listing.description}"))
    if alert_location and alert_location.strip():
        norm_alert_loc = normalize_city_name(alert_location)
        alert_loc_tokens = [tok for tok in _tokenize_normalized(norm_alert_loc) if tok not in _STOP_WORDS]
        if alert_loc_tokens and not all(tok in location_tokens for tok in alert_loc_tokens):
            return False

    haystack_text = " ".join(
        part
        for part in (
            listing.title,
            listing.description,
            listing.brand,
            listing.category_name,
            listing.category_slug,
            listing.location,
        )
        if part
    )
    haystack_tokens = set(_tokenize_normalized(haystack_text))
    if not haystack_tokens:
        return False

    query_tokens = [tok for tok in _tokenize_normalized(alert_query) if tok not in _STOP_WORDS]
    if not query_tokens:
        # Category-only or location-only alert matches any item passing category/location/price above.
        return bool(alert_category_slug or alert_location or alert_max_price is not None)

    return all(_token_matches_haystack(tok, haystack_tokens) for tok in query_tokens)
