"""Admin tools: manual + automatic Overture sync, seeds.txt editor, crawler runner."""
import os, subprocess, sys, threading, time
from flask import session, abort, request, redirect, render_template, jsonify, flash
from moderation import claim, templates, edit_tpl

BASE = os.path.dirname(os.path.abspath(__file__))
SEEDS = os.path.join(BASE, "seeds.txt")
SYNC_DAYS = float(os.environ.get("OVERTURE_SYNC_DAYS", "30"))      # 0 turns the automatic sync off
AUTO_APPROVE = os.environ.get("OVERTURE_AUTO_APPROVE") == "1"      # automatic sync imports as pending unless this is 1
JOBS = {k: {"running": False, "log": ""} for k in ("overture", "discover", "enrich")}
CMDS = {"overture": ["import_overture.py"], "discover": ["crawler.py", "discover"], "enrich": ["crawler.py", "enrich"]}

def start(job, extra=()):
    j = JOBS[job]
    if j["running"]: return False
    j.update(running=True, log=f"[{time.strftime('%H:%M:%S')}] started {job}\n")
    def run():
        try:
            p = subprocess.Popen([sys.executable, *CMDS[job], *extra], cwd=BASE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env={**os.environ, "KHOEBO_NO_BG": "1"})
            for line in p.stdout: j["log"] += line
            j["log"] += f"[done] exit code {p.wait()}\n"
        except Exception as e: j["log"] += f"[error] {e}\n"
        j["running"] = False
    threading.Thread(target=run, daemon=True).start(); return True

def auto_loop():
    time.sleep(30)
    while True:
        if claim("overture_sync", SYNC_DAYS * 86400): start("overture", ["--approve"] if AUTO_APPROVE else [])
        time.sleep(3600)

TOOLS = """{% extends "base.html" %}{% block body %}<h2>Admin tools</h2>
<div class="card"><h3>Overture Maps sync</h3><p class="meta">Automatic sync runs every {{ days|int }} days (0 = off). Needs: pip install overturemaps.</p>
<form onsubmit="return run('overture',this)"><input type="hidden" name="csrf" value="{{ csrf }}">Min confidence <input name="conf" value="0.6" style="width:5rem">
<label style="display:inline;font-weight:400"><input type="checkbox" name="approve" style="width:auto"> publish immediately</label> <button>Sync now</button></form>
<pre id="log-overture" class="log"></pre></div>
<div class="card"><h3>Crawler seeds</h3><form method="post" action="/admin/tools/seeds"><input type="hidden" name="csrf" value="{{ csrf }}"><textarea name="urls" rows="3" placeholder="One website URL per line"></textarea><br><button>Add to seeds.txt</button></form>
<label>Current seeds.txt</label><pre class="log">{{ seeds }}</pre>
<button onclick="run('discover')">Run discover</button> <button onclick="run('enrich')">Run enrich</button>
<pre id="log-discover" class="log"></pre><pre id="log-enrich" class="log"></pre></div>
<style>.log{background:#111;color:#9f9;padding:.6rem;border-radius:6px;min-height:2.5rem;max-height:240px;overflow:auto;white-space:pre-wrap}</style>
<script>
function watch(j){fetch('/admin/tools/status/'+j).then(r=>r.json()).then(d=>{document.getElementById('log-'+j).textContent=d.log;if(d.running)setTimeout(()=>watch(j),2000)})}
function run(j,f){const fd=f?new FormData(f):new FormData();if(!f)fd.append('csrf','{{ csrf }}');fetch('/admin/tools/run/'+j,{method:'POST',body:fd}).then(()=>watch(j));return false}
['overture','discover','enrich'].forEach(watch);
</script>{% endblock %}"""

def register(app):
    templates(app)["tools.html"] = TOOLS
    edit_tpl(app, "admin.html", "<!--nav-->", '<a class="btn" href="/admin/tools">Tools</a> <!--nav-->')
    def need():
        if not session.get("admin"): abort(403)
    def read_seeds(): return open(SEEDS, encoding="utf-8").read() if os.path.exists(SEEDS) else ""

    @app.route("/admin/tools")
    def admin_tools_page():
        need(); return render_template("tools.html", seeds=read_seeds(), days=SYNC_DAYS)

    @app.post("/admin/tools/seeds")
    def tools_seeds():
        need(); have = read_seeds(); cur = {l.strip() for l in have.splitlines()}
        new = [u.strip() for u in request.form.get("urls", "").splitlines()
               if u.strip().startswith(("http://", "https://")) and u.strip() not in cur]
        if new:
            with open(SEEDS, "a", encoding="utf-8") as f: f.write(("" if not have or have.endswith("\n") else "\n") + "\n".join(new) + "\n")
        flash(f"Added {len(new)} new seed(s).")
        return redirect("/admin/tools")

    @app.post("/admin/tools/run/<job>")
    def tools_run(job):
        need()
        if job not in JOBS: abort(404)
        extra = []
        if job == "overture":
            try: extra += ["--min-confidence", str(float(request.form.get("conf", 0.6)))]
            except ValueError: pass
            if request.form.get("approve"): extra.append("--approve")
        return jsonify(started=start(job, extra))

    @app.route("/admin/tools/status/<job>")
    def tools_status(job):
        need()
        if job not in JOBS: abort(404)
        return jsonify(JOBS[job])

    if SYNC_DAYS > 0 and not os.environ.get("KHOEBO_NO_BG"): threading.Thread(target=auto_loop, daemon=True).start()
