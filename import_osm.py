"""Import Lesotho OpenStreetMap POI export into Khoebo Lesotho.

Usage:
    python import_osm.py                    # uses ./hotosm_lso_points_of_interest_osm.geojson
    python import_osm.py path/to/file.geojson

Download the source first (GeoJSON, ~1MB):
    curl -L -o osm.zip https://production-raw-data-api.s3.amazonaws.com/ISO3/LSO/points_of_interest/hotosm_lso_points_of_interest_osm_geojson.zip
    unzip osm.zip

Data: OpenStreetMap contributors, via Humanitarian Data Exchange (HDX).
OSM data is crowd-sourced and NOT exhaustive; coverage is best in urban areas.
"""
import json
import os
import sqlite3
import sys

from app import DB, TOWNS, init_db

DEFAULT_FILE = "hotosm_lso_points_of_interest_osm.geojson"

# OSM amenity/shop/tourism/leisure/man_made value -> Khoebo category
OSM_CAT_MAP = {
    # Restaurants & Food
    "restaurant": "Restaurants & Food", "cafe": "Restaurants & Food",
    "fast_food": "Restaurants & Food", "bar": "Restaurants & Food",
    "pub": "Restaurants & Food", "food_court": "Restaurants & Food",
    "ice_cream": "Restaurants & Food", "bakery": "Restaurants & Food",
    "butcher": "Restaurants & Food", "beverages": "Restaurants & Food",
    # Hotels & Lodging
    "hotel": "Hotels & Lodging", "guest_house": "Hotels & Lodging",
    "hostel": "Hotels & Lodging", "motel": "Hotels & Lodging",
    "lodge": "Hotels & Lodging", "camp_site": "Hotels & Lodging",
    "chalet": "Hotels & Lodging",
    # Shops
    "supermarket": "Shops", "convenience": "Shops", "greengrocer": "Shops",
    "clothes": "Shops", "shoes": "Shops", "electronics": "Shops",
    "mobile_phone": "Shops", "hardware": "Shops", "furniture": "Shops",
    "jewelry": "Shops", "books": "Shops", "stationery": "Shops",
    "copyshop": "Shops", "tailor": "Shops", "kiosk": "Shops",
    "general": "Shops", "variety_store": "Shops", "department_store": "Shops",
    "marketplace": "Shops", "car": "Shops", "car_repair": "Shops",
    "car_parts": "Shops", "bicycle": "Shops", "doityourself": "Shops",
    "paint": "Shops", "florist": "Shops", "toys": "Shops", "gift": "Shops",
    "alcohol": "Shops", "wine": "Shops", "tobacco": "Shops",
    # Health
    "pharmacy": "Health", "clinic": "Health", "hospital": "Health",
    "dentist": "Health", "doctors": "Health", "veterinary": "Health",
    "optician": "Health", "physiotherapist": "Health", "laboratory": "Health",
    # Banks & Finance
    "bank": "Banks & Finance", "atm": "Banks & Finance",
    "bureau_de_change": "Banks & Finance", "insurance": "Banks & Finance",
    "financial": "Banks & Finance", "money_transfer": "Banks & Finance",
    # Fuel & Transport
    "fuel": "Fuel & Transport", "taxi": "Fuel & Transport",
    "car_rental": "Fuel & Transport", "bus_station": "Fuel & Transport",
    "parking": "Fuel & Transport", "transport": "Fuel & Transport",
    # Education
    "school": "Education", "college": "Education", "university": "Education",
    "kindergarten": "Education", "library": "Education",
    "language_school": "Education", "training": "Education",
    # Services
    "hairdresser": "Services", "beauty": "Services", "laundry": "Services",
    "dry_cleaning": "Services", "lawyer": "Services", "accountant": "Services",
    "estate_agent": "Services", "travel_agency": "Services",
    "post_office": "Services", "courthouse": "Services", "police": "Services",
    "fire_station": "Services", "townhall": "Services",
    "community_centre": "Services", "place_of_worship": "Services",
    "telecommunication": "Services", "internet_cafe": "Services",
    "photo": "Services", "funeral_directors": "Services",
    "plumber": "Services", "electrician": "Services", "builder": "Services",
    "carpenter": "Services", "painter": "Services", "roofer": "Services",
    "gym": "Services", "sports_centre": "Services",
    "swimming_pool": "Services", "studio": "Services",
}

# Tag keys that identify the primary business/POI type, in priority order
TYPE_KEYS = ("amenity", "shop", "tourism", "office", "leisure",
             "craft", "healthcare", "man_made", "industrial")

# Tags worth copying into the description if present
DESC_KEYS = ("cuisine", "opening_hours", "operator", "brand",
             "description", "services", "products")


def classify(tags):
    """Return (category, subtype) from OSM tags."""
    for key in TYPE_KEYS:
        val = tags.get(key)
        if val:
            cat = OSM_CAT_MAP.get(val, "Other")
            return cat, val
    # Some POIs only carry an office=* or craft=* style tag
    for key in ("office", "craft"):
        if tags.get(key):
            return "Services", tags[key]
    return "Other", ""


