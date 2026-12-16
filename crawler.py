"""Polite crawler for Khoebo Lesotho.
  python crawler.py discover   read seeds.txt, add NEW businesses as 'pending' (you approve them in /admin)
  python crawler.py enrich     fill missing phone/email/description for listings that have a website
Obeys robots.txt, waits between requests, identifies itself, and only reads public pages."""
import re, sys, json, time, sqlite3, urllib.robotparser as rp
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from app import DB, init_db, TOWNS

UA = "KhoeboBot/1.0 (business directory crawler for Lesotho)"
DELAY, MAX_SUBPAGES = 2.0, 4
PHONE = re.compile(r"(?:\+266|00266)[\s-]?\d{4}[\s-]?\d{4}|\b[256]\d{3}[\s-]\d{4}\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
CATS = {"Restaurants & Food": "restaurant cafe takeaway catering bar", "Hotels & Lodging": "hotel lodge guesthouse guest house accommodation",
        "Shops": "shop store butchery supermarket retail", "Health": "pharmacy clinic hospital dentist doctor",
        "Banks & Finance": "bank insurance loans finance", "Fuel & Transport": "fuel garage transport taxi car hire",
        "Education": "school college university training", "Services": "services consulting construction plumbing electrical salon"}
_robots, _last = {}, [0.0]

def allowed(url):
    host = "{0.scheme}://{0.netloc}".format(urlparse(url))
    if host not in _robots:
        r = rp.RobotFileParser(host + "/robots.txt")
        try: r.read()
        except Exception: r = None
        _robots[host] = r
    return _robots[host] is not None and _robots[host].can_fetch(UA, url)

def fetch(url):
    if not allowed(url): return None
    time.sleep(max(0, DELAY - (time.time() - _last[0])))
    _last[0] = time.time()
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=15)
        return r.text if r.ok and "html" in r.headers.get("content-type", "") else None
    except requests.RequestException:
        return None

def parse(html, url):
    soup = BeautifulSoup(html, "html.parser")
    d = dict(name="", description="", phone="", email="", address="", lat=None, lng=None, website=url)
    for tag in soup.find_all("script", type="application/ld+json"):
        try: data = json.loads(tag.string or "")
        except ValueError: continue
        for o in (data.get("@graph", [data]) if isinstance(data, dict) else data):
            if not isinstance(o, dict) or not d["name"] and not o.get("name"): continue
            a = o.get("address") if isinstance(o.get("address"), dict) else {}
            g = o.get("geo") if isinstance(o.get("geo"), dict) else {}
            d["name"] = d["name"] or o.get("name", "")
            d["phone"] = d["phone"] or o.get("telephone", "")
            d["email"] = d["email"] or o.get("email", "")
            d["address"] = d["address"] or ", ".join(filter(None, [a.get("streetAddress"), a.get("addressLocality")]))
            try: d["lat"], d["lng"] = d["lat"] or float(g["latitude"]), d["lng"] or float(g["longitude"])
            except (KeyError, TypeError, ValueError): pass
    og = soup.find("meta", property="og:site_name")
    d["name"] = d["name"] or (og["content"] if og and og.get("content") else (soup.title.string or "").split("|")[0].split(" - ")[0]).strip()
    m = soup.find("meta", attrs={"name": "description"})
    d["description"] = (m["content"] if m and m.get("content") else "")[:300]
    text = soup.get_text(" ", strip=True)
    tel = soup.select_one("a[href^='tel:']"); mail = soup.select_one("a[href^='mailto:']")
    d["phone"] = d["phone"] or (tel["href"][4:].strip() if tel else (PHONE.search(text) or [""])[0])
    d["email"] = d["email"] or (mail["href"][7:].split("?")[0] if mail else (EMAIL.search(text) or [""])[0])
    d["_text"] = text
    d["_links"] = [urljoin(url, a["href"]) for a in soup.find_all("a", href=True)
                   if re.search(r"contact|about|location|find-us", a["href"] + a.get_text(), re.I)]
    return d

def is_lesotho(d):
    t = (d["_text"] + d["phone"] + d["address"]).lower()
    return "lesotho" in t or "+266" in t or "00266" in t or any(x.lower() in t for x in TOWNS[:11])

def guess(d):
    t = (d["name"] + " " + d["description"] + " " + d["_text"][:1500]).lower()
    town = next((x for x in TOWNS[:11] if x.lower() in t), "Other")
    cat = max(CATS, key=lambda c: sum(w in t for w in CATS[c].split()))
    return cat if any(w in t for w in " ".join(CATS.values()).split()) else "Other", town

def crawl_site(url):
    html = fetch(url)
    if not html: return None
    d = parse(html, url)
    for link in [l for l in dict.fromkeys(d["_links"]) if urlparse(l).netloc == urlparse(url).netloc][:MAX_SUBPAGES]:
        h = fetch(link)
        if h:
            sub = parse(h, url)
            for k in ("phone", "email", "address", "description", "lat", "lng"): d[k] = d[k] or sub[k]
            d["_text"] += " " + sub["_text"]
    return d

def discover():
    con = sqlite3.connect(DB); n = 0
    for line in open("seeds.txt"):
        url = line.strip()
        if not url or url.startswith("#"): continue
        d = crawl_site(url)
        if not d or not d["name"] or not is_lesotho(d): print("skip", url); continue
        host = urlparse(url).netloc.replace("www.", "")
        if con.execute("SELECT 1 FROM businesses WHERE website LIKE ? OR lower(name)=lower(?)", (f"%{host}%", d["name"])).fetchone():
            print("exists", d["name"]); continue
        cat, town = guess(d)
        con.execute("INSERT INTO businesses(name,category,description,town,address,phone,email,website,latitude,longitude,source,status)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,'crawler','pending')",
                    (d["name"], cat, d["description"], town, d["address"], d["phone"], d["email"], url, d["lat"], d["lng"]))
        n += 1; print("added", d["name"])
    con.commit(); print(f"{n} new listings waiting for approval in /admin")

def enrich():
    con = sqlite3.connect(DB); con.row_factory = sqlite3.Row; n = 0
    rows = con.execute("SELECT * FROM businesses WHERE website!='' AND website IS NOT NULL AND (coalesce(phone,'')='' OR coalesce(email,'')='' OR coalesce(description,'')='')").fetchall()
    for r in rows:
        url = r["website"] if r["website"].startswith("http") else "http://" + r["website"]
        d = crawl_site(url)
        if not d: continue
        con.execute("UPDATE businesses SET phone=coalesce(nullif(phone,''),?), email=coalesce(nullif(email,''),?), description=coalesce(nullif(description,''),?) WHERE id=?",
                    (d["phone"], d["email"], d["description"], r["id"])); n += 1
    con.commit(); print(f"Enriched {n} of {len(rows)} listings")

if __name__ == "__main__":
    init_db()
    {"discover": discover, "enrich": enrich}.get(sys.argv[1] if len(sys.argv) > 1 else "", lambda: print(__doc__))()
