"""Import Lesotho places from Overture Maps (free open data) into Khoebo Lesotho.
  pip install overturemaps
  python import_overture.py                  download the latest release, import as 'pending' (approve in /admin)
  python import_overture.py --approve        import straight to live
  python import_overture.py --file x.jsonl   reuse an already downloaded file
  python import_overture.py --min-confidence 0.7
Skips places already in your database (same phone, same website, or same name within 150 m)."""
import argparse, json, math, re, shutil, sqlite3, subprocess, sys
from urllib.parse import urlparse
from app import DB, init_db

import ssl
ssl._create_default_https_context = ssl._create_unverified_context

BBOX = "27.0,-30.7,29.5,-28.5"  # west,south,east,north box around Lesotho; places in South Africa are filtered out
TOWNS = {"Maseru": (-29.31, 27.48), "Teyateyaneng": (-29.15, 27.75), "Leribe": (-28.87, 28.05), "Mafeteng": (-29.82, 27.24),
         "Mohale's Hoek": (-30.15, 27.47), "Quthing": (-30.40, 27.70), "Qacha's Nek": (-30.12, 28.68),
         "Mokhotlong": (-29.29, 29.07), "Thaba-Tseka": (-29.52, 28.61), "Butha-Buthe": (-28.77, 28.25), "Roma": (-29.45, 27.72)}
CATS = [("Health", "pharmacy clinic hospital doctor dentist medical health veterinar optic"),
        ("Restaurants & Food", "restaurant cafe coffee bar pub bakery fast_food pizza diner food catering"),
        ("Hotels & Lodging", "hotel lodge guest hostel motel resort bed_and_breakfast accommodation campground"),
        ("Banks & Finance", "bank atm insurance financial credit"),
        ("Fuel & Transport", "gas_station fuel car_ auto taxi transport garage mechanic"),
        ("Education", "school college university education kindergarten training"),
        ("Shops", "store shop market retail supermarket butcher grocery clothing hardware")]

def j(v):
    try: return json.loads(v) if isinstance(v, str) else v
    except ValueError: return None

def hav(a, b, c, d):
    p = math.pi / 180
    x = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 12742000 * math.asin(math.sqrt(x))

norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
def tail(p):
    d = re.sub(r"\D", "", p or ""); return d[-8:] if len(d) >= 8 else None
def host(u): return urlparse(u if "//" in (u or "") else "//" + (u or "")).netloc.replace("www.", "").lower()

def category(c):
    c = (c or "").lower()
    for name, words in CATS:
        if any(w in c for w in words.split()): return name
    return "Other"

def town(addr_locality, lat, lng):
    for t in TOWNS:
        if addr_locality and t.lower() in addr_locality.lower(): return t
    best = min(TOWNS, key=lambda t: hav(lat, lng, *TOWNS[t]))
    return best if hav(lat, lng, *TOWNS[best]) < 25000 else "Other"

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--file"); ap.add_argument("--approve", action="store_true")
    ap.add_argument("--min-confidence", type=float, default=0.6); a = ap.parse_args()
    init_db(); path = a.file
    if not path:
        exe = shutil.which("overturemaps") or sys.exit("Run: pip install overturemaps")
        path = "lesotho_places.jsonl"
        subprocess.run([exe, "download", f"--bbox={BBOX}", "-t", "place", "-f", "geojsonseq", "-o", path], check=True)
    con = sqlite3.connect(DB); con.row_factory = sqlite3.Row
    have = [(norm(r["name"]), r["latitude"], r["longitude"]) for r in con.execute("SELECT name,latitude,longitude FROM businesses")]
    phones = {tail(r[0]) for r in con.execute("SELECT phone FROM businesses") if tail(r[0])}
    hosts = {host(r[0]) for r in con.execute("SELECT website FROM businesses") if r[0]}
    n = dup = other = low = 0
    for line in open(path, encoding="utf-8"):
        line = line.strip().lstrip("\x1e")
        if not line: continue
        f = json.loads(line); p = f.get("properties", {}); lng, lat = f["geometry"]["coordinates"][:2]
        name = (j(p.get("names")) or {}).get("primary")
        addrs = [x for x in (j(p.get("addresses")) or []) if x]
        ph = (j(p.get("phones")) or [""])[0] or ""; web = (j(p.get("websites")) or [""])[0] or ""
        mail = (j(p.get("emails")) or [""])[0] or ""
        countries = {x.get("country") for x in addrs if x.get("country")}
        if not name or not (27.0 <= lng <= 29.5 and -30.7 <= lat <= -28.5): continue
        if (countries and "LS" not in countries) or (not countries and "+266" not in ph): other += 1; continue
        if (p.get("confidence") or 0) < a.min_confidence: low += 1; continue
        k = norm(name)
        if (tail(ph) and tail(ph) in phones) or (host(web) and host(web) in hosts) or \
           any(k == h[0] and h[1] and hav(lat, lng, h[1], h[2]) < 150 for h in have):
            dup += 1; continue
        cat = (j(p.get("categories")) or {}).get("primary")
        loc = addrs[0] if addrs else {}
        cur = con.execute(
            "INSERT OR IGNORE INTO businesses(name,category,town,address,phone,email,website,latitude,longitude,source,osm_id,status)"
            " VALUES(?,?,?,?,?,?,?,?,?,'overture',?,?)",
            (name, category(cat), town(loc.get("locality"), lat, lng), loc.get("freeform") or "", ph, mail, web, lat, lng,
             "overture:" + str(f.get("id") or p.get("id")), "approved" if a.approve else "pending"))
        if cur.rowcount:
            n += 1; have.append((k, lat, lng)); phones.add(tail(ph)); hosts.add(host(web))
    con.commit()
    print(f"Imported {n}; skipped {dup} duplicates, {other} outside Lesotho, {low} low-confidence.")
    if not a.approve: print("Review the new places in /admin (Pending).")

if __name__ == "__main__":
    main()
