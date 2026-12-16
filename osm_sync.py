# osm_sync.py — silent background OSM sync for Khoebo Lesotho
import os, sqlite3, time, logging, threading, re
from datetime import datetime, timezone

import requests

log = logging.getLogger("khoebo.osm")

# ---------- config ----------
DB_PATH          = os.environ.get("DB_PATH", "directory.db")
OVERPASS_URL     = os.environ.get("OVERPASS_URL", "https://overpass-api.de/api/interpreter")
OVERPASS_TIMEOUT = int(os.environ.get("OVERPASS_TIMEOUT", "90"))
SYNC_INTERVAL    = int(os.environ.get("OSM_SYNC_INTERVAL", str(24 * 3600)))
SYNC_ON_START    = os.environ.get("OSM_SYNC_ON_START", "0").lower() in ("1", "true", "yes")
BBOX             = os.environ.get("OSM_BBOX", "-30.7,27.0,-28.5,29.5")
LOCK_FILE        = os.environ.get("OSM_LOCK_FILE", "/tmp/khoebo-osm.lock")

CATEGORY_MAP = {
    "amenity=restaurant":  "Restaurants & Food",
    "amenity=cafe":        "Restaurants & Food",
    "amenity=fast_food":   "Restaurants & Food",
    "amenity=food_court":  "Restaurants & Food",
    "amenity=pub":         "Restaurants & Food",
    "amenity=bar":         "Restaurants & Food",
    "shop=bakery":         "Restaurants & Food",
    "shop=butcher":        "Restaurants & Food",
    "shop=greengrocer":    "Restaurants & Food",
    "shop=supermarket":    "Shops",
    "shop=convenience":    "Shops",
    "tourism=hotel":       "Hotels & Lodging",
    "tourism=motel":       "Hotels & Lodging",
    "tourism=guest_house": "Hotels & Lodging",
    "tourism=hostel":      "Hotels & Lodging",
    "tourism=chalet":      "Hotels & Lodging",
    "amenity=pharmacy":    "Health",
    "amenity=hospital":    "Health",
    "amenity=clinic":      "Health",
    "amenity=doctors":     "Health",
    "amenity=dentist":     "Health",
    "healthcare=*":        "Health",
    "amenity=bank":        "Banks & Finance",
    "amenity=atm":         "Banks & Finance",
    "amenity=bureau_de_change": "Banks & Finance",
    "amenity=fuel":        "Fuel & Transport",
    "amenity=bus_station": "Fuel & Transport",
    "amenity=car_rental":  "Fuel & Transport",
    "amenity=car_wash":    "Fuel & Transport",
    "shop=car_repair":     "Fuel & Transport",
    "amenity=school":      "Education",
    "amenity=college":     "Education",
    "amenity=university":  "Education",
    "amenity=library":     "Education",
    "amenity=post_office": "Services",
    "amenity=police":      "Services",
    "office=*":            "Services",
    "craft=*":             "Services",
    "shop=*":              "Shops",
}
QUERY_KEYS = ["amenity", "shop", "tourism", "healthcare", "office", "craft"]

def _map_category(tags):
    for key in QUERY_KEYS:
        val = tags.get(key)
        if not val:
            continue
        for cand in (f"{key}={val}", f"{key}=*"):
            if cand in CATEGORY_MAP:
                return CATEGORY_MAP[cand]
    return None

def _clean(s, maxlen=200):
    if not s: return ""
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s[:maxlen]

def _phone(tags):   return _clean(tags.get("phone") or tags.get("contact:phone"), 40)
def _email(tags):   return _clean(tags.get("email") or tags.get("contact:email"), 120)
def _website(tags):
    w = tags.get("website") or tags.get("contact:website") or ""
    if w and not w.startswith(("http://", "https://")):
        w = "http://" + w
    return _clean(w, 200)

def _address(tags):
    parts = [tags.get("addr:housenumber"), tags.get("addr:street"),
             tags.get("addr:suburb"), tags.get("addr:city")]
    return _clean(", ".join(p for p in parts if p), 200)

