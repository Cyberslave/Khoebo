"""Add-business page with street/satellite map and named pin; optional push of owner-consented listings to OpenStreetMap."""
import os, sys, threading, time
import requests
from xml.sax.saxutils import quoteattr
from flask import request, redirect, render_template, flash
from moderation import connect, claim, templates

API = os.environ.get("OSM_API", "https://api.openstreetmap.org")   # for testing use https://master.apis.dev.openstreetmap.org
TOKEN = os.environ.get("OSM_ACCESS_TOKEN")                           # OAuth2 token with write_api scope; no token = no OSM upload
TAGS = {"Restaurants & Food": ("amenity", "restaurant"), "Hotels & Lodging": ("tourism", "hotel"), "Shops": ("shop", "yes"),
        "Health": ("amenity", "clinic"), "Banks & Finance": ("amenity", "bank"), "Fuel & Transport": ("amenity", "fuel"),
        "Education": ("amenity", "school"), "Services": ("office", "yes")}

def push_pending():
    """Upload approved, owner-consented, user-submitted listings that are not on OSM yet."""
    c = connect()
    rows = c.execute("SELECT * FROM businesses WHERE status='approved' AND source='user' AND osm_consent=1 AND osm_node IS NULL "
                     "AND latitude IS NOT NULL LIMIT 10").fetchall()
    ok = [r for r in rows if r["category"] in TAGS]
    for r in rows:
        if r not in ok: c.execute("UPDATE businesses SET osm_node='skipped' WHERE id=?", (r["id"],))
    c.commit()
    if not ok: return c.close()
    H = {"Authorization": "Bearer " + TOKEN, "Content-Type": "text/xml", "User-Agent": "KhoeboLesotho/1.0"}
    cs = requests.put(API + "/api/0.6/changeset/create", headers=H, timeout=30, data=(
        '<osm><changeset><tag k="created_by" v="Khoebo Lesotho"/><tag k="comment" v="Add business submitted by its owner"/>'
        '<tag k="source" v="owner submission"/></changeset></osm>'))
    cs.raise_for_status(); cid = cs.text.strip()
    try:
        for r in ok:
            k, v = TAGS[r["category"]]
            tags = [("name", r["name"]), (k, v), ("phone", r["phone"]), ("website", r["website"]), ("email", r["email"])]
            xml = (f'<osm><node changeset="{cid}" lat="{r["latitude"]}" lon="{r["longitude"]}">'
                   + "".join(f"<tag k={quoteattr(a)} v={quoteattr(b)}/>" for a, b in tags if b) + "</node></osm>")
            n = requests.put(API + "/api/0.6/node/create", headers=H, data=xml.encode("utf-8"), timeout=30); n.raise_for_status()
            c.execute("UPDATE businesses SET osm_node=? WHERE id=?", (n.text.strip(), r["id"])); c.commit()
    finally:
        requests.put(API + f"/api/0.6/changeset/{cid}/close", headers=H, timeout=30); c.close()

def loop():
    time.sleep(20)
    while True:
        try:
            if claim("osm_push", 280): push_pending()
        except Exception as e: print("osm push:", e)
        time.sleep(300)

ADD = """{% extends "base.html" %}{% block body %}<div class="card"><h2>Add your business (free)</h2>
<form method="post" id="f"><input type="hidden" name="csrf" value="{{ csrf }}"><input class="hp" name="website_hp" tabindex="-1" autocomplete="off">
<label>Business name * (shown on the pin)</label><input name="name" id="nm" required>
<label>Category</label><select name="category">{% for c in categories %}<option>{{ c }}</option>{% endfor %}</select>
<label>District</label><select name="district">{% for t in towns %}<option>{{ t }}</option>{% endfor %}</select>
<label>Description</label><textarea name="description" rows="3"></textarea>
<label>Address</label><input name="address"><label>Phone</label><input name="phone"><label>Email</label><input name="email"><label>Website</label><input name="website">
<label>Drop a pin on your business * (switch to Satellite, click the map, drag the pin to adjust)</label>
<div id="map" style="height:380px"></div><input type="hidden" name="latitude" id="lat"><input type="hidden" name="longitude" id="lng">
<p><label style="font-weight:400"><input type="checkbox" name="osm_consent" value="1" style="width:auto"> I own or am authorised to list this business, and I agree its name, location and details may also be published on OpenStreetMap (open data, ODbL licence).</label></p>
<button>Submit</button></form></div>{% endblock %}
{% block scripts %}<script>
const street=L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'&copy; OpenStreetMap'});
const sat=L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',{maxZoom:19,attribution:'Tiles &copy; Esri'});
const map=L.map('map',{layers:[street]}).setView([-29.31,27.48],12);
L.control.layers({'Street view':street,'Satellite':sat}).addTo(map);
let m;const nm=document.getElementById('nm');
function label(){if(m)m.bindTooltip(nm.value||'Your business',{permanent:true,direction:'top'}).openTooltip()}
function put(ll){if(m)m.setLatLng(ll);else{m=L.marker(ll,{draggable:true}).addTo(map);m.on('dragend',()=>put(m.getLatLng()))}
lat.value=ll.lat.toFixed(6);lng.value=ll.lng.toFixed(6);label()}
map.on('click',e=>put(e.latlng));nm.addEventListener('input',label);
document.getElementById('f').addEventListener('submit',e=>{if(!lat.value){e.preventDefault();alert('Please click the map to drop a pin on your business.')}});
</script>{% endblock %}"""

def register(app):
    mod = sys.modules[app.import_name]; CATS, TOWNS = mod.CATEGORIES, mod.TOWNS
    templates(app)["add.html"] = ADD
    S = lambda v, n: (v or "").strip()[:n]

    def add_view():
        if request.method == "POST":
            f = request.form
            if f.get("website_hp"): return redirect("/")
            try: lat, lng = float(f["latitude"]), float(f["longitude"])
            except (KeyError, ValueError): lat = lng = None
            if lat is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
                flash("Please drop a pin on the map."); return redirect("/add")
            if not f.get("name", "").strip():
                flash("Please enter a business name."); return redirect("/add")
            c = connect()
            c.execute("INSERT INTO businesses(name,category,description,town,address,phone,email,website,latitude,longitude,source,status,osm_consent)"
                      " VALUES(?,?,?,?,?,?,?,?,?,?,'user','pending',?)",
                      (S(f["name"], 120), f["category"] if f.get("category") in CATS else "Other", S(f.get("description"), 500),
                       f["town"] if f.get("district") or f.get("town") in TOWNS else "Other", S(f.get("address"), 200), S(f.get("phone"), 40),
                       S(f.get("email"), 120), S(f.get("website"), 200), lat, lng, 1 if f.get("osm_consent") else 0))
            c.commit(); c.close()
            flash("Thank you! Your business goes live about 30 minutes after a quick check.")
            return redirect("/")
        return render_template("add.html")
    app.view_functions["add"] = add_view   # replaces the original /add handler

    if TOKEN and not os.environ.get("KHOEBO_NO_BG"): threading.Thread(target=loop, daemon=True).start()

# DISTRICT-FIX applied
