import os, sqlite3
from flask import (Flask, request, redirect, url_for, render_template, g,
                   abort, Response, session, flash)
from jinja2 import DictLoader

DB = os.environ.get("DB_PATH", "directory.db")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me")
SITE_NAME = os.environ.get("SITE_NAME", "Khoebo Lesotho")
TAGLINE = "Find. Connect. Grow."
ADSENSE_CLIENT = os.environ.get("ADSENSE_CLIENT", "")  # e.g. ca-pub-1234567890
BASE_URL = os.environ.get("BASE_URL", "http://localhost:5000")
CATEGORIES = ["Restaurants & Food", "Hotels & Lodging", "Shops", "Health",
              "Banks & Finance", "Fuel & Transport", "Education", "Services", "Other"]
TOWNS = ["Maseru", "Teyateyaneng", "Leribe", "Mafeteng", "Mohale's Hoek", "Quthing",
         "Qacha's Nek", "Mokhotlong", "Thaba-Tseka", "Butha-Buthe", "Roma", "Other"]

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-me")

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, category TEXT, description TEXT, town TEXT, address TEXT,
  phone TEXT, email TEXT, website TEXT, latitude REAL, longitude REAL,
  source TEXT DEFAULT 'user', osm_id TEXT UNIQUE,
  status TEXT DEFAULT 'pending',   -- pending | approved
  featured INTEGER DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_status ON businesses(status, category, town);