def _town(tags):
    return _clean(tags.get("addr:city") or tags.get("addr:town"), 60) or "Other"

def _overpass_query():
    key_filters = "".join(f'  nwr["{k}"]({BBOX});\n' for k in QUERY_KEYS)
    return f"[out:json][timeout:{OVERPASS_TIMEOUT}];\n(\n{key_filters});\nout center tags;\n"

def _fetch():
    resp = requests.post(
        OVERPASS_URL,
        data={"data": _overpass_query()},
        timeout=OVERPASS_TIMEOUT + 10,
        headers={"User-Agent": "KhoeboLesothoSync/1.0"},
    )
    resp.raise_for_status()
    return resp.json().get("elements", [])

def _upsert(elements, conn):
    inserted = skipped = 0
    for el in elements:
        tags = el.get("tags") or {}
        name = _clean(tags.get("name"), 120)
        if not name:
            skipped += 1; continue
        cat = _map_category(tags)
        if not cat:
            skipped += 1; continue
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        osm_id = f"{el.get('type')}/{el.get('id')}"
        try:
            cur = conn.execute("""
                INSERT OR IGNORE INTO businesses
                  (name, category, description, town, address, phone, email,
                   website, latitude, longitude, source, osm_id, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,'osm',?,'pending')
            """, (
                name, cat, _clean(tags.get("description"), 500),
                _town(tags), _address(tags), _phone(tags), _email(tags),
                _website(tags),
                float(lat) if lat else None,
                float(lon) if lon else None,
                osm_id,
            ))
            if cur.rowcount: inserted += 1
            else: skipped += 1
        except sqlite3.Error as e:
            log.warning("osm row failed osm_id=%s: %s", osm_id, e)
            skipped += 1
    conn.commit()
    return inserted, skipped

def _record(conn, fetched, inserted, skipped, error):
    try:
        conn.execute("INSERT INTO sync_runs(source,fetched,inserted,skipped,error) "
                     "VALUES('osm',?,?,?,?)",
                     (fetched, inserted, skipped, error))
        conn.commit()
    except Exception:
        log.exception("sync_runs record failed")

def sync_once():
    """One full cycle. Never raises. Returns (inserted, skipped)."""
    started = time.time()
    conn = None
    try:
        elements = _fetch()
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        inserted, skipped = _upsert(elements, conn)
        _record(conn, len(elements), inserted, skipped, None)
        log.info("osm sync done: fetched=%d inserted=%d skipped=%d in %.1fs",
                 len(elements), inserted, skipped, time.time() - started)
        return inserted, skipped
    except Exception as e:
        log.warning("osm sync failed (silent): %s", e)
        if conn:
            _record(conn, 0, 0, 0, str(e)[:200])
        return 0, 0
    finally:
        if conn:
            try: conn.close()
            except Exception: pass

# ---------- background thread ----------
_thread = None
_stop = threading.Event()

def _acquire_lock():
    try:
        import fcntl
    except ImportError:
        return None  # Windows: no lock
    try:
        f = open(LOCK_FILE, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except (BlockingIOError, OSError):
        try: f.close()
        except Exception: pass
        return None

def _loop():
    lock = _acquire_lock()
    if lock is None and os.name != "nt":
        log.info("osm sync: another worker holds the lock, skipping thread")
        return
    try:
        if SYNC_ON_START:
            sync_once()
        while not _stop.wait(SYNC_INTERVAL):
            try:
                sync_once()
            except Exception:
                log.exception("unexpected osm loop error")
    finally:
        if lock:
            try: lock.close()
            except Exception: pass

def start_background_sync():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="osm-sync", daemon=True)
    _thread.start()
    log.info("osm background sync started (interval=%ds)", SYNC_INTERVAL)

def stop_background_sync():
    _stop.set()
    if _thread:
        _thread.join(timeout=5)