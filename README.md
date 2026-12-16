# Lesotho Directory
    pip install -r requirements.txt
    python import_osm.py          # fills the site from OpenStreetMap
    ADMIN_PASSWORD=yourpass SECRET_KEY=random python app.py    # http://localhost:5000
Crawlers: add site URLs to seeds.txt, then
    python crawler.py discover   # new finds go to /admin as pending
    python crawler.py enrich     # fills missing phone/email/description
Env vars: SITE_NAME, BASE_URL, ADSENSE_CLIENT (ca-pub-...), DB_PATH.
Deploy: gunicorn app:app   (keep directory.db on persistent storage)
Admin: /admin  (approve submissions, mark listings Featured)