"""

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d: d.close()

def init_db():
    c = sqlite3.connect(DB); c.executescript(SCHEMA)
    try: c.execute('ALTER TABLE businesses ADD COLUMN email TEXT')
    except sqlite3.OperationalError: pass
    c.commit(); c.close()

def search(q="", category="", town="", limit=200):
    sql, args = "SELECT * FROM businesses WHERE status='approved'", []
    if q:
        sql += " AND (name LIKE ? OR description LIKE ? OR category LIKE ? OR address LIKE ?)"
        args += [f"%{q}%"] * 4
    if category: sql += " AND category=?"; args.append(category)
    if town: sql += " AND town=?"; args.append(town)
    sql += " ORDER BY featured DESC, name COLLATE NOCASE LIMIT ?"; args.append(limit)
    return db().execute(sql, args).fetchall()

@app.context_processor
def inject():
    return dict(site=SITE_NAME, categories=CATEGORIES, towns=TOWNS,
                adsense=ADSENSE_CLIENT, tagline=TAGLINE, admin=session.get("admin"))

def render_results(q, category, town, heading=None):
    rows = search(q, category, town)
    pins = [dict(id=r["id"], n=r["name"], lat=r["latitude"], lng=r["longitude"])
            for r in rows if r["latitude"] and r["longitude"]]
    return render_template("index.html", rows=rows, pins=pins, q=q, category=category,
                           town=town, heading=heading)

@app.route("/")
def index():
    return render_results(request.args.get("q", "").strip(),
                          request.args.get("category", ""), request.args.get("town", ""))

@app.route("/browse/<category>/<town>")
def browse(category, town):  # SEO landing pages, e.g. /browse/Shops/Maseru
    return render_results("", category, town, f"{category} in {town}")

@app.route("/b/<int:bid>")
def business(bid):
    b = db().execute("SELECT * FROM businesses WHERE id=? AND status='approved'", (bid,)).fetchone()
    if not b: abort(404)
    return render_template("business.html", b=b)

@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        f = request.form
        if not f.get("name", "").strip() or f.get("website_hp"):  # honeypot for bots
            flash("Please enter a business name."); return redirect(url_for("add"))
        def num(x):
            try: return float(x)
            except (TypeError, ValueError): return None
        db().execute(
            "INSERT INTO businesses(name,category,description,town,address,phone,website,latitude,longitude,source,status)"
            " VALUES(?,?,?,?,?,?,?,?,?,'user','pending')",
            (f["name"].strip(), f.get("category"), f.get("description", "").strip(), f.get("town"),
             f.get("address", "").strip(), f.get("phone", "").strip(), f.get("website", "").strip(),
             num(f.get("latitude")), num(f.get("longitude"))))
        db().commit()
        flash("Thank you! Your business will appear after review.")
        return redirect(url_for("index"))
    return render_template("add.html")

@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST" and "password" in request.form:
        if request.form["password"] == ADMIN_PASSWORD: session["admin"] = True
        else: flash("Wrong password.")
        return redirect(url_for("admin"))
    if not session.get("admin"): return render_template("login.html")
    pending = db().execute("SELECT * FROM businesses WHERE status='pending' ORDER BY id DESC").fetchall()
    live = db().execute("SELECT * FROM businesses WHERE status='approved' AND source='user' OR featured=1 ORDER BY id DESC LIMIT 100").fetchall()
    return render_template("admin.html", pending=pending, live=live)

@app.post("/admin/<int:bid>/<action>")
def admin_action(bid, action):
    if not session.get("admin"): abort(403)
    sql = {"approve": "UPDATE businesses SET status='approved' WHERE id=?",
           "feature": "UPDATE businesses SET featured=1 WHERE id=?",
           "unfeature": "UPDATE businesses SET featured=0 WHERE id=?",
           "delete": "DELETE FROM businesses WHERE id=?"}.get(action)
    if not sql: abort(400)
    db().execute(sql, (bid,)); db().commit()
    return redirect(url_for("admin"))


@app.post("/admin/bulk/<action>")
def admin_bulk(action):
    if not session.get("admin"): abort(403)
    sql = {"approve": "UPDATE businesses SET status='approved' WHERE status='pending'",
           "delete": "DELETE FROM businesses WHERE status='pending'"}.get(action)
    if not sql: abort(400)
    cur = db().execute(sql)
    db().commit()
    flash(f"{cur.rowcount} listings {action}d.")
    return redirect(url_for("admin"))

@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("index"))

@app.route("/robots.txt")
def robots():
    return Response(f"User-agent: *\nAllow: /\nDisallow: /admin\nSitemap: {BASE_URL}/sitemap.xml\n", mimetype="text/plain")

@app.route("/sitemap.xml")
def sitemap():
    urls = [BASE_URL + "/"] + [f"{BASE_URL}/b/{r['id']}" for r in
            db().execute("SELECT id FROM businesses WHERE status='approved'")]
    urls += [f"{BASE_URL}/browse/{c}/{t}" for c in CATEGORIES for t in TOWNS]
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                    + body + "</urlset>", mimetype="application/xml")

T = {}
T["base.html"] = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="/static/pin.png">
<title>{% block title %}{{ site }} - Find businesses in Lesotho{% endblock %}</title>
<meta name="description" content="{% block desc %}Find shops, restaurants, hotels and services across Lesotho with phone numbers and maps.{% endblock %}">
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">
{% if adsense %}<script async src="https://pagead2.googlesyndication.com/pagead/js/adsbygoogle.js?client={{ adsense }}" crossorigin="anonymous"></script>{% endif %}
<style>
:root{--g:#0a5aa0;--b:#0a5aa0;--teal:#0aa7a7;--gold:#e8a82e;--navy:#0b2a5b;--bg:#f4f8fa;--t:#1c1f1d}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 system-ui,sans-serif;background:var(--bg);color:var(--t)}
header{background:#fff;border-bottom:3px solid var(--teal);padding:.5rem 1rem;display:flex;gap:1rem;align-items:center;flex-wrap:wrap}
header a{color:var(--navy);text-decoration:none;font-weight:600}header .brand{display:flex;align-items:center;gap:.5rem;font-weight:800;font-size:1.3rem;margin-right:auto}
.hero{text-align:center;padding:.5rem 0 1rem}.hero img{max-width:220px;width:60%}.hero p{color:var(--teal);font-size:1.2rem;letter-spacing:.08em;margin:.2rem}
main{max-width:1100px;margin:auto;padding:1rem}
form.search{display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:1rem}
input,select,textarea,button{font:inherit;padding:.55rem;border:1px solid #bbb;border-radius:6px}
form.search input[name=q]{flex:1;min-width:180px}
button,.btn{background:var(--g);color:#fff;border:0;border-radius:6px;padding:.55rem 1rem;cursor:pointer;text-decoration:none;display:inline-block}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:1rem}@media(max-width:800px){.grid{grid-template-columns:1fr}}
#map{height:480px;border-radius:8px;position:sticky;top:1rem}
.card{background:#fff;border-radius:8px;padding:.8rem 1rem;margin-bottom:.7rem;box-shadow:0 1px 3px #0001}
.card h3{margin:.1rem 0}.card a{color:var(--b);text-decoration:none}.meta{color:#555;font-size:.9rem}
.badge{background:var(--gold);color:#222;border-radius:4px;padding:0 .4rem;font-size:.75rem;font-weight:700}
.flash{background:#fff3cd;padding:.6rem 1rem;border-radius:6px;margin-bottom:1rem}
label{display:block;margin:.6rem 0 .2rem;font-weight:600}input,select,textarea{width:100%}
.hp{position:absolute;left:-9999px}footer{text-align:center;color:#666;padding:2rem}
</style></head><body>
<header><a class="brand" href="/"><img src="/static/pin.png" alt="" height="40"> {{ site }}</a><a href="/add">+ Add your business</a>
{% if admin %}<a href="/admin">Admin</a><a href="/logout">Logout</a>{% endif %}</header>
<main>{% for m in get_flashed_messages() %}<div class="flash">{{ m }}</div>{% endfor %}
{% block body %}{% endblock %}</main>
<footer>&copy; {{ site }} - {{ tagline }} Map data &copy; OpenStreetMap contributors.</footer>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
{% block scripts %}{% endblock %}</body></html>"""

