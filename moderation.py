"""Moderation: Lesotho location review, 30-minute auto-approval, hold/keep routes (shared helpers for patches 2 and 3)."""
import os, sqlite3, threading, time
from flask import session, abort, redirect, render_template, request

DB = os.environ.get("DB_PATH", "directory.db")
AUTO_MIN = int(os.environ.get("AUTO_APPROVE_MINUTES", "30"))
COLS = {"hold": "INTEGER DEFAULT 0", "keep": "INTEGER DEFAULT 0", "flag_reason": "TEXT",
        "osm_node": "TEXT", "osm_consent": "INTEGER DEFAULT 0"}
# Approximate outline of Lesotho (lng, lat), enlarged ~8% when checking so border towns (e.g. Maseru) are not flagged.
POLY = [(28.60,-28.57),(29.05,-28.90),(29.46,-29.35),(29.30,-29.60),(29.10,-29.95),(28.70,-30.15),(28.00,-30.55),
        (27.60,-30.67),(27.20,-30.45),(27.00,-30.05),(27.00,-29.65),(27.30,-29.20),(27.90,-28.75)]
CX, CY = 28.25, -29.6
_ready = False

def connect():
    global _ready
    c = sqlite3.connect(DB, timeout=30); c.row_factory = sqlite3.Row
    if not _ready:
        try:
            have = {r[1] for r in c.execute("PRAGMA table_info(businesses)")}
            if have:
                for k, t in COLS.items():
                    if k not in have: c.execute(f"ALTER TABLE businesses ADD COLUMN {k} {t}")
                c.commit(); _ready = True
        except sqlite3.OperationalError: pass
    return c

def templates(app):
    L = app.jinja_loader
    return (L.loaders[0] if hasattr(L, "loaders") else L).mapping

def edit_tpl(app, name, old, new):
    m = templates(app)
    if old in m.get(name, ""): m[name] = m[name].replace(old, new, 1)
    else: print(f"warning: could not update template {name}; that button was skipped")

def claim(key, seconds):
    """True for exactly one caller per interval (safe with several workers)."""
    c = connect(); c.execute("CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v REAL)")
    now = time.time(); c.execute("INSERT OR IGNORE INTO kv VALUES(?,0)", (key,))
    ok = c.execute("UPDATE kv SET v=? WHERE k=? AND v<=?", (now, key, now - seconds)).rowcount == 1
    c.commit(); c.close(); return ok

def inside(lat, lng, grow=1.08):
    pts = [(CX + (x - CX) * grow, CY + (y - CY) * grow) for x, y in POLY]
    ins, j = False, len(pts) - 1
    for i in range(len(pts)):
        (xi, yi), (xj, yj) = pts[i], pts[j]
        if (yi > lat) != (yj > lat) and lng < (xj - xi) * (lat - yi) / (yj - yi) + xi: ins = not ins
        j = i
    return ins

def review(c):
    """Hide anything that looks like it is outside Lesotho. The admin decides: approve (kept for good) or delete."""
    n = 0
    for r in c.execute("SELECT id,latitude,longitude,address FROM businesses WHERE status IN ('approved','pending') AND keep=0").fetchall():
        t = (r["address"] or "").lower()
        bad = ("south africa" in t and "lesotho" not in t) or (
            r["latitude"] is not None and r["longitude"] is not None and not inside(r["latitude"], r["longitude"]))
        if bad:
            c.execute("UPDATE businesses SET status='flagged', flag_reason='Appears to be outside Lesotho' WHERE id=?", (r["id"],)); n += 1
    c.commit(); return n

def auto_approve(c):
    c.execute(f"UPDATE businesses SET status='approved' WHERE status='pending' AND source='user' AND hold=0 "
              f"AND datetime(created_at,'+{AUTO_MIN} minutes') <= datetime('now')")
    c.commit()

def loop():
    time.sleep(5)
    while True:
        try:
            if claim("moderation", 55):
                c = connect(); auto_approve(c); review(c); c.close()
        except Exception as e: print("moderation:", e)
        time.sleep(60)

REVIEW = """{% extends "base.html" %}{% block body %}<h2>Flagged: possibly outside Lesotho ({{ rows|length }})</h2>
<p class="meta">Hidden from the public. Approve to keep one (it will not be flagged again) or delete it permanently.</p>
{% for b in rows %}<div class="card"><b>{{ b.name }}</b> <span class="meta">{{ b.category }} &middot; {{ b.town }} &middot; via {{ b.source }}</span>
<p>{{ b.address }} {{ b.latitude }}, {{ b.longitude }} <a target="_blank" href="https://www.openstreetmap.org/?mlat={{ b.latitude }}&mlon={{ b.longitude }}#map=11/{{ b.latitude }}/{{ b.longitude }}">view on map</a></p>
<form method="post" action="/admin/m/{{ b.id }}/keep" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button>Approve (it is in Lesotho)</button></form>
<form method="post" action="/admin/{{ b.id }}/delete" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button style="background:#b00020">Delete permanently</button></form></div>
{% else %}<p>Nothing flagged.</p>{% endfor %}{% endblock %}"""

def register(app):
    c = connect(); c.close()
    templates(app)["review.html"] = REVIEW
    edit_tpl(app, "admin.html", "{% block body %}\n{% if last_sync %}",
             '{% block body %}\n<p><a class="btn" href="/admin/review">Review flagged</a> <!--nav--></p>\n{% if last_sync %}')
    edit_tpl(app, "admin.html", "{{ b.description }}</p>\n{% for a in ['approve','delete'] %}", """{{ b.description }}</p>
{% if b.source == 'user' %}<p class="meta">Submitted {{ b.created_at }} UTC. {% if b.hold %}ON HOLD: will not auto-approve.{% else %}Auto-approves 30 min after submission.{% endif %}</p>
<form method="post" action="/admin/m/{{ b.id }}/{{ 'release' if b.hold else 'hold' }}" style="display:inline"><input type="hidden" name="csrf" value="{{ csrf }}"><button>{{ 'Release hold' if b.hold else 'Hold (stop auto-approve)' }}</button></form>{% endif %}
{% for a in ['approve','delete'] %}""")
    edit_tpl(app, "business.html", '{% if b.phone %}<p><a class="btn" href="tel:', """{% if admin %}<form method="post" action="/admin/{{ b.id }}/delete" onsubmit="return confirm('Delete this listing permanently?')"><input type="hidden" name="csrf" value="{{ csrf }}"><button style="background:#b00020">Delete listing (admin)</button></form>{% endif %}
{% if b.phone %}<p><a class="btn" href="tel:""")

    @app.route("/admin/review")
    def admin_review():
        if not session.get("admin"): abort(403)
        c = connect(); rows = c.execute("SELECT * FROM businesses WHERE status='flagged' ORDER BY id DESC").fetchall(); c.close()
        return render_template("review.html", rows=rows)

    @app.post("/admin/m/<int:bid>/<action>")
    def admin_mod(bid, action):
        if not session.get("admin"): abort(403)
        sql = {"hold": "UPDATE businesses SET hold=1 WHERE id=?", "release": "UPDATE businesses SET hold=0 WHERE id=?",
               "keep": "UPDATE businesses SET status='approved', keep=1, flag_reason=NULL WHERE id=?"}.get(action)
        if not sql: abort(400)
        c = connect(); c.execute(sql, (bid,)); c.commit(); c.close()
        return redirect(request.referrer or "/admin")

    if not os.environ.get("KHOEBO_NO_BG"): threading.Thread(target=loop, daemon=True).start()
