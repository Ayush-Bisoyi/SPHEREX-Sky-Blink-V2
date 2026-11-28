import os, sys, tempfile
os.environ.setdefault("SKYBLINK_DB", os.path.join(tempfile.mkdtemp(), "test.db"))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import numpy as np
import store


def test_lru_is_bounded_and_evicts_oldest():
    c = store.LRU(2)
    c.put("a", 1); c.put("b", 2); c.get("a"); c.put("c", 3)
    assert c.get("b") is None and c.get("a") == 1 and len(c) == 2


def test_limiter_blocks_after_limit():
    lim = store.Limiter(2)
    assert lim.check("ip") and lim.check("ip") and not lim.check("ip") and lim.check("other")


def test_breaker_opens_then_recovers():
    b = store.Breaker("x", threshold=2, cooldown=0.05)
    b.fail(); assert b.allow()
    b.fail(); assert not b.allow()
    import time; time.sleep(0.06); assert b.allow()


def test_npz_round_trip_has_no_pickle(tmp_path):
    raw = [{"arr": np.ones((4, 4), "float32") * i, "mjd": 60000.0 + i, "t": "x", "det": 2, "wave": None, "flux": float("nan"), "flagged": 1.5}
           for i in range(3)]
    p = tmp_path / "r.npz"
    store.save_raw(p, raw, 7)
    back, total = store.load_raw(p)
    assert total == 7 and len(back) == 3 and back[2]["arr"][0, 0] == 2 and back[0]["wave"] is None


def test_frame_names_are_validated():
    url = store.put_frame(b"\x89PNG fake")
    name = url.rsplit("/", 1)[-1]
    assert store.frame_path(name).exists()
    assert store.frame_path("../../etc/passwd") is None and store.frame_path("x.png") is None
