"""Moving-object search: detect point sources in every exposure, link them over time, keep the ones that
drift. Also: match tracks against Gaia (known stars with proper motion) and JPL SB-IDENT (known small bodies)."""
import math

import numpy as np
import requests
from scipy.ndimage import maximum_filter, median_filter


def detect(img, sigma):
    """Point-source peaks above sigma x noise, with sub-pixel centroids. Returns [(x, y, snr)]."""
    r = np.nan_to_num(img - median_filter(np.nan_to_num(img), size=15))
    s = 1.4826 * np.median(np.abs(r - np.median(r)))
    if not s > 0:
        return []
    ys, xs = np.nonzero((r == maximum_filter(r, size=3)) & (r > sigma * s))
    ny, nx = r.shape
    out = []
    for y, x in zip(ys, xs):
        if 1 <= y < ny - 1 and 1 <= x < nx - 1:
            w = np.clip(r[y - 1:y + 2, x - 1:x + 2], 0, None)
            tot = w.sum()
            if tot > 0:
                out.append((x + (w.sum(0) @ [-1, 0, 1]) / tot, y + (w.sum(1) @ [-1, 0, 1]) / tot, r[y, x] / s))
    return out


def _predict(pts, t):
    if len(pts) >= 3:
        a = np.array(pts)
        return np.polyval(np.polyfit(a[:, 0], a[:, 1], 1), t), np.polyval(np.polyfit(a[:, 0], a[:, 2], 1), t)
    return pts[-1][1], pts[-1][2]


def _link(frames, max_px_day, gate0=1.0):
    tracks = []
    for t, dets in frames:
        cand = []
        for ti, tr in enumerate(tracks):
            px, py = _predict(tr, t)
            gate = gate0 + max_px_day * abs(t - tr[-1][0])
            cand += [(math.hypot(x - px, y - py), ti, di) for di, (x, y, s) in enumerate(dets)
                     if math.hypot(x - px, y - py) <= gate]
        took_t, took_d = set(), set()
        for d, ti, di in sorted(cand):
            if ti not in took_t and di not in took_d:
                tracks[ti].append((t,) + tuple(dets[di]))
                took_t.add(ti)
                took_d.add(di)
        tracks += [[(t,) + tuple(dd)] for di, dd in enumerate(dets) if di not in took_d]
    return tracks


def find_tracks(raw, pix_arcsec=6.15, sigma=5.0, max_pm_arcsec_yr=15.0, min_det=3):
    """raw: [{'arr', 'mjd', 'det'}]. Returns drifting tracks with motion in arcsec/yr (east, north)."""
    out = []
    max_px_day = max_pm_arcsec_yr / pix_arcsec / 365.25
    for det in sorted({r["det"] for r in raw}):
        grp = sorted([r for r in raw if r["det"] == det], key=lambda r: r["mjd"])
        if len(grp) < min_det:
            continue
        cx = (grp[0]["arr"].shape[1] - 1) / 2
        cy = (grp[0]["arr"].shape[0] - 1) / 2
        for tr in _link([(r["mjd"], detect(r["arr"], sigma)) for r in grp], max_px_day):
            if len(tr) < min_det:
                continue
            a = np.array(tr)
            t, x, y = a[:, 0], a[:, 1], a[:, 2]
            span = t.max() - t.min()
            if span <= 0:
                continue
            vx, x0 = np.polyfit(t, x, 1)
            vy, y0 = np.polyfit(t, y, 1)
            rms = float(np.sqrt(np.mean((x - np.polyval([vx, x0], t)) ** 2 + (y - np.polyval([vy, y0], t)) ** 2)))
            disp = math.hypot(vx, vy) * span
            if disp < max(0.8, 4 * rms):                       # barely moves: a static star
                continue
            tm = float(t.mean())
            mx, my = np.polyval([vx, x0], tm), np.polyval([vy, y0], tm)
            k = pix_arcsec * 365.25
            out.append({"det": int(det), "n": len(tr), "mjd_mid": tm, "snr": float(a[:, 3].mean()), "rms_px": rms,
                        "disp_px": float(disp), "east": float(-(mx - cx) * pix_arcsec), "north": float((my - cy) * pix_arcsec),
                        "pm_east": float(-vx * k), "pm_north": float(vy * k), "speed": float(math.hypot(vx, vy) * k)})
    return sorted(out, key=lambda t: -t["snr"] * t["n"])


def offsets_to_radec(ra0, dec0, east, north):
    dec = dec0 + north / 3600
    return ra0 + east / 3600 / math.cos(math.radians(dec0)), dec


def match_gaia(track, ra0, dec0, gaia_rows, match_arcsec=12.0):
    """Is this track a known Gaia star? Moves each Gaia star (epoch 2016.0) to the track's epoch first."""
    yr = 2000 + (track["mjd_mid"] - 51544.5) / 365.25 - 2016.0
    best = None
    for row in gaia_rows:
        ra, dec, g = row[0], row[1], row[2]
        pmra, pmdec = (row[3], row[4]) if len(row) >= 5 and row[3] is not None and row[4] is not None else (None, None)
        if pmra is not None:
            dec += pmdec * yr / 3.6e6
            ra += pmra * yr / 3.6e6 / math.cos(math.radians(dec))
        e = (ra - ra0) * math.cos(math.radians(dec0)) * 3600
        n = (dec - dec0) * 3600
        sep = math.hypot(e - track["east"], n - track["north"])
        if sep <= match_arcsec and (best is None or sep < best["sep"]):
            ok_pm = pmra is None or math.hypot(pmra / 1000 - track["pm_east"], pmdec / 1000 - track["pm_north"]) <= max(1.5, 0.35 * track["speed"])
            best = {"sep": sep, "g": g, "pm_ok": ok_pm}
    return best


def _hms(deg):
    s = deg / 15 * 3600
    return f"{int(s // 3600):02d}-{int(s % 3600 // 60):02d}-{s % 60:05.2f}"


def _dms(deg):
    s = abs(deg) * 3600
    return ("M" if deg < 0 else "") + f"{int(s // 3600):02d}-{int(s % 3600 // 60):02d}-{s % 60:05.2f}"


def known_small_bodies(ra, dec, mjd, half_deg=0.1, timeout=25):
    """NASA/JPL SB-IDENT: known asteroids/comets in the field at that time, seen from low Earth orbit
    (approximated by a geocentric position of 6900 km). Returns [{'name','east','north','vmag'}] in arcsec."""
    r = requests.get("https://ssd-api.jpl.nasa.gov/sb_ident.api", timeout=timeout, params={
        "xobs": "6900,0,0", "obs-time": f"{mjd + 2400000.5:.5f}", "fov-ra-center": _hms(ra % 360), "fov-dec-center": _dms(dec),
        "fov-ra-hwidth": half_deg, "fov-dec-hwidth": half_deg, "two-pass": "true", "suppress-first-pass": "true",
        "mag-required": "false", "req-elem": "false", "vmag-lim": 22})
    r.raise_for_status()
    out = []
    for row in r.json().get("data_second_pass") or []:
        try:
            out.append({"name": row[0], "east": float(row[3]), "north": float(row[4]), "vmag": row[6]})
        except (ValueError, IndexError):
            pass
    return out
