# app.py — Khoebo Lesotho (fully patched)
import os, sqlite3, secrets, hmac, time, logging, subprocess
from datetime import timedelta, datetime, timezone
from flask import (Flask, request, redirect, url_for, render_template, g,
                   abort, Response, session, flash)
from jinja2 import DictLoader, FileSystemLoader, ChoiceLoader

# ============================================================
# CONFIG
# ============================================================
DB                 = os.environ.get("DB_PATH", "directory.db")
ADMIN_PASSWORD     = os.environ.get("ADMIN_PASSWORD", "change-me")
SITE_NAME          = os.environ.get("SITE_NAME", "Khoebo Lesotho")
TAGLINE            = os.environ.get("TAGLINE", "Find. Connect. Grow.")
ADSENSE_CLIENT     = os.environ.get("ADSENSE_CLIENT", "")
BASE_URL           = os.environ.get("BASE_URL", "http://localhost:5000").rstrip("/")
IS_PROD            = os.environ.get("FLASK_ENV") == "production"
ALLOW_UNAPPROVED   = os.environ.get("ALLOW_UNAPPROVED", "0").lower() in ("1", "true", "yes")
PER_PAGE_PUBLIC    = int(os.environ.get("PER_PAGE_PUBLIC", "50"))
PER_PAGE_ADMIN     = int(os.environ.get("PER_PAGE_ADMIN", "100"))
MAX_PER_PAGE       = 200
SITEMAP_PAGE_SIZE  = 45000

# GitHub autosave
GIT_AUTOSAVE       = os.environ.get("GIT_AUTOSAVE", "1").lower() in ("1", "true", "yes")
GIT_AUTOSAVE_MINS  = int(os.environ.get("GIT_AUTOSAVE_MINUTES", "30"))
GIT_AUTOSAVE_MSG   = os.environ.get("GIT_AUTOSAVE_MSG", "autosave")
GIT_REPO_DIR       = os.environ.get("GIT_REPO_DIR",
                                    os.path.dirname(os.path.abspath(__file__)))
GIT_LOCK_FILE      = os.environ.get("GIT_LOCK_FILE", "/tmp/khoebo-git.lock")
GIT_TOKEN     = os.environ.get("GIT_TOKEN", "")
GIT_USERNAME  = os.environ.get("GIT_USERNAME", "")
GIT_REPO_URL  = os.environ.get("GIT_REPO_URL", "")
GIT_BRANCH    = os.environ.get("GIT_BRANCH", "main")

# Fail hard in production on default secrets
if IS_PROD:
    if ADMIN_PASSWORD == "change-me":
        raise SystemExit("Set ADMIN_PASSWORD env var in production")
    if os.environ.get("SECRET_KEY", "dev-change-me") == "dev-change-me":
        raise SystemExit("Set SECRET_KEY env var in production")
    if BASE_URL.startswith("http://localhost"):
        raise SystemExit("Set BASE_URL env var in production")

CATEGORIES = ["Restaurants & Food", "Hotels & Lodging", "Shops", "Health",
              "Banks & Finance", "Fuel & Transport", "Education", "Services", "Other"]

# FINAL PATCH: districts rename + auto-approve sync + auto-delete outside
DISTRICTS = ["Maseru", "Teyateyaneng", "Leribe", "Mafeteng", "Mohale's Hoek", "Quthing",
             "Qacha's Nek", "Mokhotlong", "Thaba-Tseka", "Butha-Buthe", "Roma", "Other"]
# Backwards-compat alias so any leftover reference to TOWNS still works
TOWNS = DISTRICTS

# Auto-approve flag for OSM/Overture sync (only for listings inside Lesotho)
AUTO_APPROVE_SYNC = os.environ.get("AUTO_APPROVE_SYNC", "1").lower() in ("1", "true", "yes")
# Auto-delete anything whose coordinates are outside Lesotho
AUTO_DELETE_OUTSIDE = os.environ.get("AUTO_DELETE_OUTSIDE", "1").lower() in ("1", "true", "yes")
# Lesotho bbox (west, south, east, north)
LS_BBOX = (27.0, -30.7, 29.5, -28.5)

# ============================================================
# APP + LOGGING
# ============================================================
app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-change-me")
app.permanent_session_lifetime = timedelta(hours=8)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("khoebo")

# ============================================================
# OSM SYNC MODULE (optional, silent failure)
# ============================================================
try:
    import osm_sync
except Exception as _e:
    osm_sync = None
    log.warning("osm_sync unavailable: %s", _e)

