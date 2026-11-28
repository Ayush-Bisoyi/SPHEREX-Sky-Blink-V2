"""SPHEREx Sky Blink backend.  Run: python -m uvicorn app:app --port 8000
Public NASA/IRSA, ESA, CDS and JPL services, so no API key is needed. See README.md.
Layout: app.py = pipeline and routes, store.py = database/caches/limits, movers.py = moving-object search."""
import base64, hmac, io, json, logging, math, os, re, sys, time, traceback, uuid, warnings
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

import numpy as np
import pyvo
import requests
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.time import Time
from astropy.utils.data import conf
from astropy.wcs import WCS
from astroquery.ipac.irsa import Irsa
from astroquery.vizier import Vizier
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field
from scipy.ndimage import map_coordinates

import movers
import store
from store import BREAKERS, q

warnings.filterwarnings("ignore")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("skyblink")
conf.remote_timeout = 120
app = FastAPI(title="SPHEREx Sky Blink")
HERE, CACHE_DIR = store.HERE, store.CACHE_DIR
OFFLINE = os.environ.get("SKYBLINK_OFFLINE") == "1"            # use saved copies first, never wait on the network
LIMITER = store.Limiter(int(os.environ.get("SKYBLINK_RATE", "60")))
RAW = store.LRU(int(os.environ.get("SKYBLINK_RAW_ENTRIES", "12")))   # bounded in-memory cache
PIX = 6.15 / 3600
COLLECTIONS = ["spherex_dr1", "spherex_qr3"]
EPOCH_YEARS = 26.0
MID = {1: 0.93, 2: 1.37, 3: 2.03, 4: 3.12, 5: 4.12, 6: 4.71}  # band centres (um), used only if a wavelength lookup fails
store.init_db()
store.prune_frames()


# ---------------------------------------------------------------- web plumbing
@app.middleware("http")
async def basics(request, call_next):
    t0 = time.time()
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    log.info("%s %s -> %s (%.0f ms)", request.method, request.url.path, resp.status_code, (time.time() - t0) * 1000)
    return resp


@app.exception_handler(Exception)
async def explain_errors(request, exc):
    traceback.print_exception(type(exc), exc, exc.__traceback__)
    return JSONResponse({"detail": f"Server error: {type(exc).__name__}: {str(exc)[:200]}"}, status_code=500)