T["adslot.html"] = """{% if adsense %}<ins class="adsbygoogle" style="display:block" data-ad-client="{{ adsense }}" data-ad-format="auto" data-full-width-responsive="true"></ins>
<script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>{% endif %}"""

T["index.html"] = """{% extends "base.html" %}
{% block title %}{{ heading or site }} - Lesotho business directory{% endblock %}
{% block body %}
{% if not (q or category or town or heading) %}<div class="hero"><img src="/static/logo.jpg" alt="{{ site }}"><p>{{ tagline }}</p></div>{% endif %}
<form class="search" action="/"><input name="q" value="{{ q }}" placeholder="Search e.g. butchery, pharmacy, hotel">
<select name="category"><option value="">All categories</option>{% for c in categories %}<option {{ 'selected' if c==category }}>{{ c }}</option>{% endfor %}</select>
<select name="town"><option value="">All towns</option>{% for t in towns %}<option {{ 'selected' if t==town }}>{{ t }}</option>{% endfor %}</select>
<button>Search</button></form>
<h2>{{ heading or ('Results' if (q or category or town) else 'Businesses in Lesotho') }} <small>({{ rows|length }})</small></h2>
<div class="grid"><div>
{% for r in rows %}
 {% if loop.index == 4 %}<div class="card">{% include "adslot.html" %}</div>{% endif %}
 <div class="card"><h3><a href="/b/{{ r.id }}">{{ r.name }}</a> {% if r.featured %}<span class="badge">FEATURED</span>{% endif %}</h3>
 <div class="meta">{{ r.category or '' }}{% if r.town %} &middot; {{ r.town }}{% endif %}{% if r.phone %} &middot; {{ r.phone }}{% endif %}</div>
 {% if r.description %}<p>{{ r.description[:140] }}</p>{% endif %}</div>
{% else %}<p>No businesses found. <a href="/add">Add one</a>.</p>{% endfor %}
</div><div><div id="map"></div></div></div>
{% endblock %}
{% block scripts %}<script>
const map=L.map('map').setView([-29.61,28.23],8);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}).addTo(map);
const pins={{ pins|tojson }};const pts=[];
pins.forEach(p=>{L.marker([p.lat,p.lng]).addTo(map).bindPopup('<a href="/b/'+p.id+'">'+p.n.replace(/</g,'&lt;')+'</a>');pts.push([p.lat,p.lng]);});
if(pts.length)map.fitBounds(pts,{padding:[30,30],maxZoom:14});
</script>{% endblock %}"""

