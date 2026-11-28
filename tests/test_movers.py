import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import numpy as np
import movers


def sky(n_frames=10, size=40, speed=0.5, seed=1, vy=0.2):
    rng = np.random.default_rng(seed)
    yy, xx = np.indices((size, size))
    raw = []
    for k in range(n_frames):
        img = rng.normal(0, 1, (size, size)).astype("float32")
        for x, y in [(10, 10), (30, 12), (20, 30)]:                       # static stars
            img += 60 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.2 ** 2))
        img += 60 * np.exp(-((xx - (8 + speed * k)) ** 2 + (yy - (20 + vy * k)) ** 2) / (2 * 1.2 ** 2))   # the mover
        raw.append({"arr": img, "mjd": 60000.0 + 10 * k, "det": 2})
    return raw


def test_finds_only_the_mover():
    tr = movers.find_tracks(sky(), pix_arcsec=6.15, sigma=6, max_pm_arcsec_yr=500)
    assert len(tr) == 1
    t = tr[0]
    assert t["n"] >= 8 and abs(t["pm_east"] - (-0.05 * 6.15 * 365.25)) < 15 and abs(t["pm_north"] - (0.02 * 6.15 * 365.25)) < 10


def test_sky_with_only_static_stars_gives_no_tracks():
    assert movers.find_tracks(sky(speed=0.0, vy=0.0), 6.15, 6, 500) == []


def test_gaia_match_uses_proper_motion():
    t = {"mjd_mid": 61000.0, "east": 0.0, "north": 0.0, "pm_east": 0.0, "pm_north": 0.0, "speed": 0.0}
    near = [[10.0, 20.0, 12.3, 0.0, 0.0]]
    assert movers.match_gaia(t, 10.0, 20.0, near)["g"] == 12.3
    assert movers.match_gaia(t, 10.0, 20.0, [[10.5, 20.0, 12.0, 0.0, 0.0]]) is None
    assert movers.offsets_to_radec(10.0, 0.0, 3600, 3600) == (11.0, 1.0)


def test_jpl_formatting():
    assert movers._hms(150.0) == "10-00-00.00" and movers._dms(-7.5) == "M07-30-00.00"
