"""Parse lesotho-latest.osm.pbf and import named POIs into Khoebo Lesotho.

Usage:
    python parse_pbf.py                              # uses ./lesotho-latest.osm.pbf
    python parse_pbf.py path/to/lesotho-latest.osm.pbf

Requires: pip install osmium
Download: curl -L -o lesotho-latest.osm.pbf https://download.geofabrik.de/africa/lesotho-latest.osm.pbf
"""
import os
import sqlite3
import sys

import osmium

from app import DB, TOWNS, init_db

DEFAULT_PBF = "lesotho-latest.osm.pbf"

# Same category mapping as import_osm.py
OSM_CAT_MAP = {
    "restaurant": "Restaurants & Food", "cafe": "Restaurants & Food",
    "fast_food": "Restaurants & Food", "bar": "Restaurants & Food",
    "pub": "Restaurants & Food", "food_court": "Restaurants & Food",
    "ice_cream": "Restaurants & Food", "bakery": "Restaurants & Food",
    "butcher": "Restaurants & Food", "beverages": "Restaurants & Food",
    "hotel": "Hotels & Lodging", "guest_house": "Hotels & Lodging",
    "hostel": "Hotels & Lodging", "motel": "Hotels & Lodging",
    "lodge": "Hotels & Lodging", "camp_site": "Hotels & Lodging",
    "chalet": "Hotels & Lodging",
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
    "pharmacy": "Health", "clinic": "Health", "hospital": "Health",
    "dentist": "Health", "doctors": "Health", "veterinary": "Health",
    "optician": "Health", "physiotherapist": "Health", "laboratory": "Health",
    "bank": "Banks & Finance", "atm": "Banks & Finance",
    "bureau_de_change": "Banks & Finance", "insurance": "Banks & Finance",
    "financial": "Banks & Finance", "money_transfer": "Banks & Finance",
    "fuel": "Fuel & Transport", "taxi": "Fuel & Transport",
    "car_rental": "Fuel & Transport", "bus_station": "Fuel & Transport",
    "parking": "Fuel & Transport", "transport": "Fuel & Transport",
    "school": "Education", "college": "Education", "university": "Education",
    "kindergarten": "Education", "library": "Education",
    "language_school": "Education", "training": "Education",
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

TYPE_KEYS = ("amenity", "shop", "tourism", "office", "leisure",
             "healthcare", "craft", "man_made", "industrial")
DESC_KEYS = ("cuisine", "opening_hours", "operator", "brand",
             "description", "services", "products")


def classify(tags):
    for key in TYPE_KEYS:
        val = tags.get(key)
        if val:
            return OSM_CAT_MAP.get(val, "Other"), val
    return "Other", ""


def pick_town(tags):
    for k in ("addr:city", "addr:town", "addr:village", "addr:suburb"):
        c = tags.get(k)
        if not c:
            continue
        low = c.lower()
        for t in TOWNS:
            if t.lower() == low or t.lower() in low:
                return t
    return "Other"


def build_address(tags):
    parts = [tags.get("addr:housenumber"), tags.get("addr:street"),
             tags.get("addr:suburb"),
             tags.get("addr:city") or tags.get("addr:town") or tags.get("addr:village")]
    return ", ".join(p for p in parts if p).strip()


def build_description(tags, subtype, town):
    bits = []
    for k in DESC_KEYS:
        v = tags.get(k)
        if v:
            bits.append(f"{k.replace('_', ' ').capitalize()}: {v}")
    return ("; ".join(bits) or f"{subtype or 'Place'} in {town}")[:300]


class PoiHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.rows = []

    def _add(self, obj, lat, lng):
        tags = dict(obj.tags)
        name = (tags.get("name") or tags.get("name:en") or "").strip()
        if not name:
            return
        category, subtype = classify(tags)
        town = pick_town(tags)
        phone = (tags.get("phone") or tags.get("contact:phone") or "").strip()
        email = (tags.get("email") or tags.get("contact:email") or "").strip()
        website = (tags.get("website") or tags.get("contact:website") or "").strip()
        self.rows.append({
            "name": name[:120],
            "category": category,
            "description": build_description(tags, subtype, town),
            "town": town,
            "address": build_address(tags),
            "phone": phone,
            "email": email,
            "website": website,
            "latitude": lat,
            "longitude": lng,
            "osm_id": f"{'node' if obj.is_node() else 'way'}/{obj.id}",
        })

    def node(self, n):
        if n.location.valid():
            self._add(n, n.location.lat, n.location.lon)

    def way(self, w):
        # Compute centroid from referenced node locations
        lats, lngs = [], []
        for nd in w.nodes:
            if nd.location.valid():
                lats.append(nd.location.lat)
                lngs.append(nd.location.lon)
        if lats:
            self._add(w, sum(lats) / len(lats), sum(lngs) / len(lngs))


def import_pbf(path):
    if not os.path.exists(path):
        print(f"File not found: {path}")
        print("Download: curl -L -o lesotho-latest.osm.pbf "
              "https://download.geofabrik.de/africa/lesotho-latest.osm.pbf")
        sys.exit(1)

    print(f"Parsing {path} ...")
    handler = PoiHandler()
    handler.apply_file(path, locations=True)

    init_db()
    con = sqlite3.connect(DB)
    inserted = dup = 0
    for row in handler.rows:
        try:
            con.execute(
                "INSERT INTO businesses"
                "(name,category,description,town,address,phone,email,website,"
                " latitude,longitude,source,osm_id,status)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'osm_pbf',?,'pending')",
                (row["name"], row["category"], row["description"], row["town"],
                 row["address"], row["phone"], row["email"], row["website"],
                 row["latitude"], row["longitude"], row["osm_id"]),
            )
            inserted += 1
        except sqlite3.IntegrityError:
            dup += 1
        except sqlite3.Error as e:
            print("db error:", e)

    con.commit()
    total = con.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
    con.close()

    print(f"Inserted {inserted}, duplicates {dup}, total rows {total}")
    print("Rows added as 'pending'. Review at /admin.")


if __name__ == "__main__":
    import_pbf(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PBF)