def client_ip(request: Request):
    return (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[0].strip()


def guard(request: Request):
    if not LIMITER.check(client_ip(request)):
        raise HTTPException(429, "Too many requests: please wait a minute and try again.")


def owner(x_client_id: str = Header(None)):
    if not x_client_id or not re.fullmatch(r"[A-Za-z0-9-]{8,64}", x_client_id):
        raise HTTPException(400, "Missing or invalid X-Client-Id header.")
    return x_client_id


# ---------------------------------------------------------------- pipeline
def parse_position(ra, dec, name, pmra, pmdec):
    if name:
        nf = CACHE_DIR / "names.json"
        try:
            names = json.loads(nf.read_text()) if nf.exists() else {}
        except (OSError, ValueError):
            names = {}
        k = name.strip().lower()
        if k in names:
            c = SkyCoord(names[k][0] * u.deg, names[k][1] * u.deg)
        else:
            try:
                c = SkyCoord.from_name(name)
            except Exception:
                raise HTTPException(400, f"Could not resolve '{name}'. Enter RA and Dec instead.")
            names[k] = [float(c.ra.deg), float(c.dec.deg)]
            store.write_safe(nf, json.dumps(names))
    else:
        try:
            c = SkyCoord(float(ra) * u.deg, float(dec) * u.deg)
        except (TypeError, ValueError):
            try:
                c = SkyCoord(ra, dec, unit=(u.hourangle, u.deg))
            except Exception:
                raise HTTPException(400, "Could not read RA/Dec. Use degrees or e.g. 08h55m10.8s / -07d14m42s.")
    ra_d, dec_d = c.ra.deg, c.dec.deg
    if pmra or pmdec:
        dec_d += pmdec / 3.6e6 * EPOCH_YEARS
        ra_d += pmra / 3.6e6 * EPOCH_YEARS / np.cos(np.radians(dec_d))
    return float(ra_d), float(dec_d)


def clean(size, n, bin_):
    return min(max(size, 0.02), 0.5), min(max(n, 3), 60), min(max(bin_, 1), 16)


def to_png(img, diff=False):
    if diff:                                       # signed difference: grey = no change
        sc = np.nanpercentile(np.abs(img), 99)
        s = 0.5 + 0.5 * np.arcsinh(img / (sc if sc > 0 else 1) * 5) / np.arcsinh(5)
    else:
        img = img - np.nanmedian(img)
        lo, hi = np.nanpercentile(img, [2, 99.7])
        if not np.isfinite(lo) or hi <= lo:
            hi = lo + 1
        s = np.arcsinh(np.clip((img - lo) / (hi - lo), 0, None) * 10) / np.arcsinh(10)
    arr = (np.clip(np.nan_to_num(s), 0, 1) * 255).astype("uint8")[::-1]   # north up
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return store.put_frame(buf.getvalue())         # served as a file, not embedded in JSON


def pix_flux(a, x, y):
    """Mean of the 3x3 pixels at (x, y) minus the median of a surrounding ring (MJy/sr above local background)."""
    yy, xx = np.indices(a.shape)
    rr = np.hypot(xx - x, yy - y)
    ring = (rr > 5) & (rr < max(8, min(12, a.shape[1] // 2)))
    bg = np.nanmedian(a[ring]) if np.isfinite(a[ring]).any() else np.nanmedian(a)
    return float(np.nanmean(a[max(y - 1, 0):y + 2, max(x - 1, 0):x + 2]) - bg)


def fetch(job):
    url, mjd, det, tw, shape, ra, dec = job
    for attempt in range(3):
        try:
            with fits.open(url, memmap=False) as h:
                data = h["IMAGE"].data.astype("float32")
                hdr = h["IMAGE"].header
                wcs = WCS(hdr)
                try:
                    flagged = float(np.mean(h["FLAGS"].data != 0)) * 100
                except Exception:
                    flagged = None
                try:                               # wavelength at the target pixel from the spectral WCS
                    px, py = wcs.world_to_pixel(SkyCoord(ra * u.deg, dec * u.deg))
                    sw = WCS(hdr, h, key="W", fix=False)
                    wave = float(sw.pixel_to_world(px, py)[0].to(u.um).value)
                except Exception:
                    wave = None
            break
        except Exception:
            time.sleep(2 * (attempt + 1))
    else:
        return None
    yy, xx = np.indices(shape)
    ix, iy = wcs.world_to_pixel(tw.pixel_to_world(xx, yy))
    out = map_coordinates(data, [iy, ix], order=1, mode="constant", cval=np.nan)
    if not np.isfinite(out).any():
        return None
    c = shape[0] // 2
    return {"arr": out, "mjd": mjd, "t": Time(mjd, format="mjd").iso[:16], "det": int(det), "wave": wave,
            "flux": pix_flux(out, c, c), "flagged": flagged}


def sia_query(pos, tries=4):
    """IRSA's SIA service sometimes answers 502/503 for a moment: retry, and trip a circuit breaker if it stays down."""
    br = BREAKERS["irsa"]
    if not br.allow():
        raise HTTPException(503, "IRSA is temporarily marked unavailable after repeated failures; retrying shortly.")
    err = None
    for i in range(tries):
        try:
            res = Irsa.query_sia(pos=pos, collection=COLLECTIONS)
            br.ok()
            return res
        except Exception as e:
            err = e
            log.warning("IRSA SIA attempt %d failed: %s", i + 1, type(e).__name__)
            if i < tries - 1:
                time.sleep(3 * (i + 1))
    br.fail()
    raise HTTPException(503, f"IRSA's search service did not respond ({type(err).__name__}). "
                             "This is usually temporary on IRSA's side; try again in a minute.")


def fetch_live(ra_d, dec_d, size, det, n, tries=4, progress=None):
    tbl = sia_query((SkyCoord(ra_d * u.deg, dec_d * u.deg), 1 * u.arcsec), tries)
    names = np.array([str(b) for b in tbl["energy_bandpassname"]])
    cap = n if det else max(5, n // 3)
    rows, total = [], 0
    for d in ([det] if det else range(1, 7)):
        sub = tbl[names == f"SPHEREx-D{d}"]
        total += len(sub)
        if not len(sub):
            continue
        sub.sort("t_min")
        if len(sub) > cap:
            sub = sub[np.unique(np.linspace(0, len(sub) - 1, cap).astype(int))]
        rows += [(r, d) for r in sub]
    if not rows:
        raise HTTPException(404, "No SPHEREx images cover this position (try another detector or position).")
    nx = int(round(size / PIX))
    tw = WCS(naxis=2)
    tw.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    tw.wcs.crval = [ra_d, dec_d]
    tw.wcs.crpix = [(nx + 1) / 2, (nx + 1) / 2]
    tw.wcs.cdelt = [-PIX, PIX]
    jobs = [(f"{r['access_url']}?center={ra_d},{dec_d}d&size={size}", float(r["t_min"]), d, tw, (nx, nx), ra_d, dec_d)
            for r, d in rows]
    if progress:
        progress(0, len(jobs))
    raw = []
    with ThreadPoolExecutor(8) as ex:
        for i, f in enumerate(ex.map(fetch, jobs)):
            if f:
                raw.append(f)
            if progress:
                progress(i + 1, len(jobs))
    if not raw:
        raise HTTPException(502, "IRSA returned no usable cutouts. Try again in a moment.")
    return raw, total


def get_raw(ra_d, dec_d, size, det, n, progress=None):
    """Live data first; a saved .npz copy is the fallback (or the first choice in offline mode)."""
    key = (round(ra_d, 5), round(dec_d, 5), size, det, n)
    hit = RAW.get(key)
    if hit:
        return hit
    f = store.cpath("raw", key, "npz")
    if OFFLINE and f.exists():
        raw, total = store.load_raw(f)
        RAW.put(key, (raw, total, "saved"))
        return raw, total, "saved"
    try:
        raw, total = fetch_live(ra_d, dec_d, size, det, n, tries=1 if f.exists() else 4, progress=progress)
    except Exception:
        if f.exists():                             # IRSA unreachable: serve the saved copy (live is retried next time)
            raw, total = store.load_raw(f)
            return raw, total, "saved"
        raise
    store.save_raw(f, raw, total)
    RAW.put(key, (raw, total, "live"))
    return raw, total, "live"


def avg(xs):
    xs = [x for x in xs if x is not None and np.isfinite(x)]
    return round(float(np.mean(xs)), 2) if xs else None


def rms(a):
    v = 1.4826 * np.nanmedian(np.abs(a - np.nanmedian(a)))
    return round(float(v), 3) if np.isfinite(v) else None


def render(raw, view, k):
    out = []
    for d in sorted({r["det"] for r in raw}):
        g = sorted([r for r in raw if r["det"] == d], key=lambda r: r["mjd"])
        arrs = np.array([r["arr"] for r in g])
        if view == "bands":                        # add everything from one detector array -> higher S/N
            m = np.nanmean(arrs, 0)
            out.append({"img": to_png(m), "t": f"{len(g)} exposures stacked", "det": d, "rms": rms(m),
                        "mjd": float(np.mean([r["mjd"] for r in g])), "wave": avg([r["wave"] for r in g]),
                        "flux": avg([r["flux"] for r in g]), "flagged": avg([r["flagged"] for r in g])})
            continue
        if view == "diff":                         # remove the static sky; movers show as +/- pairs
            arrs = arrs - np.nanmedian(arrs, 0)
        for i in range(0, len(g), k):
            sl = g[i:i + k]
            m = np.nanmean(arrs[i:i + k], 0)
            out.append({"img": to_png(m, view == "diff"), "rms": rms(m), "det": d,
                        "t": sl[0]["t"] + (f" (avg of {len(sl)})" if len(sl) > 1 else ""),
                        "mjd": float(np.mean([r["mjd"] for r in sl])), "wave": avg([r["wave"] for r in sl]),
                        "flux": avg([r["flux"] for r in sl]), "flagged": avg([r["flagged"] for r in sl])})
    return out


def compute_frames(ra_d, dec_d, size, det, n, view, bin_, label, progress=None):
    raw, total, src = get_raw(ra_d, dec_d, size, det, n, progress)
    try:                                           # search log for the Home page (skip repeats of the same target)
        last = q("SELECT label FROM searches ORDER BY id DESC LIMIT 1")
        if not last or last[0]["label"] != label:
            q("INSERT INTO searches(label,ra,dec,fov,det) VALUES (?,?,?,?,?)", (label, ra_d, dec_d, round(size * 60, 2), det))
    except Exception:
        pass
    fr = render(raw, view, bin_)
    sp = sorted([(f["wave"] if f["wave"] is not None else MID[f["det"]], f["flux"], f["det"], f["wave"] is None)
                 for f in fr if f["flux"] is not None], key=lambda p: p[0])
    lc = sorted([(f["mjd"], f["flux"], f["det"], f["wave"]) for f in fr if f["flux"] is not None], key=lambda p: p[0])
    return {"ra": ra_d, "dec": dec_d, "size": size, "source": src, "available": total, "frames": fr,
            "spectrum": {"wave": [p[0] for p in sp], "flux": [p[1] for p in sp], "det": [p[2] for p in sp],
                         "approx": any(p[3] for p in sp)},
            "lightcurve": {"mjd": [p[0] for p in lc], "flux": [p[1] for p in lc], "det": [p[2] for p in lc],
                           "wave": [p[3] for p in lc]}}


def _args(ra, dec, name, pmra, pmdec, size, n, bin_=1):
    size, n, bin_ = clean(size, n, bin_)
    ra_d, dec_d = parse_position(ra, dec, name, pmra, pmdec)
    return ra_d, dec_d, size, n, bin_


# ---------------------------------------------------------------- frames, jobs, exports
@app.get("/api/frames")
def frames(ra: str = None, dec: str = None, name: str = None, pmra: float = 0, pmdec: float = 0,
           size: float = 0.1, det: int = 0, n: int = 20, view: str = "frames", bin: int = 1, label: str = None,
           _rl=Depends(guard)):
    ra_d, dec_d, size, n, bin = _args(ra, dec, name, pmra, pmdec, size, n, bin)
    return compute_frames(ra_d, dec_d, size, det, n, view, bin, (label or name or f"{ra_d:.4f}, {dec_d:+.4f}")[:80])


JOBS, POOL = {}, ThreadPoolExecutor(2)


def _run(jid, kw):
    job = JOBS[jid]
    try:
        job["result"] = compute_frames(progress=lambda d, t: job.update(done=d, total=t), **kw)
        job["status"] = "done"
    except HTTPException as e:
        job.update(status="error", error=e.detail)
    except Exception as e:
        traceback.print_exc()
        job.update(status="error", error=f"{type(e).__name__}: {str(e)[:160]}")
    job["finished"] = time.time()


@app.post("/api/jobs")
def job_start(ra: str = None, dec: str = None, name: str = None, pmra: float = 0, pmdec: float = 0,
              size: float = 0.1, det: int = 0, n: int = 20, view: str = "frames", bin: int = 1, label: str = None,
              _rl=Depends(guard)):
    """Start the (slow) download and processing in the background; poll GET /api/jobs/{id} for progress."""
    ra_d, dec_d, size, n, bin = _args(ra, dec, name, pmra, pmdec, size, n, bin)
    for k in [k for k, j in JOBS.items() if j.get("finished", time.time()) < time.time() - 600]:
        JOBS.pop(k, None)
    jid = uuid.uuid4().hex[:12]
    JOBS[jid] = {"status": "running", "done": 0, "total": 0}
    POOL.submit(_run, jid, dict(ra_d=ra_d, dec_d=dec_d, size=size, det=det, n=n, view=view, bin_=bin,
                                label=(label or name or f"{ra_d:.4f}, {dec_d:+.4f}")[:80]))
    return {"id": jid}


@app.get("/api/jobs/{jid}")
def job_get(jid: str):
    j = JOBS.get(jid)
    if not j:
        raise HTTPException(404, "Unknown or expired job.")
    return {k: j.get(k) for k in ("status", "done", "total", "error", "result")}


@app.get("/frames/{name}")
def frame_file(name: str):
    p = store.frame_path(name)
    if not p or not p.exists():
        raise HTTPException(404, "Frame not found (it may have expired).")
    return FileResponse(p, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/api/export")
def export_gif(ra: str = None, dec: str = None, name: str = None, pmra: float = 0, pmdec: float = 0,
               size: float = 0.1, det: int = 0, n: int = 20, view: str = "frames", bin: int = 1, label: str = None,
               fps: int = 3, _rl=Depends(guard)):
    ra_d, dec_d, size, n, bin = _args(ra, dec, name, pmra, pmdec, size, n, bin)
    res = compute_frames(ra_d, dec_d, size, det, n, view, bin, (label or name or f"{ra_d:.4f}, {dec_d:+.4f}")[:80])
    imgs = [Image.open(store.frame_path(f["img"].rsplit("/", 1)[-1])).convert("RGB").resize((480, 480), Image.LANCZOS)
            for f in res["frames"]]
    buf = io.BytesIO()
    imgs[0].save(buf, format="GIF", save_all=True, append_images=imgs[1:], duration=int(1000 / min(max(fps, 1), 10)), loop=0)
    return Response(buf.getvalue(), media_type="image/gif", headers={"Content-Disposition": 'attachment; filename="skyblink.gif"'})


# ---------------------------------------------------------------- analysis: pixel spectrum, movers
@app.get("/api/spectrum")
def pixel_spectrum(fx: float, fy: float, ra: str = None, dec: str = None, name: str = None, pmra: float = 0,
                   pmdec: float = 0, size: float = 0.1, det: int = 0, n: int = 20, _rl=Depends(guard)):
    """Spectrum at any pixel of the displayed image (fx, fy = 0..1 from the top-left). Uses the centre wavelength of
    each exposure, which is accurate to about 1% across a patch."""
    ra_d, dec_d, size, n, _ = _args(ra, dec, name, pmra, pmdec, size, n)
    raw, total, src = get_raw(ra_d, dec_d, size, det, n)
    ny, nx = raw[0]["arr"].shape
    x, y = int(round(min(max(fx, 0), 1) * (nx - 1))), int(round((1 - min(max(fy, 0), 1)) * (ny - 1)))
    pts = sorted([(r["wave"] if r["wave"] is not None else MID[r["det"]], pix_flux(r["arr"], x, y), r["det"], r["wave"] is None)
                  for r in raw], key=lambda p: p[0])
    pts = [p for p in pts if np.isfinite(p[1])]
    return {"wave": [p[0] for p in pts], "flux": [p[1] for p in pts], "det": [p[2] for p in pts], "approx": any(p[3] for p in pts),
            "east": round(-(x - (nx - 1) / 2) * PIX * 3600, 1), "north": round((y - (ny - 1) / 2) * PIX * 3600, 1), "source": src}


@app.get("/api/movers")
def find_movers(ra: str = None, dec: str = None, name: str = None, pmra: float = 0, pmdec: float = 0,
                size: float = 0.1, det: int = 0, n: int = 20, sigma: float = 5.0, max_pm: float = 15.0,
                jpl: bool = True, _rl=Depends(guard)):
    """Experimental: link point sources across exposures, keep the ones that drift, and compare them with
    Gaia (known stars) and NASA/JPL SB-IDENT (known asteroids and comets)."""
    ra_d, dec_d, size, n, _ = _args(ra, dec, name, pmra, pmdec, size, n)
    raw, total, src = get_raw(ra_d, dec_d, size, det, n)
    tracks = movers.find_tracks(raw, PIX * 3600, min(max(sigma, 3), 10), min(max(max_pm, 1), 200))[:12]
    try:
        gaia = catalog_rows(ra_d, dec_d, size, "gaia")[0]
    except Exception:
        gaia = []
    checked = 0
    for t in tracks:
        t["ra"], t["dec"] = movers.offsets_to_radec(ra_d, dec_d, t["east"], t["north"])
        g = movers.match_gaia(t, ra_d, dec_d, gaia)
        if g:
            t["verdict"] = "known_star"
            t["verdict_text"] = (f"Likely a known Gaia star (G={g['g']:.1f}, {g['sep']:.0f}\u2033 away)" if g["g"] is not None
                                 else f"Likely a known Gaia star ({g['sep']:.0f}\u2033 away)") + ("" if g["pm_ok"] else "; its motion differs from Gaia's")
        elif jpl and checked < 5 and BREAKERS["jpl"].allow():
            checked += 1
            try:
                bodies = movers.known_small_bodies(ra_d, dec_d, t["mjd_mid"], half_deg=size / 2)
                BREAKERS["jpl"].ok()
                near = sorted(((math.hypot(b["east"] - t["east"], b["north"] - t["north"]), b) for b in bodies), key=lambda p: p[0])
                if near and near[0][0] <= 30:
                    t["verdict"], t["verdict_text"] = "known_body", f"Possible known small body: {near[0][1]['name']} ({near[0][0]:.0f}\u2033 away)"
                else:
                    t["verdict"], t["verdict_text"] = "unexplained", "Unexplained motion: no Gaia star or known small body nearby. Worth a closer look."
            except Exception:
                BREAKERS["jpl"].fail()
                t["verdict"], t["verdict_text"] = "unchecked", "Not matched to Gaia; the JPL known-object check was unavailable."
        else:
            t["verdict"], t["verdict_text"] = "unchecked", "Not matched to Gaia; known small bodies were not checked."
    return {"ra": ra_d, "dec": dec_d, "source": src, "n_frames": len(raw), "tracks": tracks}


# ---------------------------------------------------------------- catalogues and context picture
def num(x):
    return None if np.ma.is_masked(x) or x is None else float(x)


IRSA_TAP, GAIA_TAP = "https://irsa.ipac.caltech.edu/TAP", "https://gea.esac.esa.int/tap-server/tap"


def tap(url, adql, br, tries=3):
    """ADQL query with retries; the circuit breaker stops hammering a service that is down."""
    if not br.allow():
        raise RuntimeError("service temporarily marked unavailable")
    err = None
    for i in range(tries):
        try:
            t = pyvo.dal.TAPService(url).run_sync(adql).to_table()
            br.ok()
            return t
        except Exception as e:
            err = e
            if i < tries - 1:
                time.sleep(1.5 * (i + 1))
    br.fail()
    raise err


def _catalog_live(ra, dec, size, cat):
    cone = f"CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {ra}, {dec}, {size * 0.75}))=1"
    try:
        if cat == "wise":      # AllWISE source catalogue (IRSA TAP): [ra, dec, W1 mag]
            t = tap(IRSA_TAP, f"SELECT TOP 400 ra, dec, w1mpro FROM allwise_p3as_psd WHERE {cone} ORDER BY w1mpro", BREAKERS["irsa_tap"])
            return [(num(r["ra"]), num(r["dec"]), num(r["w1mpro"])) for r in t]
        try:                   # Gaia DR3 (ESA TAP, VizieR as backup): [ra, dec, G mag, pmra, pmdec] (epoch 2016.0)
            t = tap(GAIA_TAP, f"SELECT TOP 400 ra, dec, phot_g_mean_mag, pmra, pmdec FROM gaiadr3.gaia_source "
                              f"WHERE {cone} ORDER BY phot_g_mean_mag", BREAKERS["gaia"])
            return [(num(r["ra"]), num(r["dec"]), num(r["phot_g_mean_mag"]), num(r["pmra"]), num(r["pmdec"])) for r in t]
        except Exception:
            v = Vizier(columns=["RA_ICRS", "DE_ICRS", "Gmag", "pmRA", "pmDE"], row_limit=400)
            t = v.query_region(SkyCoord(ra * u.deg, dec * u.deg), radius=size * 0.75 * u.deg, catalog="I/355/gaiadr3")[0]
            return [(num(r["RA_ICRS"]), num(r["DE_ICRS"]), num(r["Gmag"]), num(r["pmRA"]), num(r["pmDE"])) for r in t]
    except Exception as e:
        raise RuntimeError(f"{cat} catalog query failed: {str(e)[:160]}")


def catalog_rows(ra, dec, size, cat):
    f = store.cpath("cat", (cat, round(ra, 4), round(dec, 4), round(size, 4)), "json")
    if OFFLINE and f.exists():
        return json.loads(f.read_text()), "saved"
    try:
        rows = _catalog_live(ra, dec, size, cat)
    except Exception:
        if f.exists():
            return json.loads(f.read_text()), "saved"
        raise
    store.write_safe(f, json.dumps(rows))
    return rows, "live"


@app.get("/api/catalog")
def catalog(ra: float, dec: float, size: float = 0.1, cat: str = "gaia", _rl=Depends(guard)):
    try:
        rows, src = catalog_rows(ra, dec, size, cat)
    except Exception as e:
        raise HTTPException(502, str(e)[:200])
    return {"cat": cat, "sources": rows, "source": src}


HIPS = ["https://alasky.cds.unistra.fr/hips-image-services/hips2fits",
        "https://alaskybis.cds.unistra.fr/hips-image-services/hips2fits"]   # CDS runs two independent endpoints


@app.get("/api/context")
def context(ra: float, dec: float, fov: float = 0.3, _rl=Depends(guard)):
    """WISE colour picture of the field (CDS hips2fits), fetched by the server and saved."""
    f = store.cpath("ctx", (round(ra, 4), round(dec, 4), round(fov, 3)), "jpg")
    if OFFLINE and f.exists():
        return FileResponse(f, media_type="image/jpeg")
    err = None
    for url in HIPS:
        try:
            r = requests.get(url, timeout=40, params={"hips": "CDS/P/allWISE/color", "width": 640, "height": 480, "fov": fov,
                                                      "projection": "TAN", "coordsys": "icrs", "ra": ra, "dec": dec, "format": "jpg"})
            r.raise_for_status()
            if "image" not in r.headers.get("content-type", ""):
                raise ValueError("reply was not an image: " + r.text[:80])
            store.write_safe(f, r.content)
            err = None
            if f.exists():
                break
            return Response(r.content, media_type="image/jpeg")
        except Exception as e:
            err = e
    if err is not None and not f.exists():
        raise HTTPException(502, f"CDS image service failed: {type(err).__name__}: {str(err)[:120]}")
    return FileResponse(f, media_type="image/jpeg")


# ---------------------------------------------------------------- database-backed features (scoped to a browser id)
class Saved(BaseModel):
    name: str = Field(max_length=80)
    ra: float
    dec: float
    fov: float = 6
    det: int = Field(0, ge=0, le=6)
    view: str = Field("frames", max_length=10)
    bin: int = Field(1, ge=1, le=16)
    target: str = Field("", max_length=30)
    note: str = Field("", max_length=500)


@app.get("/api/saved")
def saved_list(me: str = Depends(owner)):
    return q("SELECT id,name,ra,dec,fov,det,view,bin,target,note,created FROM saved WHERE owner=? ORDER BY id DESC LIMIT 100", (me,))


@app.post("/api/saved")
def saved_add(s: Saved, me: str = Depends(owner)):
    q("INSERT INTO saved(owner,name,ra,dec,fov,det,view,bin,target,note) VALUES (?,?,?,?,?,?,?,?,?,?)",
      (me, s.name, s.ra, s.dec, s.fov, s.det, s.view, s.bin, s.target, s.note))
    return {"ok": True}


@app.delete("/api/saved/{sid}")
def saved_delete(sid: int, me: str = Depends(owner)):
    q("DELETE FROM saved WHERE id=? AND owner=?", (sid, me))
    return {"ok": True}


@app.get("/api/recent")
def recent():
    return {"recent": q("SELECT label,ra,dec,fov,det,created FROM searches ORDER BY id DESC LIMIT 8"),
            "popular": q("SELECT label, COUNT(*) AS n, MAX(ra) AS ra, MAX(dec) AS dec, MAX(fov) AS fov, MAX(det) AS det "
                         "FROM searches GROUP BY label ORDER BY n DESC LIMIT 6")}


class Cand(BaseModel):
    label: str = Field(max_length=80)
    ra: float
    dec: float
    pm_ra: float = 0
    pm_dec: float = 0
    n_det: int = Field(0, ge=0, le=500)
    verdict: str = Field("", max_length=200)
    note: str = Field("", max_length=500)


class Vote(BaseModel):
    value: int = Field(ge=-1, le=1)


@app.post("/api/candidates")
def cand_add(c: Cand, me: str = Depends(owner)):
    q("INSERT INTO candidates(owner,label,ra,dec,pm_ra,pm_dec,n_det,verdict,note) VALUES (?,?,?,?,?,?,?,?,?)",
      (me, c.label, c.ra, c.dec, c.pm_ra, c.pm_dec, c.n_det, c.verdict, c.note))
    return {"ok": True}


@app.get("/api/candidates")
def cand_list(me: str = Depends(owner)):
    cols = "c.id,c.label,c.ra,c.dec,c.pm_ra,c.pm_dec,c.n_det,c.verdict,c.note,c.created"
    return q(f"SELECT {cols}, COALESCE(SUM(v.value),0) AS score, COUNT(v.value) AS votes, "
             f"COALESCE(MAX(CASE WHEN v.owner=? THEN v.value END),0) AS mine FROM candidates c "
             f"LEFT JOIN votes v ON v.candidate_id=c.id GROUP BY {cols} ORDER BY score DESC, c.id DESC LIMIT 100", (me,))


@app.post("/api/candidates/{cid}/vote")
def cand_vote(cid: int, v: Vote, me: str = Depends(owner)):
    if not q("SELECT id FROM candidates WHERE id=?", (cid,)):
        raise HTTPException(404, "Unknown candidate.")
    q("INSERT INTO votes(candidate_id,owner,value) VALUES (?,?,?) "
      "ON CONFLICT(candidate_id,owner) DO UPDATE SET value=excluded.value", (cid, me, v.value))
    return {"ok": True}


class Watch(BaseModel):
    label: str = Field(max_length=80)
    ra: float
    dec: float


def visit_count(ra, dec):
    return len(sia_query((SkyCoord(ra * u.deg, dec * u.deg), 1 * u.arcsec)))


@app.post("/api/watches")
def watch_add(w: Watch, me: str = Depends(owner), _rl=Depends(guard)):
    visits = visit_count(w.ra, w.dec)
    q("INSERT INTO watches(owner,label,ra,dec,visits) VALUES (?,?,?,?,?)", (me, w.label, w.ra, w.dec, visits))
    return {"visits": visits}


@app.get("/api/watches")
def watch_list(me: str = Depends(owner)):
    return q("SELECT id,label,ra,dec,visits,created FROM watches WHERE owner=? ORDER BY id DESC LIMIT 50", (me,))


@app.post("/api/watches/check")
def watch_check(me: str = Depends(owner), _rl=Depends(guard)):
    """Re-count SPHEREx visits for the watched positions (in-app only: there is no email or push)."""
    out = []
    for w in q("SELECT id,label,ra,dec,visits FROM watches WHERE owner=? ORDER BY id DESC LIMIT 10", (me,)):
        try:
            now = visit_count(w["ra"], w["dec"])
            q("UPDATE watches SET visits=? WHERE id=?", (now, w["id"]))
            out.append({"id": w["id"], "label": w["label"], "visits": now, "new": now - (w["visits"] or 0)})
        except HTTPException as e:
            out.append({"id": w["id"], "label": w["label"], "error": e.detail})
    return out


# ---------------------------------------------------------------- community reports, with proof images
CATEGORIES = {"moving", "variable", "spectrum", "data", "other"}
SUBMIT_LIMITER = store.Limiter(int(os.environ.get("SKYBLINK_SUBMITS", "5")))   # new reports per minute per visitor
MAX_PROOF_BYTES, MAX_REPORTS_PER_OWNER = 2_500_000, 50


class Report(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    category: str = "other"
    target: str = Field("", max_length=80)
    description: str = Field(min_length=10, max_length=2000)
    link: str = Field("", max_length=300)
    author: str = Field("", max_length=40)
    ra: Optional[float] = None
    dec: Optional[float] = None
    fov: float = 6
    det: int = Field(0, ge=0, le=6)
    view: str = Field("frames", max_length=10)
    bin: int = Field(1, ge=1, le=16)
    proofs: List[str] = []


def txt(s):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s).strip()


def clean_image(data_url):
    """Check that a proof really is an image, strip its metadata by re-encoding it, and keep it small."""
    m = re.fullmatch(r"data:image/(png|jpeg|jpg|gif|webp);base64,([A-Za-z0-9+/=\s]+)", data_url or "")
    if not m:
        raise HTTPException(422, "Proofs must be PNG, JPEG, GIF or WebP images.")
    try:
        raw = base64.b64decode(m.group(2))
    except Exception:
        raise HTTPException(422, "A proof image could not be read.")
    if len(raw) > MAX_PROOF_BYTES:
        raise HTTPException(413, "Each proof image must be under 2.5 MB.")
    try:
        Image.open(io.BytesIO(raw)).verify()
        im = Image.open(io.BytesIO(raw))
        if im.width * im.height > 25_000_000:
            raise ValueError("too many pixels")
        if im.format == "GIF":
            if len(raw) > 1_500_000:
                raise HTTPException(413, "GIF proofs must be under 1.5 MB.")
            return raw, "image/gif"
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bgd = Image.new("RGB", im.size, (11, 18, 38))
            bgd.paste(im, mask=im.split()[-1])
            im = bgd
        else:
            im = im.convert("RGB")
        im.thumbnail((1600, 1600))
        out = io.BytesIO()
        im.save(out, "PNG", optimize=True)
        if out.tell() > 900_000:
            out = io.BytesIO()
            im.save(out, "JPEG", quality=82)
            if out.tell() > 900_000:
                raise HTTPException(413, "That image is too detailed to store; please crop or shrink it.")
            return out.getvalue(), "image/jpeg"
        return out.getvalue(), "image/png"
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(422, "That file is not a valid image.")


def submit_guard(request: Request):
    if not SUBMIT_LIMITER.check(client_ip(request)):
        raise HTTPException(429, "You are submitting too quickly: please wait a minute.")


def _purge(rid):
    for t in ("proofs", "report_votes", "report_flags"):
        q(f"DELETE FROM {t} WHERE report_id=?", (rid,))
    q("DELETE FROM reports WHERE id=?", (rid,))


@app.post("/api/reports")
def report_add(r: Report, me: str = Depends(owner), _rl=Depends(submit_guard)):
    if r.category not in CATEGORIES:
        raise HTTPException(422, "Unknown report type.")
    if len(r.proofs) > 3:
        raise HTTPException(422, "Up to 3 proof images per report.")
    if r.link and not re.fullmatch(r"https?://[^\s<>\"']{3,290}", r.link):
        raise HTTPException(422, "The evidence link must start with http:// or https://.")
    if q("SELECT COUNT(*) AS n FROM reports WHERE owner=?", (me,))[0]["n"] >= MAX_REPORTS_PER_OWNER:
        raise HTTPException(429, "Report limit reached for this browser.")
    imgs = [clean_image(p) for p in r.proofs]              # validate everything before saving anything
    q("INSERT INTO reports(owner,title,category,target,ra,dec,fov,det,view,bin,description,link,author) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
      (me, txt(r.title), r.category, txt(r.target), r.ra, r.dec, r.fov, r.det, r.view, r.bin, txt(r.description), r.link, txt(r.author)))
    rid = q("SELECT id FROM reports WHERE owner=? ORDER BY id DESC LIMIT 1", (me,))[0]["id"]
    for data, mime in imgs:
        q("INSERT INTO proofs(report_id,mime,caption,data) VALUES (?,?,?,?)", (rid, mime, "", data))
    return {"id": rid}


@app.get("/api/reports")
def report_list(category: str = "", sort: str = "new", limit: int = 10, offset: int = 0, me: str = Depends(owner)):
    """Public feed. Reports flagged by 3 or more people are hidden (except from their author)."""
    limit, offset = min(max(limit, 1), 30), max(offset, 0)
    where, args = "(SELECT COUNT(*) FROM report_flags f WHERE f.report_id=r.id) < 3 OR r.owner=?", [me]
    if category in CATEGORIES:
        where, args = f"({where}) AND r.category=?", args + [category]
    order = "helpful DESC, r.id DESC" if sort == "helpful" else "r.id DESC"
    rows = q("SELECT r.id, r.title, r.category, r.target, r.ra, r.dec, r.fov, r.det, r.view, r.bin, r.description, r.link, r.author, r.created, "
             "(SELECT COUNT(*) FROM report_votes v WHERE v.report_id=r.id) AS helpful, "
             "(SELECT COUNT(*) FROM report_votes v WHERE v.report_id=r.id AND v.owner=?) AS mine_helpful, "
             f"CASE WHEN r.owner=? THEN 1 ELSE 0 END AS mine FROM reports r WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
             [me, me] + args + [limit, offset])
    ids = [r["id"] for r in rows]
    proofs = q(f"SELECT id, report_id FROM proofs WHERE report_id IN ({','.join('?' * len(ids))}) ORDER BY id", ids) if ids else []
    for r in rows:
        r["proofs"] = [p["id"] for p in proofs if p["report_id"] == r["id"]]
    return rows


@app.get("/api/proofs/{pid}")
def proof_file(pid: int):
    rows = q("SELECT mime,data FROM proofs WHERE id=?", (pid,))
    if not rows:
        raise HTTPException(404, "Proof not found.")
    return Response(bytes(rows[0]["data"]), media_type=rows[0]["mime"],
                    headers={"Cache-Control": "public, max-age=86400", "Content-Security-Policy": "default-src 'none'"})


@app.post("/api/reports/{rid}/helpful")
def report_helpful(rid: int, v: Vote, me: str = Depends(owner)):
    if not q("SELECT id FROM reports WHERE id=?", (rid,)):
        raise HTTPException(404, "Unknown report.")
    if v.value > 0:
        q("INSERT INTO report_votes(report_id,owner) VALUES (?,?) ON CONFLICT DO NOTHING", (rid, me))
    else:
        q("DELETE FROM report_votes WHERE report_id=? AND owner=?", (rid, me))
    return {"ok": True}


@app.post("/api/reports/{rid}/flag")
def report_flag(rid: int, me: str = Depends(owner)):
    if not q("SELECT id FROM reports WHERE id=?", (rid,)):
        raise HTTPException(404, "Unknown report.")
    q("INSERT INTO report_flags(report_id,owner) VALUES (?,?) ON CONFLICT DO NOTHING", (rid, me))
    return {"ok": True}


@app.delete("/api/reports/{rid}")
def report_delete(rid: int, me: str = Depends(owner)):
    if not q("SELECT id FROM reports WHERE id=? AND owner=?", (rid, me)):
        raise HTTPException(404, "Not found, or it is not your report.")
    _purge(rid)
    return {"ok": True}


@app.delete("/api/admin/reports/{rid}")
def report_admin_delete(rid: int, x_admin_token: str = Header(None)):
    """Moderator removal. Disabled unless SKYBLINK_ADMIN_TOKEN is set."""
    tok = os.environ.get("SKYBLINK_ADMIN_TOKEN")
    if not tok or not x_admin_token or not hmac.compare_digest(tok, x_admin_token):
        raise HTTPException(404, "Not found.")
    _purge(rid)
    return {"ok": True}


# ---------------------------------------------------------------- pages and monitoring
@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/status")
def status():
    return {"database": "postgres" if store.PG else "sqlite", "offline_mode": OFFLINE, "cached_datasets": len(RAW),
            "jobs": len(JOBS), "services": [b.state() for b in BREAKERS.values()]}


@app.get("/bg.jpg")
def bg():
    return FileResponse(HERE / "bg.jpg")


@app.get("/")
def index():
    return FileResponse(HERE / "index.html")


# ---------------------------------------------------------------- command line: save demo data / check services
def check_services():
    probe = "?hips=CDS/P/allWISE/color&width=64&height=64&fov=0.3&projection=TAN&coordsys=icrs&ra=10&dec=10&format=jpg"
    tests = [("IRSA SIA (SPHEREx search)", "https://irsa.ipac.caltech.edu/SIA/capabilities"),
             ("IRSA TAP (AllWISE)", "https://irsa.ipac.caltech.edu/TAP/capabilities"),
             ("ESA Gaia TAP", "https://gea.esac.esa.int/tap-server/tap/capabilities"),
             ("CDS hips2fits (WISE picture)", HIPS[0] + probe),
             ("CDS hips2fits backup server", HIPS[1] + probe),
             ("CDS Sesame (target names)", "https://cds.unistra.fr/cgi-bin/nph-sesame/-oI/A?M31"),
             ("NASA/JPL SB-IDENT (known asteroids)", "https://ssd-api.jpl.nasa.gov/doc/sb_ident.html")]
    for name, url in tests:
        t = time.time()
        try:
            r = requests.get(url, timeout=20)
            print(f"{'OK  ' if r.ok else 'FAIL'} {name}: HTTP {r.status_code} in {time.time() - t:.1f}s")
        except Exception as e:
            print(f"FAIL {name}: {type(e).__name__}: {str(e)[:100]}")


PRESETS = [
    dict(name="Barnard's star", pmra=-801.55, pmdec=10362.39, det=2, fov=6),
    dict(name="eps Ind B", pmra=3966.66, pmdec=-2536.19, det=5, fov=12),
    dict(ra="08h55m10.831s", dec="-07d14m42.53s", det=6, fov=6),
    dict(name="RW Aur", det=2, fov=6),
    dict(name="R Dra", det=2, fov=6),
]

if __name__ == "__main__":     # python app.py [all|check|frames|catalogs|context]
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    if what == "check":
        check_services()
        sys.exit()
    why = lambda e: getattr(e, "detail", e)
    for p in PRESETS:
        label = p.get("name") or p.get("ra")
        try:
            ra_d, dec_d = parse_position(p.get("ra"), p.get("dec"), p.get("name"), p.get("pmra", 0), p.get("pmdec", 0))
        except Exception as e:
            print("FAILED to resolve", label, why(e))
            continue
        size = p["fov"] / 60
        if what in ("all", "frames"):
            for det in (p["det"], 0):                  # the preset's band, and "All six"
                try:
                    raw, total, src = get_raw(ra_d, dec_d, size, det, 20)
                    print(f"saved {label}  band={det or 'all'}  {len(raw)} frames ({src})")
                except Exception as e:
                    print("FAILED", label, "band", det, why(e))
        if what in ("all", "catalogs"):
            for cat in ("gaia", "wise"):
                try:
                    rows, src = catalog_rows(ra_d, dec_d, size, cat)
                    print(f"saved {label}  {cat} catalogue ({len(rows)} sources, {src})")
                except Exception as e:
                    print("FAILED", label, cat, why(e))
        if what in ("all", "context"):
            try:
                context(ra_d, dec_d, max(size * 3, 0.2))
                print(f"saved {label}  WISE context image")
            except Exception as e:
                print("FAILED", label, "context image", why(e))
