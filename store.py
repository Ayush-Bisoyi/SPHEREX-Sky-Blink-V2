"""Storage and safety helpers for Sky Blink: database (SQLite or Postgres), bounded cache,
safe cache files (.npz, never pickle), frame images, rate limiter and circuit breaker."""
import hashlib, json, os, re, sqlite3, tempfile, threading, time
from collections import OrderedDict, defaultdict, deque
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
CACHE_DIR = Path(os.environ.get("SKYBLINK_CACHE") or HERE / "cache")      # saved copies (read-only is fine)
try:
    CACHE_DIR.mkdir(exist_ok=True)
except OSError:
    pass
FRAMES_DIR = Path(os.environ.get("SKYBLINK_FRAMES") or Path(tempfile.gettempdir()) / "skyblink-frames")
FRAMES_DIR.mkdir(parents=True, exist_ok=True)
DATABASE_URL = os.environ.get("DATABASE_URL")                              # set for Postgres (e.g. Neon)
PG = bool(DATABASE_URL)
SQLITE = Path(os.environ.get("SKYBLINK_DB") or ("/tmp/skyblink.db" if os.environ.get("VERCEL") else HERE / "skyblink.db"))


# ---------------------------------------------------------------- database
def q(sql, args=()):
    if PG:                                                                  # Postgres path (needs psycopg)
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(DATABASE_URL, row_factory=dict_row) as c:
            cur = c.execute(sql.replace("?", "%s"), args)
            return cur.fetchall() if cur.description else []
    c = sqlite3.connect(SQLITE)
    c.row_factory = sqlite3.Row
    try:
        rows = c.execute(sql, args).fetchall()
        c.commit()
        return [dict(r) for r in rows]
    finally:
        c.close()


def init_db():
    pk = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY"
    ts = "TIMESTAMP DEFAULT CURRENT_TIMESTAMP" if PG else "TEXT DEFAULT CURRENT_TIMESTAMP"
    f = "DOUBLE PRECISION"
    bl = "BYTEA" if PG else "BLOB"
    for sql in [
        f"CREATE TABLE IF NOT EXISTS saved(id {pk}, owner TEXT, name TEXT, ra {f}, dec {f}, fov {f}, det INTEGER, "
        f"view TEXT, bin INTEGER, target TEXT, note TEXT, created {ts})",
        f"CREATE TABLE IF NOT EXISTS searches(id {pk}, label TEXT, ra {f}, dec {f}, fov {f}, det INTEGER, created {ts})",
        f"CREATE TABLE IF NOT EXISTS candidates(id {pk}, owner TEXT, label TEXT, ra {f}, dec {f}, pm_ra {f}, pm_dec {f}, "
        f"n_det INTEGER, verdict TEXT, note TEXT, created {ts})",
        "CREATE TABLE IF NOT EXISTS votes(candidate_id INTEGER, owner TEXT, value INTEGER, PRIMARY KEY(candidate_id, owner))",
        f"CREATE TABLE IF NOT EXISTS watches(id {pk}, owner TEXT, label TEXT, ra {f}, dec {f}, visits INTEGER, created {ts})",
        f"CREATE TABLE IF NOT EXISTS reports(id {pk}, owner TEXT, title TEXT, category TEXT, target TEXT, ra {f}, dec {f}, fov {f}, "
        f"det INTEGER, view TEXT, bin INTEGER, description TEXT, link TEXT, author TEXT, created {ts})",
        f"CREATE TABLE IF NOT EXISTS proofs(id {pk}, report_id INTEGER, mime TEXT, caption TEXT, data {bl})",
        "CREATE TABLE IF NOT EXISTS report_votes(report_id INTEGER, owner TEXT, PRIMARY KEY(report_id, owner))",
        "CREATE TABLE IF NOT EXISTS report_flags(report_id INTEGER, owner TEXT, PRIMARY KEY(report_id, owner))",
        "CREATE INDEX IF NOT EXISTS idx_proofs_report ON proofs(report_id)",
    ]:
        q(sql)
    if not PG and "owner" not in [r["name"] for r in q("PRAGMA table_info(saved)")]:
        q("ALTER TABLE saved ADD COLUMN owner TEXT DEFAULT ''")             # upgrade older databases


# ---------------------------------------------------------------- bounded cache
class LRU:
    def __init__(self, n):
        self.n, self.d, self.lock = n, OrderedDict(), threading.Lock()

    def get(self, k):
        with self.lock:
            if k in self.d:
                self.d.move_to_end(k)
                return self.d[k]

    def put(self, k, v):
        with self.lock:
            self.d[k] = v
            self.d.move_to_end(k)
            while len(self.d) > self.n:
                self.d.popitem(last=False)

    def __len__(self):
        return len(self.d)


# ---------------------------------------------------------------- saved copies (no pickle)
def cpath(prefix, key, ext):
    return CACHE_DIR / f"{prefix}_{hashlib.md5(repr(key).encode()).hexdigest()[:16]}.{ext}"


def write_safe(path, data):
    try:
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
    except OSError:
        pass                                                                # read-only filesystem: skip saving


def save_raw(path, raw, total):
    meta = [{k: v for k, v in r.items() if k != "arr"} for r in raw]
    try:
        np.savez_compressed(path, arrs=np.stack([r["arr"] for r in raw]).astype("float32"),
                            meta=json.dumps({"total": total, "frames": meta}))
    except OSError:
        pass


def load_raw(path):
    with np.load(path, allow_pickle=False) as z:
        meta, arrs = json.loads(str(z["meta"])), z["arrs"]
    return [dict(m, arr=arrs[i]) for i, m in enumerate(meta["frames"])], meta["total"]


# ---------------------------------------------------------------- rendered frame images
def put_frame(png):
    name = hashlib.sha1(png).hexdigest()[:20] + ".png"
    p = FRAMES_DIR / name
    if not p.exists():
        p.write_bytes(png)
    return "/frames/" + name


def frame_path(name):
    return FRAMES_DIR / name if re.fullmatch(r"[0-9a-f]{20}\.png", name) else None


def prune_frames(max_age=6 * 3600):
    now = time.time()
    for p in FRAMES_DIR.glob("*.png"):
        try:
            if now - p.stat().st_mtime > max_age:
                p.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------- rate limit and circuit breaker
class Limiter:
    def __init__(self, per_min):
        self.per_min, self.hits, self.lock = per_min, defaultdict(deque), threading.Lock()

    def check(self, key):
        now = time.time()
        with self.lock:
            dq = self.hits[key]
            while dq and now - dq[0] > 60:
                dq.popleft()
            if len(dq) >= self.per_min:
                return False
            dq.append(now)
            return True


class Breaker:
    """After `threshold` failures in a row, stop calling the service for `cooldown` seconds."""
    def __init__(self, name, threshold=3, cooldown=60):
        self.name, self.threshold, self.cooldown, self.fails, self.open_until = name, threshold, cooldown, 0, 0.0

    def allow(self):
        return time.time() >= self.open_until

    def ok(self):
        self.fails = 0

    def fail(self):
        self.fails += 1
        if self.fails >= self.threshold:
            self.open_until, self.fails = time.time() + self.cooldown, 0

    def state(self):
        return {"name": self.name, "open": not self.allow(), "retry_in": max(0, round(self.open_until - time.time()))}


BREAKERS = {n: Breaker(n) for n in ("irsa", "irsa_tap", "gaia", "cds", "jpl")}