# ============================================================
# SCHEMA
# ============================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, category TEXT, description TEXT, town TEXT, address TEXT,
  phone TEXT, email TEXT, website TEXT, latitude REAL, longitude REAL,
  source TEXT DEFAULT 'user', osm_id TEXT UNIQUE,
  status TEXT DEFAULT 'pending',
  featured INTEGER DEFAULT 0,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_status   ON businesses(status, category, town);
CREATE INDEX IF NOT EXISTS idx_featured ON businesses(featured);
CREATE TABLE IF NOT EXISTS admin_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT DEFAULT CURRENT_TIMESTAMP,
  ip TEXT, action TEXT, business_id INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS sync_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT DEFAULT CURRENT_TIMESTAMP,
  source TEXT, fetched INTEGER DEFAULT 0,
  inserted INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, error TEXT);
"""

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d: d.close()

def init_db():
    c = sqlite3.connect(DB)
    c.executescript(SCHEMA)
    try: c.execute("ALTER TABLE businesses ADD COLUMN email TEXT")
    except sqlite3.OperationalError: pass
    c.commit(); c.close()

# ============================================================
# CSRF
# ============================================================
@app.before_request
def _csrf_setup():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    if request.method == "POST":
        token = request.form.get("csrf", "")
        if not hmac.compare_digest(token, session.get("csrf", "")):
            abort(403)

# ============================================================
# ADMIN LOGIN RATE LIMIT
# ============================================================
LOGIN_ATTEMPTS = {}
LOGIN_WINDOW   = 900
LOGIN_MAX      = 5

def _login_locked(ip):
    rec = LOGIN_ATTEMPTS.get(ip)
    if not rec: return False
    count, first = rec
    if time.time() - first > LOGIN_WINDOW:
        LOGIN_ATTEMPTS.pop(ip, None); return False
    return count >= LOGIN_MAX

def _login_fail(ip):
    count, first = LOGIN_ATTEMPTS.get(ip, (0, time.time()))
    LOGIN_ATTEMPTS[ip] = (count + 1, first)

def _login_ok(ip):
    LOGIN_ATTEMPTS.pop(ip, None)

# ============================================================
# AUDIT
# ============================================================
def _audit(action, bid=None, detail=""):
    try:
        db().execute("INSERT INTO admin_audit(ip,action,business_id,detail) VALUES(?,?,?,?)",
                     (request.remote_addr, action, bid, detail))
        db().commit()
    except Exception:
        log.exception("audit failed")

# ============================================================
# HELPERS
# ============================================================
def _clamp_int(v, default, lo=1, hi=MAX_PER_PAGE):
    try: n = int(v)
    except (TypeError, ValueError): return default
    return max(lo, min(hi, n))

def _page():
    return max(1, _clamp_int(request.args.get("page"), 1, 1, 10_000_000))

def _per_page(default):
    return _clamp_int(request.args.get("per_page"), default, 1, MAX_PER_PAGE)

def _str(v, maxlen):
    v = (v or "").strip()
    return v[:maxlen] if v else ""

def _num(v, lo, hi):
    if v is None or v == "": return None
    try: x = float(v)
    except (TypeError, ValueError): return None
    if x != x or x in (float("inf"), float("-inf")): return None
    return x if lo <= x <= hi else None

def pager(total, page, per_page):
    pages = max(1, (total + per_page - 1) // per_page)
    return dict(total=total, page=page, per_page=per_page, pages=pages,
                has_prev=page > 1, has_next=page < pages,
                start=0 if total == 0 else (page - 1) * per_page + 1,
                end=min(page * per_page, total))

# ============================================================
# FINAL PATCH: geofence + sync auto-approve/auto-delete
# ============================================================
def _in_lesotho(lat, lng):
    """True if the point lies inside Lesotho's bounding box."""
    if lat is None or lng is None:
        return False
    try:
        lat = float(lat); lng = float(lng)
    except (TypeError, ValueError):
        return False
    w, s, e, n = LS_BBOX
    return w <= lng <= e and s <= lat <= n


def _geofence_sweep():
    """Delete any business with coordinates outside Lesotho.
       Only touches listings that have coordinates — listings with NULL
       lat/lng are left alone (they can't be verified either way)."""
    if not AUTO_DELETE_OUTSIDE:
        return 0
    rows = db().execute(
        "SELECT id, latitude, longitude FROM businesses "
        "WHERE latitude IS NOT NULL OR longitude IS NOT NULL").fetchall()
    deleted = 0
    for r in rows:
        if not _in_lesotho(r["latitude"], r["longitude"]):
            db().execute("DELETE FROM businesses WHERE id=?", (r["id"],))
            deleted += 1
    if deleted:
        db().commit()
        log.info("geofence sweep: deleted %d listings outside Lesotho", deleted)
    return deleted