T["business.html"] = """{% extends "base.html" %}
{% block title %}{{ b.name }}{% if b.town %} - {{ b.town }}{% endif %} | {{ site }}{% endblock %}
{% block desc %}{{ b.name }}, {{ b.category }} in {{ b.town }}, Lesotho. Phone, address and map.{% endblock %}
{% block body %}<div class="card"><h1>{{ b.name }} {% if b.featured %}<span class="badge">FEATURED</span>{% endif %}</h1>
<p class="meta">{{ b.category or '' }}{% if b.town %} &middot; <a href="/browse/{{ b.category }}/{{ b.town }}">more in {{ b.town }}</a>{% endif %}</p>
{% if b.description %}<p>{{ b.description }}</p>{% endif %}
{% if b.address %}<p><b>Address:</b> {{ b.address }}</p>{% endif %}
{% if b.phone %}<p><a class="btn" href="tel:{{ b.phone }}">Call {{ b.phone }}</a></p>{% endif %}
{% if b.email %}<p><a href="mailto:{{ b.email }}">{{ b.email }}</a></p>{% endif %}
{% if b.website %}<p><a href="{{ b.website if b.website.startswith('http') else 'http://' + b.website }}" rel="nofollow noopener" target="_blank">Visit website</a></p>{% endif %}
{% if b.latitude %}<div id="map" style="height:320px"></div>{% endif %}</div>
<div class="card">{% include "adslot.html" %}</div>
{% endblock %}
{% block scripts %}{% if b.latitude %}<script>
const map=L.map('map').setView([{{ b.latitude }},{{ b.longitude }}],15);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}).addTo(map);
L.marker([{{ b.latitude }},{{ b.longitude }}]).addTo(map);</script>{% endif %}{% endblock %}"""

T["add.html"] = """{% extends "base.html" %}{% block body %}<div class="card"><h2>Add your business (free)</h2>
<form method="post"><input class="hp" name="website_hp" tabindex="-1" autocomplete="off">
<label>Business name *</label><input name="name" required>
<label>Category</label><select name="category">{% for c in categories %}<option>{{ c }}</option>{% endfor %}</select>
<label>Town</label><select name="town">{% for t in towns %}<option>{{ t }}</option>{% endfor %}</select>
<label>Description</label><textarea name="description" rows="3"></textarea>
<label>Address</label><input name="address"><label>Phone</label><input name="phone">
<label>Website</label><input name="website">
<label>Latitude (optional)</label><input name="latitude" id="lat"><label>Longitude (optional)</label><input name="longitude" id="lng">
<p class="meta">Tip: click the map to set the location.</p><div id="map" style="height:260px"></div><br><button>Submit for review</button></form></div>{% endblock %}
{% block scripts %}<script>
const map=L.map('map').setView([-29.31,27.48],10);let m;
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}).addTo(map);
map.on('click',e=>{if(m)m.remove();m=L.marker(e.latlng).addTo(map);lat.value=e.latlng.lat.toFixed(6);lng.value=e.latlng.lng.toFixed(6);});
</script>{% endblock %}"""

T["login.html"] = """{% extends "base.html" %}{% block body %}<div class="card"><h2>Admin login</h2>
<form method="post"><input type="password" name="password" placeholder="Password"><br><br><button>Login</button></form></div>{% endblock %}"""

T["admin.html"] = """{% extends "base.html" %}{% block body %}
<h2>Pending ({{ pending|length }})</h2>
{% if pending %}
<form method="post" action="/admin/bulk/approve" style="margin-bottom:1rem">
  <button type="submit">Approve all {{ pending|length }}</button>
  <button type="submit" formaction="/admin/bulk/delete">Delete all {{ pending|length }}</button>
</form>
{% endif %}
{% for b in pending %}<div class="card"><b>{{ b.name }}</b> <span class="meta">{{ b.category }} &middot; {{ b.town }} &middot; {{ b.phone }} &middot; via {{ b.source }}</span><p>{{ b.description }}</p>
{% for a in ['approve','delete'] %}<form method="post" action="/admin/{{ b.id }}/{{ a }}" style="display:inline"><button>{{ a|capitalize }}</button></form> {% endfor %}</div>{% endfor %}
<h2>Manage listings</h2>
{% for b in live %}<div class="card"><b><a href="/b/{{ b.id }}">{{ b.name }}</a></b> {% if b.featured %}<span class="badge">FEATURED</span>{% endif %}
{% for a in (['unfeature'] if b.featured else ['feature']) + ['delete'] %}<form method="post" action="/admin/{{ b.id }}/{{ a }}" style="display:inline"><button>{{ a|capitalize }}</button></form> {% endfor %}</div>{% endfor %}
{% endblock %}"""

# Use inline templates, falling back to a ./templates folder if present
app.jinja_loader = DictLoader(T)

init_db()
if __name__ == "__main__":
    app.run(debug=True)
