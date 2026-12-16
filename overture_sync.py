# overture_sync.py — silent background Overture Maps sync for Khoebo Lesotho
import os, sqlite3, time, logging, threading, subprocess, shutil, json
from datetime import datetime, timezone

log = logging.getLogger("khoebo.overture")

# ---------- config ----------
DB_PATH          = os.environ.get("DB_PATH", "directory.db")
OVERTURE_INTERVAL = int(os.environ.get("OVERTURE_SYNC_INTERVAL", str(7 * 24 * 3600)))  # weekly default
OVERTURE_ON_START = os.environ.get("OVERTURE_SYNC_ON_START", "0").lower() in ("1", "true", "yes")
OVERTURE_APPROVE  = os.environ.get("OVERTURE_AUTO_APPROVE", "0").lower() in ("1", "true", "yes")
OVERTURE_MIN_CONF = float(os.environ.get("OVERTURE_MIN_CONFIDENCE", "0.6"))
OVERTURE_JSONL    = os.environ.get("OVERTURE_JSONL", "lesotho_places.jsonl")
OVERTURE_LOCK     = os.environ.get("OVERTURE_LOCK_FILE", "/tmp/khoebo-overture.lock")

# Import the existing import script as a module so we don't duplicate logic
def _run_import(approve: bool = False) -> tuple[int, str | None]:
    """Run import_overture.py as a subprocess so failures can't crash us."""
    try:
        exe = shutil.which("python") or shutil.which("python3") or "python"
        cmd = [exe, "import_overture.py",
               "--file", OVERTURE_JSONL,
               "--min-confidence", str(OVERTURE_MIN_CONF)]
        if approve:
            cmd.append("--approve")
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        out = (r.stdout or "") + (r.stderr or "")
        if r.returncode != 0:
            return 0, out[-300:] or f"exit {r.returncode}"
        # parse "Imported N; skipped ..." line
        n = 0
        for line in (r.stdout or "").splitlines():
            if line.startswith("Imported "):
                try: n = int(line.split()[1].rstrip(";"))
                except Exception: pass
        return n, None
    except Exception as e:
        return 0, str(e)[:300]

def _download() -> tuple[bool, str | None]:
    """Download latest Lesotho places from Overture. Silent on failure."""
    try:
        exe = shutil.which("overturemaps")
        if not exe:
            return False, "overturemaps CLI not installed"
        r = subprocess.run(
            [exe, "download", "--bbox=27.0,-30.7,29.5,-28.5",
             "-t", "place", "-f", "geojsonseq", "-o", OVERTURE_JSONL],
            capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or f"exit {r.returncode}")[-300:]
        return True, None
    except Exception as e:
        return False, str(e)[:300]

def _record(source, fetched, inserted, skipped, error):
    try:
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("INSERT INTO sync_runs(source,fetched,inserted,skipped,error) "
                  "VALUES(?,?,?,?,?)", (source, fetched, inserted, skipped, error))
        c.commit(); c.close()
    except Exception:
        log.exception("overture sync_runs record failed")

def sync_once() -> tuple[int, int]:
    """One full cycle: download -> import -> record. Never raises."""
    started = time.time()
    try:
        ok, err = _download()
        if not ok:
            log.warning("overture download failed (silent): %s", err)
            _record("overture", 0, 0, 0, f"download: {err}")
            return 0, 0

        n, ierr = _run_import(approve=OVERTURE_APPROVE)
        if ierr:
            log.warning("overture import failed (silent): %s", ierr)
            _record("overture", 0, n, 0, f"import: {ierr}")
            return n, 0

        _record("overture", n, n, 0, None)
        log.info("overture sync done: imported=%d in %.1fs", n, time.time() - started)
        return n, 0
    except Exception as e:
        log.warning("overture sync failed (silent): %s", e)
        _record("overture", 0, 0, 0, str(e)[:300])
        return 0, 0

# ---------- background thread ----------
_thread = None
_stop = threading.Event()

def _acquire_lock():
    try:
        import fcntl
    except ImportError:
        return None
    try:
        f = open(OVERTURE_LOCK, "w")
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except (BlockingIOError, OSError):
        try: f.close()
        except Exception: pass
        return None

def _loop():
    lock = _acquire_lock()
    if lock is None and os.name != "nt":
        log.info("overture sync: another worker holds the lock, skipping thread")
        return
    try:
        if OVERTURE_ON_START:
            sync_once()
        while not _stop.wait(OVERTURE_INTERVAL):
            try:
                sync_once()
            except Exception:
                log.exception("unexpected overture loop error")
    finally:
        if lock:
            try: lock.close()
            except Exception: pass

def start_background_sync():
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="overture-sync", daemon=True)
    _thread.start()
    log.info("overture background sync started (interval=%ds)", OVERTURE_INTERVAL)

def stop_background_sync():
    _stop.set()
    if _thread:
        _thread.join(timeout=5)