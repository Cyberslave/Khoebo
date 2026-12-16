"""Apply the admin bulk-approve patch to app.py in place.

Usage:
    python apply_patch.py

- Backs up app.py to app.py.bak (only if no backup exists yet)
- Idempotent: running twice is a no-op
- Verifies each insertion point before writing
"""
import os
import shutil
import sys

TARGET = "app.py"
BACKUP = "app.py.bak"

BULK_ROUTE = '''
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

'''

BULK_FORM = '''{% if pending %}
<form method="post" action="/admin/bulk/approve" style="margin-bottom:1rem">
  <button type="submit">Approve all {{ pending|length }}</button>
  <button type="submit" formaction="/admin/bulk/delete">Delete all {{ pending|length }}</button>
</form>
{% endif %}
'''

ROUTE_ANCHOR = '@app.route("/logout")'
PENDING_ANCHOR = '<h2>Pending ({{ pending|length }})</h2>\n'


def main():
    if not os.path.exists(TARGET):
        print(f"ERROR: {TARGET} not found. Run this from the project root.")
        sys.exit(1)

    with open(TARGET, "r", encoding="utf-8") as fh:
        src = fh.read()

    if "admin_bulk" in src and "Approve all" in src:
        print("Patch already applied. Nothing to do.")
        return

    changed = False

    # 1. Insert the bulk route before @app.route("/logout")
    if "admin_bulk" not in src:
        if ROUTE_ANCHOR not in src:
            print(f"ERROR: anchor {ROUTE_ANCHOR!r} not found in {TARGET}.")
            sys.exit(1)
        src = src.replace(ROUTE_ANCHOR, BULK_ROUTE + ROUTE_ANCHOR, 1)
        changed = True
        print("+ inserted /admin/bulk/<action> route")
    else:
        print("= route already present, skipping")

    # 2. Insert the bulk form after the Pending heading in admin.html template
    if "Approve all" not in src:
        if PENDING_ANCHOR not in src:
            print(f"ERROR: anchor {PENDING_ANCHOR!r} not found in {TARGET}.")
            print("The admin.html template may have been edited. "
                  "Add the form manually after the Pending heading.")
            sys.exit(1)
        src = src.replace(PENDING_ANCHOR, PENDING_ANCHOR + BULK_FORM, 1)
        changed = True
        print("+ inserted bulk approve/delete form into admin.html template")
    else:
        print("= bulk form already present, skipping")

    if not changed:
        print("No changes made.")
        return

    # Backup once, before first modification
    if not os.path.exists(BACKUP):
        shutil.copy2(TARGET, BACKUP)
        print(f"Backup written to {BACKUP}")

    with open(TARGET, "w", encoding="utf-8") as fh:
        fh.write(src)
    print(f"Patched {TARGET}. Restart the Flask app to pick up the changes.")


if __name__ == "__main__":
    main()