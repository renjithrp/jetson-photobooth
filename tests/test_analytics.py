"""Stats tab: guest-activity counting, the summary arithmetic and the API."""
import json
from datetime import datetime

from backend import analytics, config


def _clear():
    p = analytics.events_path()
    if p.exists():
        p.unlink()


def _sess(day, hms, photos=1):
    when = datetime.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S")
    return {"session": when.strftime("session_%Y%m%d_%H%M%S"), "when": when, "photos": photos}


def _rec(wall, stored=1800.0, published=2000.0, tv=2100.0, ok=True, source="arduino"):
    if not ok:
        return {"capture_id": wall, "wall": wall, "ok": False, "stages_ms": {}, "system": {}}
    return {"capture_id": wall, "wall": wall, "ok": True, "source": source,
            "stages_ms": {"capture_request": 0.0, "shutter_sent": 0.0, "stored": stored,
                          "published": published, "tv_displayed": tv,
                          "indexed": stored + 500},
            "file": {"bytes": 6_000_000, "width": 6240, "height": 4160},
            "system": {"cpu_pct": 30.0, "temp_c": 55.0}}


def _ev(day, hms, kind, **extra):
    t = datetime.strptime(f"{day} {hms}", "%Y-%m-%d %H:%M:%S").timestamp()
    return dict({"t": t, "kind": kind}, **extra)


def test_record_keeps_counts_only():
    _clear()
    analytics.record("download", photos=3)
    analytics.record("find", ok=True, photos=5)
    analytics.record("made_up_kind")                       # ignored
    lines = [json.loads(x) for x in analytics.events_path().read_text().splitlines()]
    assert [x["kind"] for x in lines] == ["download", "find"]
    assert set(lines[0]) == {"t", "kind", "photos"}         # nothing that identifies anyone
    assert lines[1]["ok"] is True
    assert len(analytics.load_events()) == 2
    _clear()


def test_photos_per_hour_fills_quiet_hours_and_finds_the_busiest():
    D = "2026-12-12"
    sessions = [_sess(D, "14:05:00"), _sess(D, "14:05:30"), _sess(D, "14:40:00", photos=2),
                _sess(D, "16:10:00"), _sess("2026-12-15", "09:00:00")]
    s = analytics.summarise(D, sessions, [], [])
    assert s["day"] == D and s["days"] == ["2026-12-15", "2026-12-12"]
    p = s["photos"]
    assert (p["photos"], p["sessions"], p["by"]) == (5, 4, "hour")
    assert [(b["bucket"], b["photos"]) for b in p["timeline"]] == [("14", 4), ("15", 0), ("16", 1)]
    assert p["busiest"]["bucket"] == "14"
    # gaps: 30 s and 34.5 min (ignored as a break) and 90 min (ignored) -> median 30 s
    assert p["median_gap_s"] == 30
    assert p["first"] == "2026-12-12T14:05" and p["last"] == "2026-12-12T16:10"


def test_all_time_buckets_by_day_and_unknown_day_falls_back():
    sessions = [_sess("2026-12-12", "14:00:00"), _sess("2026-12-15", "09:00:00", photos=3)]
    s = analytics.summarise("all", sessions, [], [])
    assert s["photos"]["by"] == "day"
    assert [(b["bucket"], b["photos"]) for b in s["photos"]["timeline"]] == [
        ("2026-12-12", 1), ("2026-12-15", 3)]
    assert analytics.summarise("1999-01-01", sessions, [], [])["day"] == "2026-12-15"
    assert analytics.summarise("", [], [], [])["day"] == "all"