def _auto_approve_sync():
    """Approve pending OSM/Overture listings that are inside Lesotho."""
    if not AUTO_APPROVE_SYNC:
        return 0
    rows = db().execute(
        "SELECT id, latitude, longitude FROM businesses "
        "WHERE status='pending' AND source IN ('osm','overture')").fetchall()
    approved = 0
    for r in rows:
        if _in_lesotho(r["latitude"], r["longitude"]):
            db().execute("UPDATE businesses SET status='approved' WHERE id=?",
                         (r["id"],))
            approved += 1
    if approved:
        db().commit()
        log.info("sync auto-approve: %d listings approved", approved)
    return approved


# ============================================================
# SEARCH (paginated + real total)
# ============================================================
def search(q="", category="", district="", page=1, per_page=None):
    # FINAL PATCH: "district" replaces "town" in the signature.
    # Underlying DB column is still called `town` (no schema change needed).
    per_page = per_page or PER_PAGE_PUBLIC
    where, args = "1=1", []
    if not ALLOW_UNAPPROVED:
        where += " AND status='approved'"
    if q:
        where += " AND (name LIKE ? OR description LIKE ? OR category LIKE ? OR address LIKE ?)"
        args += [f"%{q}%"] * 4
    if category: where += " AND category=?"; args.append(category)
    if district: where += " AND town=?";     args.append(district)

    total = db().execute(f"SELECT COUNT(*) FROM businesses WHERE {where}", args).fetchone()[0]
    rows = db().execute(
        f"SELECT * FROM businesses WHERE {where} "
        f"ORDER BY featured DESC, name COLLATE NOCASE "
        f"LIMIT ? OFFSET ?",
        args + [per_page, (page - 1) * per_page]
    ).fetchall()
    return rows, total

@app.context_processor
def inject():
    return dict(site=SITE_NAME, categories=CATEGORIES, towns=DISTRICTS,
                districts=DISTRICTS,
                adsense=ADSENSE_CLIENT, tagline=TAGLINE,
                admin=session.get("admin"), csrf=session.get("csrf", ""),
                allow_unapproved=ALLOW_UNAPPROVED,
                PER_PAGE_PUBLIC=PER_PAGE_PUBLIC, PER_PAGE_ADMIN=PER_PAGE_ADMIN)

def render_results(q, category, district, heading=None):
    page = _page(); per_page = _per_page(PER_PAGE_PUBLIC)
    rows, total = search(q, category, district, page, per_page)
    pg = pager(total, page, per_page)
    pins = [dict(id=r["id"], n=r["name"], lat=r["latitude"], lng=r["longitude"])
            for r in rows if r["latitude"] and r["longitude"]]
    return render_template("index.html", rows=rows, pins=pins, q=q,
                           category=category, district=district,
                           heading=heading, pg=pg)

# ============================================================
# ROUTES
# ============================================================
@app.route("/")
def index():
    # FINAL PATCH: accept ?district= (also keep ?town= for old links)
    district = request.args.get("district") or request.args.get("town", "")
    return render_results(request.args.get("q", "").strip(),
                          request.args.get("category", ""),
                          district)

@app.route("/browse/<category>/<town>")
def browse(category, town):
    # Route URL keeps <town> so old links don't break; treat it as district
    if category not in CATEGORIES or town not in DISTRICTS:
        abort(404)
    return render_results("", category, town, f"{category} in {town}")

@app.route("/b/<int:bid>")
def business(bid):
    row = db().execute("SELECT * FROM businesses WHERE id=?", (bid,)).fetchone()
    if not row: abort(404)
    if not ALLOW_UNAPPROVED and row["status"] != "approved":
        abort(404)
    return render_template("business.html", b=row)

@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        f = request.form
        if f.get("website_hp"):
            return redirect(url_for("index"))
        if not f.get("name", "").strip():
            flash("Please enter a business name.")
            return redirect(url_for("add"))
        name  = _str(f.get("name"), 120)
        desc  = _str(f.get("description"), 500)
        cat   = _str(f.get("category"), 60) or "Other"
        town  = _str(f.get("district") or f.get("town"), 60) or "Other"
        if cat  not in CATEGORIES:  cat  = "Other"
        if town not in DISTRICTS:   town = "Other"
        addr  = _str(f.get("address"), 200)
        phone = _str(f.get("phone"), 40)
        email = _str(f.get("email"), 120)
        web   = _str(f.get("website"), 200)
        lat   = _num(f.get("latitude"), -90, 90)
        lng   = _num(f.get("longitude"), -180, 180)
        db().execute(
            "INSERT INTO businesses(name,category,description,town,address,phone,email,website,"
            "latitude,longitude,source,status) VALUES(?,?,?,?,?,?,?,?,?,?, 'user','pending')",
            (name, cat, desc, town, addr, phone, email, web, lat, lng))
        db().commit()
        push_now()  # PUSH-ON-WRITE HOOK
        flash("Thank you! It goes live about 30 minutes after a quick check.")
        return redirect(url_for("index"))
    return render_template("add.html")