def pick_town(tags, fallback_city=""):
    """Choose a town from TOWNS, using addr:city/town/village then fallback."""
    candidates = [
        tags.get("addr:city"), tags.get("addr:town"),
        tags.get("addr:village"), tags.get("addr:suburb"),
        fallback_city,
    ]
    for c in candidates:
        if not c:
            continue
        low = c.lower()
        for t in TOWNS:
            if t.lower() == low or t.lower() in low:
                return t
    return "Other"


def build_address(tags):
    parts = [
        tags.get("addr:housenumber"),
        tags.get("addr:street"),
        tags.get("addr:suburb"),
        tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village"),
    ]
    return ", ".join(p for p in parts if p).strip()


def build_description(tags):
    bits = []
    for k in DESC_KEYS:
        v = tags.get(k)
        if v:
            bits.append(f"{k.replace('_', ' ').capitalize()}: {v}")
    return "; ".join(bits)[:300]


def extract(feature):
    """Turn one GeoJSON feature into a row dict, or None if unusable."""
    geom = feature.get("geometry") or {}
    props = feature.get("properties") or {}
    tags = props.get("tags") if isinstance(props.get("tags"), dict) else props

    name = (tags.get("name") or tags.get("name:en") or
            props.get("name") or props.get("name_en") or "").strip()
    if not name:
        return None  # unnamed POIs are not useful for a directory

    osm_id = props.get("osm_id") or props.get("id") or feature.get("id")
    osm_type = props.get("osm_type") or feature.get("type") or ""
    if osm_id is None:
        return None
    osm_id = str(osm_id)

    lat = lng = None
    if geom.get("type") == "Point":
        coords = geom.get("coordinates") or []
        if len(coords) >= 2:
            lng, lat = coords[0], coords[1]
    elif geom.get("type") == "Polygon":
        ring = (geom.get("coordinates") or [[]])[0]
        if ring:
            lng = sum(p[0] for p in ring) / len(ring)
            lat = sum(p[1] for p in ring) / len(ring)
    # Fall back to property-encoded coords if geometry was missing
    if lat is None:
        try:
            lat = float(props.get("lat") or props.get("latitude"))
            lng = float(props.get("lon") or props.get("lng") or props.get("longitude"))
        except (TypeError, ValueError):
            lat = lng = None

    category, subtype = classify(tags)
    town = pick_town(tags)

    # Phone/email are rare in OSM but sometimes present
    phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
    email = (tags.get("email") or tags.get("contact:email") or "").strip()
    website = (tags.get("website") or tags.get("contact:website") or "").strip()

    return {
        "name": name[:120],
        "category": category,
        "description": build_description(tags) or f"{subtype or category} in {town}",
        "town": town,
        "address": build_address(tags),
        "phone": phone,
        "email": email,
        "website": website,
        "latitude": lat,
        "longitude": lng,
        "osm_id": f"{osm_type}/{osm_id}",
    }


def import_file(path, approved=True):
    if not os.path.exists(path):
        print(f"File not found: {path}")
        print("Download it first:")
        print("  curl -L -o osm.zip https://production-raw-data-api.s3.amazonaws.com/ISO3/LSO/points_of_interest/hotosm_lso_points_of_interest_osm_geojson.zip")
        print("  unzip osm.zip")
        sys.exit(1)

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    features = data.get("features") if isinstance(data, dict) else data
    if not features:
        print("No features found in file.")
        sys.exit(1)

    init_db()
    con = sqlite3.connect(DB)
    status = "approved" if approved else "pending"
    inserted = skipped = dup = 0

    for feat in features:
        row = extract(feat)
        if not row:
            skipped += 1
            continue
        try:
            con.execute(
                "INSERT INTO businesses"
                "(name,category,description,town,address,phone,email,website,"
                " latitude,longitude,source,osm_id,status)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'osm',?,?)",
                (row["name"], row["category"], row["description"], row["town"],
                 row["address"], row["phone"], row["email"], row["website"],
                 row["latitude"], row["longitude"], row["osm_id"], status),
            )
            inserted += 1
        except sqlite3.IntegrityError:
            dup += 1  # osm_id already present
        except sqlite3.Error as e:
            print("db error:", e)

    con.commit()

    total = con.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
    by_cat = con.execute(
        "SELECT category, COUNT(*) FROM businesses WHERE source='osm' "
        "GROUP BY category ORDER BY 2 DESC"
    ).fetchall()
    con.close()

    print(f"Inserted {inserted}, duplicates {dup}, unnamed skipped {skipped}")
    print(f"Total rows in businesses: {total}")
    if by_cat:
        print("OSM rows by category:")
        for cat, n in by_cat:
            print(f"  {cat:22s} {n}")
    print(f"Rows added as '{status}'. Review at /admin if pending.")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_FILE
    import_file(path)