def test_speed_summary_and_breakdown():
    D = "2026-12-15"
    recs = [_rec(f"{D}T15:00:{i:02d}.000", stored=1800 + i, published=2000 + i, tv=2100 + i)
            for i in range(10)]
    recs.append(_rec(f"{D}T15:01:00.000", ok=False))
    recs.append(_rec("2026-12-14T10:00:00.000", stored=9000, published=9500, tv=9900))
    s = analytics.summarise(D, [], recs, [])
    sp = s["speed"]
    assert sp["captures"] == 10 and s["photos"]["failed"] == 1
    st = {x["key"]: x["ms"] for x in sp["stages"]}
    assert st["camera"]["p50"] == 1804.5 and st["tv"]["max"] == 2109.0
    assert st["faces"]["p50"] == 500.0 and st["ipad"] is None      # no iPad reports
    assert [(b["key"], b["ms"]) for b in sp["breakdown"]] == [
        ("camera", 1804.5), ("prepare", 200.0), ("tv", 100.0)]
    assert len(sp["series"]) == 10 and sp["series"][0] == {
        "t": "15:00:00", "ms": 2100, "camera": 1800, "on_tv": True}
    assert sp["resolution"] == "6240×4160" and sp["file_mb"] == 6.0
    assert sp["system"]["temp_c"]["p50"] == 55.0
    assert s["photos"]["sources"] == {"arduino": 10, "unknown": 1}
    assert s["photos"]["timeline"] == [{"bucket": "15", "photos": 0, "failed": 1}]


def test_guest_activity_counts():
    D = "2026-12-15"
    evs = [_ev(D, "15:00:00", "qr_view"), _ev(D, "15:01:00", "qr_view"),
           _ev(D, "15:02:00", "download", photos=4), _ev(D, "16:00:00", "find", ok=True, photos=3),
           _ev(D, "16:01:00", "find", ok=False), _ev("2026-12-14", "12:00:00", "email", photos=2)]
    g = analytics.summarise(D, [], [], evs)["guests"]
    by = {k["key"]: k for k in g["kinds"]}
    assert g["total"] == 5 and by["qr_view"]["count"] == 2
    assert by["download"] == {"key": "download", "label": "Downloads", "count": 1, "photos": 4}
    assert by["email"]["count"] == 0                       # other day
    assert g["find"] == {"searches": 2, "matched": 1}
    assert g["timeline"] == [{"bucket": "15", "actions": 3}, {"bucket": "16", "actions": 2}]
    assert [k["key"] for k in g["kinds"]] == list(analytics.KINDS)


def test_gallery_sessions_reads_folder_names(tmp_path):
    a = tmp_path / "session_20261212_140500"
    a.mkdir()
    (a / "shot_01.jpg").write_bytes(b"x")
    (a / "qr.png").write_bytes(b"x")
    (tmp_path / "session_20261212_150000").mkdir()             # empty: not counted
    (tmp_path / "not_a_session").mkdir()
    (s,) = analytics.gallery_sessions(tmp_path)
    assert s["photos"] == 1 and s["when"] == datetime(2026, 12, 12, 14, 5, 0)


# ---- through the app ---------------------------------------------------------
def test_stats_api_needs_the_pin_and_reports_health(client, admin):
    from fastapi.testclient import TestClient
    from backend.main import app
    with TestClient(app) as anon:
        assert anon.get("/api/stats").status_code == 401
    d = admin.get("/api/stats").json()
    assert {"day", "days", "photos", "speed", "guests", "health"} <= set(d)
    assert "disk_used_pct" in d["health"] and "busy" in d["health"]
    assert admin.get("/api/stats?day=all").json()["day"] == "all"


def test_guest_routes_are_counted(admin):
    import time
    from backend import perf
    _clear()
    admin.put("/api/settings", json={
        "camera": {"backend": "mock"}, "preview": {"source": "mock"},
        "faces": {"enabled": False},
        "timer": {"countdown_seconds": 0, "num_shots": 1, "review_seconds": 0}})
    n0 = len(perf.load())
    admin.post("/api/capture")
    end = time.time() + 8
    while time.time() < end and len(perf.load()) <= n0:
        time.sleep(0.05)
    rec = perf.load()[-1]
    url = f"/captures/{rec['session']}/{rec['file']['name']}"
    assert admin.get(f"/s/{rec['session']}").status_code == 200           # QR scan
    assert admin.get("/api/download", params={"p": url}).status_code == 200
    assert admin.post("/api/download/announce", json={"photos": [url, url]}).json()["ok"]
    assert admin.get("/s/session_19990101_000000").status_code == 404     # not counted
    kinds = [(e["kind"], e.get("photos")) for e in analytics.load_events()]
    assert kinds == [("qr_view", None), ("download", 1), ("ipad_code", 2)]
    today = datetime.now().strftime("%Y-%m-%d")
    d = admin.get(f"/api/stats?day={today}").json()
    assert d["guests"]["total"] == 3 and d["photos"]["photos"] >= 1
    assert d["speed"]["captures"] >= 1
    _clear()