# ============================================================
# ADMIN
# ============================================================
@app.route("/admin", methods=["GET", "POST"])
def admin():
    if request.method == "POST" and "password" in request.form:
        ip = request.remote_addr or "?"
        if _login_locked(ip):
            flash("Too many attempts. Try again in 15 minutes.")
            return redirect(url_for("admin"))
        if hmac.compare_digest(request.form["password"], ADMIN_PASSWORD):
            session["admin"] = True
            session.permanent = True
            _login_ok(ip)
            log.info("admin login ok ip=%s", ip)
        else:
            _login_fail(ip)
            log.warning("admin login FAIL ip=%s", ip)
            flash("Wrong password.")
        return redirect(url_for("admin"))
    if not session.get("admin"):
        return render_template("login.html")

    pending_page = max(1, _clamp_int(request.args.get("ppage"), 1, 1, 10_000_000))
    live_page    = max(1, _clamp_int(request.args.get("lpage"), 1, 1, 10_000_000))
    per_page     = PER_PAGE_ADMIN

    pending_total = db().execute(
        "SELECT COUNT(*) FROM businesses WHERE status='pending'").fetchone()[0]
    pending = db().execute(
        "SELECT * FROM businesses WHERE status='pending' "
        "ORDER BY id DESC LIMIT ? OFFSET ?",
        (per_page, (pending_page - 1) * per_page)).fetchall()
    p_pg = pager(pending_total, pending_page, per_page)

    live_total = db().execute(
        "SELECT COUNT(*) FROM businesses WHERE status='approved'").fetchone()[0]
    live = db().execute(
        "SELECT * FROM businesses WHERE status='approved' "
        "ORDER BY featured DESC, id DESC LIMIT ? OFFSET ?",
        (per_page, (live_page - 1) * per_page)).fetchall()
    l_pg = pager(live_total, live_page, per_page)

    last_sync = db().execute(
        "SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()

    # FINAL PATCH: sweep on every admin visit so outside listings disappear quickly
    _geofence_sweep()
    _auto_approve_sync()

    # Re-fetch counts after the sweep (numbers may have changed)
    pending_total = db().execute(
        "SELECT COUNT(*) FROM businesses WHERE status='pending'").fetchone()[0]
    live_total = db().execute(
        "SELECT COUNT(*) FROM businesses WHERE status='approved'").fetchone()[0]
    p_pg = pager(pending_total, pending_page, per_page)
    l_pg = pager(live_total, live_page, per_page)

    return render_template("admin.html", pending=pending, live=live,
                           p_pg=p_pg, l_pg=l_pg, last_sync=last_sync)

@app.post("/admin/<int:bid>/<action>")
def admin_action(bid, action):
    if not session.get("admin"): abort(403)
    sql = {"approve": "UPDATE businesses SET status='approved' WHERE id=?",
           "feature": "UPDATE businesses SET featured=1 WHERE id=?",
           "unfeature": "UPDATE businesses SET featured=0 WHERE id=?",
           "delete": "DELETE FROM businesses WHERE id=?"}.get(action)
    if not sql: abort(400)
    db().execute(sql, (bid,)); db().commit()
    _audit(action, bid)
    push_now()  # PUSH-ON-WRITE HOOK
    return redirect(url_for("admin"))

@app.post("/admin/bulk/<action>")
def admin_bulk(action):
    if not session.get("admin"): abort(403)
    sql = {"approve": "UPDATE businesses SET status='approved' WHERE status='pending'",
           "delete": "DELETE FROM businesses WHERE status='pending'"}.get(action)
    if not sql: abort(400)
    cur = db().execute(sql); db().commit()
    _audit("bulk_" + action, None, f"rowcount={cur.rowcount}")
    push_now()  # PUSH-ON-WRITE HOOK
    past = {"approve": "approved", "delete": "deleted"}[action]
    flash(f"{cur.rowcount} listings {past}.")
    return redirect(url_for("admin"))

@app.post("/admin/sync-osm")
def admin_sync_osm():
    if not session.get("admin"): abort(403)
    if not osm_sync:
        flash("OSM sync module not available.")
        return redirect(url_for("admin"))
    import threading
    threading.Thread(target=osm_sync.sync_once, daemon=True).start()
    _audit("sync_osm", None, "manual")
    flash("OSM sync started in background. Check logs / sync_runs in a minute.")
    return redirect(url_for("admin"))

# PUSH-ON-WRITE HOOK (added by apply_push_on_write.py)
@app.post("/admin/save-github")
def admin_save_github():
    if not session.get("admin"): abort(403)
    _audit("save_github", None, "manual")
    import threading
    def _run():
        try:
            ok = _git_autosave_once()
            if not ok:
                log.info("manual save-github: nothing pushed")
        except Exception:
            log.exception("manual save-github failed")
    threading.Thread(target=_run, daemon=True).start()
    flash("Save to GitHub started. Check logs in a few seconds.")
    return redirect(url_for("admin"))


@app.route("/logout")
def logout():
    session.clear(); return redirect(url_for("index"))

# ============================================================
# SITEMAP (split + capped)
# ============================================================
@app.route("/sitemap.xml")
def sitemap_index():
    total = db().execute("SELECT COUNT(*) FROM businesses WHERE status='approved'").fetchone()[0]
    pages = max(1, (total + SITEMAP_PAGE_SIZE - 1) // SITEMAP_PAGE_SIZE)
    body = "".join(
        f"<sitemap><loc>{BASE_URL}/sitemap-{i}.xml</loc></sitemap>"
        for i in range(1, pages + 1))
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + body + "</sitemapindex>", mimetype="application/xml")

@app.route("/sitemap-<int:n>.xml")
def sitemap_part(n):
    offset = (n - 1) * SITEMAP_PAGE_SIZE
    rows = db().execute(
        "SELECT id FROM businesses WHERE status='approved' "
        "ORDER BY id LIMIT ? OFFSET ?",
        (SITEMAP_PAGE_SIZE, offset)).fetchall()
    if not rows: abort(404)
    urls = [f"{BASE_URL}/"] if n == 1 else []
    urls += [f"{BASE_URL}/b/{r['id']}" for r in rows]
    if n == 1:
        urls += [f"{BASE_URL}/browse/{c}/{t}" for c in CATEGORIES for t in TOWNS]
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return Response(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + body + "</urlset>", mimetype="application/xml")

@app.route("/robots.txt")
def robots():
    return Response(
        f"User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /add\n"
        f"Sitemap: {BASE_URL}/sitemap.xml\n", mimetype="text/plain")

# ============================================================
# TEMPLATES
# ============================================================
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
.pending-badge{background:#999;color:#fff;border-radius:4px;padding:0 .4rem;font-size:.75rem;font-weight:700}
.flash{background:#fff3cd;padding:.6rem 1rem;border-radius:6px;margin-bottom:1rem}
label{display:block;margin:.6rem 0 .2rem;font-weight:600}input,select,textarea{width:100%}
.hp{position:absolute;left:-9999px}footer{text-align:center;color:#666;padding:2rem}
.pager{display:flex;gap:.5rem;align-items:center;justify-content:center;margin:1rem 0;flex-wrap:wrap}
.pager a,.pager span{padding:.3rem .6rem;border-radius:4px;text-decoration:none;border:1px solid #ccc;background:#fff}
.pager .cur{background:var(--g);color:#fff;border-color:var(--g)}
.pager .count{color:#555;font-size:.9rem}
</style></head><body>
<header><a class="brand" href="/"><img src="/static/pin.png" alt="" height="40"> {{ site }}</a><a href="/add">+ Add your business</a>
{% if allow_unapproved %}<span class="pending-badge" title="ALLOW_UNAPPROVED is on">PREVIEW: pending visible</span>{% endif %}
{% if admin %}<a href="/admin">Admin</a><a href="/logout">Logout</a>{% endif %}</header>
<main>{% for m in get_flashed_messages() %}<div class="flash">{{ m }}</div>{% endfor %}
{% block body %}{% endblock %}</main>
<footer>&copy; {{ site }} - {{ tagline }} Map data &copy; OpenStreetMap contributors.</footer>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
{% block scripts %}{% endblock %}</body></html>"""

T["adslot.html"] = """{% if adsense %}<ins class="adsbygoogle" style="display:block" data-ad-client="{{ adsense }}" data-ad-format="auto" data-full-width-responsive="true"></ins>
<script>(adsbygoogle=window.adsbygoogle||[]).push({});</script>{% endif %}"""

T["_pager.html"] = """{% if pg.pages > 1 or pg.total > pg.per_page %}
<div class="pager">
  <span class="count">Showing {{ pg.start }}–{{ pg.end }} of {{ pg.total }}</span>
  {% if pg.has_prev %}<a href="?{{ qs }}page={{ pg.page - 1 }}&per_page={{ pg.per_page }}">&laquo; Prev</a>{% endif %}
  {% for p in range(1, pg.pages + 1) %}
    {% if p == 1 or p == pg.pages or (p >= pg.page - 2 and p <= pg.page + 2) %}
      {% if p == pg.page %}<span class="cur">{{ p }}</span>
      {% else %}<a href="?{{ qs }}page={{ p }}&per_page={{ pg.per_page }}">{{ p }}</a>{% endif %}
    {% elif p == pg.page - 3 or p == pg.page + 3 %}<span>…</span>{% endif %}
  {% endfor %}
  {% if pg.has_next %}<a href="?{{ qs }}page={{ pg.page + 1 }}&per_page={{ pg.per_page }}">Next &raquo;</a>{% endif %}
</div>
{% endif %}"""

T["index.html"] = """{% extends "base.html" %}
{% block title %}{{ heading or site }} - Lesotho business directory{% endblock %}
{% block body %}
{% if not (q or category or town or heading) %}<div class="hero"><img src="/static/logo.jpg" alt="{{ site }}"><p>{{ tagline }}</p></div>{% endif %}
<form class="search" action="/"><input name="q" value="{{ q }}" placeholder="Search e.g. butchery, pharmacy, hotel">
<select name="category"><option value="">All categories</option>{% for c in categories %}<option {{ 'selected' if c==category }}>{{ c }}</option>{% endfor %}</select>
<select name="district"><option value="">All districts</option>{% for t in districts %}<option {{ 'selected' if t==district }}>{{ t }}</option>{% endfor %}</select>
<button>Search</button></form>
<h2>{{ heading or ('Results' if (q or category or town) else 'Businesses in Lesotho') }}
  <small>({{ pg.total }})</small></h2>
{% set qs = ('q=' ~ (q|urlencode) ~ '&category=' ~ (category|urlencode) ~ '&district=' ~ (district|urlencode) ~ '&') %}
<div class="grid"><div>
{% for r in rows %}
 {% if loop.index == 4 %}<div class="card">{% include "adslot.html" %}</div>{% endif %}
 <div class="card"><h3><a href="/b/{{ r.id }}">{{ r.name }}</a>
   {% if r.featured %}<span class="badge">FEATURED</span>{% endif %}
   {% if r.status != 'approved' %}<span class="pending-badge">PENDING</span>{% endif %}</h3>
 <div class="meta">{{ r.category or '' }}{% if r.town %} &middot; {{ r.town }}{% endif %}{% if r.phone %} &middot; {{ r.phone }}{% endif %}</div>
 {% if r.description %}<p>{{ r.description[:140] }}</p>{% endif %}</div>
{% else %}<p>No businesses found. <a href="/add">Add one</a>.</p>{% endfor %}
{% include "_pager.html" %}
</div><div><div id="map"></div></div></div>
{% endblock %}
{% block scripts %}<script>
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const map=L.map('map').setView([-29.61,28.23],8);
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}).addTo(map);
const pins={{ pins|tojson }};const pts=[];
pins.forEach(p=>{L.marker([p.lat,p.lng]).addTo(map).bindPopup('<a href="/b/'+p.id+'">'+esc(p.n)+'</a>');pts.push([p.lat,p.lng]);});
if(pts.length)map.fitBounds(pts,{padding:[30,30],maxZoom:14});
</script>{% endblock %}"""

T["business.html"] = """{% extends "base.html" %}
{% block title %}{{ b.name }}{% if b.town %} - {{ b.town }}{% endif %} | {{ site }}{% endblock %}
{% block desc %}{{ b.name }}, {{ b.category }} in {{ b.town }}, Lesotho. Phone, address and map.{% endblock %}
{% block body %}<div class="card"><h1>{{ b.name }}
{% if b.featured %}<span class="badge">FEATURED</span>{% endif %}
{% if b.status != 'approved' %}<span class="pending-badge">PENDING</span>{% endif %}</h1>
<p class="meta">{{ b.category or '' }}{% if b.town %} &middot; <a href="/browse/{{ b.category }}/{{ b.town }}">more in {{ b.town }} district</a>{% endif %}</p>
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
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<input class="hp" name="website_hp" tabindex="-1" autocomplete="off">
<label>Business name *</label><input name="name" required maxlength="120">
<label>Category</label><select name="category">{% for c in categories %}<option>{{ c }}</option>{% endfor %}</select>
<label>District</label><select name="district">{% for t in districts %}<option>{{ t }}</option>{% endfor %}</select>
<label>Description</label><textarea name="description" rows="3" maxlength="500"></textarea>
<label>Address</label><input name="address" maxlength="200">
<label>Phone</label><input name="phone" maxlength="40">
<label>Email</label><input name="email" type="email" maxlength="120">
<label>Website</label><input name="website" maxlength="200">
<label>Latitude (optional)</label><input name="latitude" id="lat">
<label>Longitude (optional)</label><input name="longitude" id="lng">
<p class="meta">Tip: click the map to set the location.</p><div id="map" style="height:260px"></div><br><button>Submit for review</button></form></div>{% endblock %}
{% block scripts %}<script>
const map=L.map('map').setView([-29.31,27.48],10);let m;
L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'}).addTo(map);
map.on('click',e=>{if(m)m.remove();m=L.marker(e.latlng).addTo(map);lat.value=e.latlng.lat.toFixed(6);lng.value=e.latlng.lng.toFixed(6);});
</script>{% endblock %}"""

T["login.html"] = """{% extends "base.html" %}{% block body %}<div class="card"><h2>Admin login</h2>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}">
<input type="password" name="password" placeholder="Password"><br><br><button>Login</button></form></div>{% endblock %}"""

T["admin.html"] = """{% extends "base.html" %}{% block body %}
{% if last_sync %}
<p class="meta">Last OSM sync: {{ last_sync.ts }} — fetched {{ last_sync.fetched }},
inserted {{ last_sync.inserted }}, skipped {{ last_sync.skipped }}
{% if last_sync.error %} (error: {{ last_sync.error }}){% endif %}</p>
{% endif %}
<div style="display:flex;gap:.5rem;flex-wrap:wrap;margin-bottom:1rem">
  <form method="post" action="/admin/sync-osm">
    <input type="hidden" name="csrf" value="{{ csrf }}">
    <button type="submit">Sync from OpenStreetMap now</button>
  </form>
  <form method="post" action="/admin/save-github">
    <input type="hidden" name="csrf" value="{{ csrf }}">
    <button type="submit">Save to GitHub now</button>
  </form>
</div>

<h2>Pending ({{ p_pg.total }})</h2>
{% if pending %}
<form method="post" action="/admin/bulk/approve" style="margin-bottom:1rem"
      onsubmit="return confirm('Approve ALL {{ p_pg.total }} pending listings?')">
  <input type="hidden" name="csrf" value="{{ csrf }}">
  <button type="submit">Approve all {{ p_pg.total }}</button>
  <button type="submit" formaction="/admin/bulk/delete"
          onclick="return confirm('DELETE ALL {{ p_pg.total }} pending listings? This cannot be undone.')">Delete all {{ p_pg.total }}</button>
</form>
{% endif %}
{% for b in pending %}<div class="card"><b>{{ b.name }}</b>
<span class="meta">{{ b.category }} &middot; {{ b.town }} &middot; {{ b.phone }} &middot; via {{ b.source }}</span>
<p>{{ b.description }}</p>
{% for a in ['approve','delete'] %}<form method="post" action="/admin/{{ b.id }}/{{ a }}" style="display:inline">
  <input type="hidden" name="csrf" value="{{ csrf }}"><button>{{ a|capitalize }}</button></form> {% endfor %}</div>{% endfor %}
{% set qs = 'ppage=' ~ p_pg.page ~ '&lpage=' ~ l_pg.page ~ '&' %}
{% set pg = p_pg %}
{% include "_pager.html" %}

<h2>Approved listings ({{ l_pg.total }})</h2>
{% for b in live %}<div class="card"><b><a href="/b/{{ b.id }}">{{ b.name }}</a></b>
{% if b.featured %}<span class="badge">FEATURED</span>{% endif %}
{% for a in (['unfeature'] if b.featured else ['feature']) + ['delete'] %}
<form method="post" action="/admin/{{ b.id }}/{{ a }}" style="display:inline">
  <input type="hidden" name="csrf" value="{{ csrf }}">
  <button{% if a == 'delete' %} onclick="return confirm('Delete {{ b.name|e }}?')"{% endif %}>{{ a|capitalize }}</button>
</form> {% endfor %}</div>{% endfor %}
{% set pg = l_pg %}
{% include "_pager.html" %}
{% endblock %}"""

app.jinja_loader = ChoiceLoader([DictLoader(T), FileSystemLoader("templates")])

# ============================================================
# STARTUP
# ============================================================
_bg_started = False

@app.before_request
def _start_bg_once():
    global _bg_started
    if _bg_started:
        return
    _bg_started = True
    if osm_sync and os.environ.get("OSM_SYNC", "1").lower() in ("1", "true", "yes"):
        osm_sync.start_background_sync()
    start_git_autosave()

@app.cli.command("init-db")
def cli_init_db():
    init_db(); print("DB initialized at", DB)

# ============================================================
# GITHUB AUTOSAVE
# ============================================================
_git_thread = None
_git_stop   = None
_git_lock   = None

def _git_autosave_once():
    """Stage, commit, push. Silent on failure. Returns True if pushed."""
    try:
        if not os.path.isdir(os.path.join(GIT_REPO_DIR, ".git")):
            log.warning("git autosave: not a git repo at %s", GIT_REPO_DIR)
            return False

        r = subprocess.run(
            ["git", "-C", GIT_REPO_DIR, "add", "-A"],
            capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            log.warning("git add failed: %s", (r.stderr or r.stdout)[-200:])
            return False

        r = subprocess.run(
            ["git", "-C", GIT_REPO_DIR, "status", "--porcelain"],
            capture_output=True, text=True, timeout=30)
        if not (r.stdout or "").strip():
            log.info("git autosave: nothing to commit")
            return False

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        msg = f"{GIT_AUTOSAVE_MSG} {ts}"
        r = subprocess.run(
            ["git", "-C", GIT_REPO_DIR, "commit", "-m", msg],
            capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            log.warning("git commit failed: %s", (r.stderr or r.stdout)[-200:])
            return False

                # PUSH-ON-WRITE AUTH: set remote URL with token before pushing
        if GIT_TOKEN and GIT_USERNAME and GIT_REPO_URL:
            auth_url = GIT_REPO_URL.replace(
                "https://",
                f"https://{GIT_USERNAME}:{GIT_TOKEN}@"
            )
            subprocess.run(
                ["git", "-C", GIT_REPO_DIR, "remote", "set-url", "origin", auth_url],
                capture_output=True, text=True, timeout=30)

        r = subprocess.run(
            ["git", "-C", GIT_REPO_DIR, "push", "origin", GIT_BRANCH],
            capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            log.warning("git push failed: %s", (r.stderr or r.stdout)[-300:])
            return False

        log.info("git autosave: pushed (%s)", msg)
        return True
    except Exception as e:
        log.warning("git autosave failed (silent): %s", e)
        return False


def _git_autosave_loop():
    global _git_stop
    import threading
    _git_stop = threading.Event()
    while not _git_stop.wait(GIT_AUTOSAVE_MINS * 60):
        try:
            _git_autosave_once()
        except Exception:
            log.exception("git autosave loop error")


# PUSH-ON-WRITE HOOK (added by apply_push_on_write.py)
def push_now():
    """Fire-and-forget push after a DB write. Never blocks the request."""
    try:
        import threading
        threading.Thread(target=_git_autosave_once, daemon=True).start()
    except Exception as e:
        log.warning("push_now failed to spawn: %s", e)


def start_git_autosave():
    global _git_thread, _git_lock
    import threading
    if _git_thread and _git_thread.is_alive():
        return
    if not GIT_AUTOSAVE:
        log.info("git autosave disabled (GIT_AUTOSAVE=0)")
        return
    if not os.path.isdir(os.path.join(GIT_REPO_DIR, ".git")):
        log.warning("git autosave: not a git repo at %s — skipped", GIT_REPO_DIR)
        return
    try:
        import fcntl
        _git_lock = open(GIT_LOCK_FILE, "w")
        fcntl.flock(_git_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _git_thread = threading.Thread(
            target=_git_autosave_loop, name="git-autosave", daemon=True)
        _git_thread.start()
        log.info("git autosave thread started (interval=%dm, repo=%s)",
                 GIT_AUTOSAVE_MINS, GIT_REPO_DIR)
    except (ImportError, BlockingIOError, OSError) as e:
        log.info("git autosave: another worker holds the lock or fcntl unavailable (%s)", e)


import moderation; moderation.register(app)
import admin_tools; admin_tools.register(app)
import mapping; mapping.register(app)
if __name__ == "__main__":
    init_db()
    with app.app_context():
        _geofence_sweep()      # FINAL PATCH: clean outside listings on boot
        _auto_approve_sync()   # FINAL PATCH: approve any leftover in-Lesotho syncs
    if osm_sync and os.environ.get("OSM_SYNC", "1").lower() in ("1", "true", "yes"):
        osm_sync.start_background_sync()
    start_git_autosave()
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
