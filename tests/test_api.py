import os, sys, tempfile, time
os.environ["SKYBLINK_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["SKYBLINK_SUBMITS"] = "1000"        # the submission limit has its own test
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from fastapi.testclient import TestClient
import app, store
from test_movers import sky

c = TestClient(app.app)
ME, YOU = {"X-Client-Id": "aaaaaaaa-1111"}, {"X-Client-Id": "bbbbbbbb-2222"}


def fake_raw(*a, **k):
    raw = [dict(r, t="2026-01-01 00:00", wave=1.2 + 0.01 * i, flux=1.0 + i, flagged=2.0) for i, r in enumerate(sky(8, 30))]
    if k.get("progress") or (len(a) > 5 and a[5]):
        (k.get("progress") or a[5])(len(raw), len(raw))
    return raw, 8, "live"


def test_health_and_pages():
    assert c.get("/health").json() == {"ok": True}
    assert c.get("/").status_code == 200 and c.get("/bg.jpg").status_code == 200
    assert c.get("/api/status").json()["database"] == ("postgres" if store.PG else "sqlite")


def test_saved_views_are_private_to_each_browser():
    assert c.post("/api/saved", json={"name": "mine", "ra": 1.0, "dec": 2.0, "note": "<b>x</b>"}, headers=ME).status_code == 200
    mine = c.get("/api/saved", headers=ME).json()
    assert [r["name"] for r in mine] == ["mine"] and c.get("/api/saved", headers=YOU).json() == []
    c.delete(f"/api/saved/{mine[0]['id']}", headers=YOU)                          # someone else cannot delete it
    assert len(c.get("/api/saved", headers=ME).json()) == 1
    c.delete(f"/api/saved/{mine[0]['id']}", headers=ME)
    assert c.get("/api/saved", headers=ME).json() == []


def test_owner_header_required_and_inputs_validated():
    assert c.get("/api/saved").status_code == 400
    assert c.post("/api/saved", json={"name": "t", "ra": 1.0, "dec": 2.0, "det": 9}, headers=ME).status_code == 422
    assert c.get("/api/frames?ra=abc&dec=def").status_code == 400


def test_candidates_and_votes():
    c.post("/api/candidates", json={"label": "Track 1", "ra": 1.0, "dec": 2.0, "n_det": 5}, headers=ME)
    cid = c.get("/api/candidates", headers=ME).json()[0]["id"]
    c.post(f"/api/candidates/{cid}/vote", json={"value": 1}, headers=ME)
    c.post(f"/api/candidates/{cid}/vote", json={"value": 1}, headers=YOU)
    c.post(f"/api/candidates/{cid}/vote", json={"value": -1}, headers=YOU)       # changing a vote replaces it
    row = c.get("/api/candidates", headers=ME).json()[0]
    assert row["score"] == 0 and row["votes"] == 2 and row["mine"] == 1
    assert c.post("/api/candidates/999/vote", json={"value": 1}, headers=ME).status_code == 404
    assert c.post(f"/api/candidates/{cid}/vote", json={"value": 5}, headers=ME).status_code == 422


def test_job_flow_serves_frames_and_extras(monkeypatch):
    monkeypatch.setattr(app, "get_raw", fake_raw)
    jid = c.post("/api/jobs?ra=10&dec=20&size=0.1&label=Test").json()["id"]
    for _ in range(50):
        s = c.get(f"/api/jobs/{jid}").json()
        if s["status"] != "running":
            break
        time.sleep(0.1)
    assert s["status"] == "done", s
    res = s["result"]
    assert res["frames"][0]["img"].startswith("/frames/") and c.get(res["frames"][0]["img"]).headers["content-type"] == "image/png"
    assert res["spectrum"]["wave"]
    assert res["lightcurve"]["mjd"] and c.get("/api/recent").json()["recent"][0]["label"] == "Test"
    assert c.get("/api/export?ra=10&dec=20&size=0.1").content[:4] == b"GIF8"


def test_pixel_spectrum_and_movers(monkeypatch):
    monkeypatch.setattr(app, "get_raw", fake_raw)
    monkeypatch.setattr(app, "catalog_rows", lambda *a: ([], "live"))
    monkeypatch.setattr(app.movers, "known_small_bodies", lambda *a, **k: [])
    s = c.get("/api/spectrum?ra=10&dec=20&size=0.1&fx=0.5&fy=0.5").json()
    assert s["wave"] and "east" in s
    m = c.get("/api/movers?ra=10&dec=20&size=0.1&sigma=6&max_pm=200").json()
    assert m["n_frames"] == 8 and isinstance(m["tracks"], list)
    for t in m["tracks"]:
        assert t["verdict"] in ("unexplained", "known_star", "known_body", "unchecked")


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(app, "LIMITER", store.Limiter(1))
    c.get("/api/frames?ra=abc&dec=def")
    assert c.get("/api/frames?ra=abc&dec=def").status_code == 429


def test_watch_counts_visits(monkeypatch):
    seq = iter([5, 8])
    monkeypatch.setattr(app, "visit_count", lambda ra, dec: next(seq))
    assert c.post("/api/watches", json={"label": "w", "ra": 1.0, "dec": 2.0}, headers=ME).json() == {"visits": 5}
    out = c.post("/api/watches/check", headers=ME).json()
    assert out[0]["new"] == 3


def png_url(color=(200, 60, 60), size=(40, 30)):
    import base64, io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


REP = {"title": "Faint source drifting east", "category": "moving", "target": "Barnard's Star",
       "description": "A faint source moves east across the D5 frames.", "author": "Ada", "ra": 269.4, "dec": 4.7}


def test_reports_with_proofs_end_to_end():
    r = c.post("/api/reports", json=dict(REP, link="https://example.org/x", proofs=[png_url(), png_url((10, 200, 10))]), headers=ME)
    assert r.status_code == 200, r.text
    feed = c.get("/api/reports", headers=YOU).json()
    mine = next(x for x in feed if x["title"] == REP["title"])
    assert mine["mine"] == 0 and len(mine["proofs"]) == 2 and mine["ra"] == 269.4 and "owner" not in mine
    img = c.get(f"/api/proofs/{mine['proofs'][0]}")
    assert img.status_code == 200 and img.headers["content-type"] == "image/png" and img.content[:4] == b"\x89PNG"
    rid = mine["id"]
    c.post(f"/api/reports/{rid}/helpful", json={"value": 1}, headers=YOU)
    c.post(f"/api/reports/{rid}/helpful", json={"value": 1}, headers=YOU)                 # a second tap does not double count
    assert next(x for x in c.get("/api/reports", headers=YOU).json() if x["id"] == rid)["helpful"] == 1
    assert c.get("/api/reports?category=variable", headers=YOU).json() == []
    assert c.delete(f"/api/reports/{rid}", headers=YOU).status_code == 404             # only the author can delete
    assert c.delete(f"/api/reports/{rid}", headers=ME).status_code == 200
    assert c.get(f"/api/proofs/{mine['proofs'][0]}").status_code == 404                  # proofs go with the report


def test_report_validation_and_safety():
    assert c.post("/api/reports", json=dict(REP, link="javascript:alert(1)"), headers=ME).status_code == 422
    assert c.post("/api/reports", json=dict(REP, category="spam"), headers=ME).status_code == 422
    assert c.post("/api/reports", json=dict(REP, proofs=[png_url()] * 4), headers=ME).status_code == 422
    assert c.post("/api/reports", json=dict(REP, proofs=["data:image/png;base64,AAAA"]), headers=ME).status_code == 422
    assert c.post("/api/reports", json=dict(REP, proofs=["data:text/html;base64,PGI+"]), headers=ME).status_code == 422
    assert c.post("/api/reports", json=dict(REP, title="x"), headers=ME).status_code == 422
    assert c.post("/api/reports", json=REP).status_code == 400                           # needs the browser id header


def test_flagged_reports_are_hidden_and_admin_can_remove(monkeypatch):
    c.post("/api/reports", json=dict(REP, title="Dubious claim"), headers=ME)
    rid = next(x for x in c.get("/api/reports", headers=ME).json() if x["title"] == "Dubious claim")["id"]
    for who in ("cccccccc-3333", "dddddddd-4444", "eeeeeeee-5555"):
        c.post(f"/api/reports/{rid}/flag", headers={"X-Client-Id": who})
    assert all(x["id"] != rid for x in c.get("/api/reports", headers=YOU).json())        # hidden from others after 3 flags
    assert any(x["id"] == rid for x in c.get("/api/reports", headers=ME).json())         # author still sees it
    assert c.delete(f"/api/admin/reports/{rid}", headers={"X-Admin-Token": "x"}).status_code == 404   # admin off by default
    monkeypatch.setenv("SKYBLINK_ADMIN_TOKEN", "secret-token")
    assert c.delete(f"/api/admin/reports/{rid}", headers={"X-Admin-Token": "wrong"}).status_code == 404
    assert c.delete(f"/api/admin/reports/{rid}", headers={"X-Admin-Token": "secret-token"}).status_code == 200


def test_submission_rate_limit(monkeypatch):
    monkeypatch.setattr(app, "SUBMIT_LIMITER", store.Limiter(1))
    other = {"X-Client-Id": "ffffffff-6666"}
    assert c.post("/api/reports", json=dict(REP, title="Rate test one"), headers=other).status_code == 200
    assert c.post("/api/reports", json=dict(REP, title="Rate test two"), headers=other).status_code == 429
