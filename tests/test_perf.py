"""Capture latency log: the trace arithmetic, the log file, the report, the API."""
import json
import time

from backend import config, perf


def _fresh_log():
    p = perf.log_path()
    if p.exists():
        p.unlink()
    perf._recent.clear()
    return p


def _wait_for(pred, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    return pred()


# ---- arithmetic --------------------------------------------------------------
def test_percentiles_interpolate():
    v = [float(x) for x in range(1, 101)]            # 1..100
    assert perf.percentile(v, 50) == 50.5
    assert round(perf.percentile(v, 95), 2) == 95.05
    assert round(perf.percentile(v, 99), 2) == 99.01
    assert perf.percentile([7.0], 99) == 7.0
    s = perf.stats(v)
    assert (s["n"], s["min"], s["max"], s["avg"]) == (100, 1.0, 100.0, 50.5)
    assert perf.stats([]) is None


def test_daemon_timings_are_anchored_to_the_request():
    tr = perf.ShotTrace("session_x_01", 1)
    tr.mark("capture_request", 100.0)
    tr.daemon({"s2_down_ms": 4.0, "s2_ack_ms": 9.5, "download_ms": 1500.0,
               "ready_ms": 1501.0}, sent_at=100.002, received_at=101.510)
    assert round(tr.t["shutter_sent"] - 100.0, 4) == 0.006
    assert round(tr.t["transfer_done"] - 100.0, 4) == 1.502
    assert tr.daemon_overhead_ms == 7.0              # 1508 ms round trip - 1501 ms work


def test_a_stage_the_daemon_did_not_reach_stays_empty():
    tr = perf.ShotTrace("session_x_01", 1)
    tr.daemon({"s2_down_ms": 4.0, "download_ms": -1, "ready_ms": 30000.0}, 10.0, 40.1)
    assert "transfer_done" not in tr.t and "shutter_sent" in tr.t


def test_an_older_daemon_without_timing_is_fine():
    tr = perf.ShotTrace("session_x_01", 1)
    tr.daemon(None, 1.0, 2.0)
    assert tr.daemon_raw is None and tr.t == {}


def test_record_separates_measured_from_unobservable(tmp_path):
    _fresh_log()
    photo = tmp_path / "shot_01.jpg"
    from PIL import Image
    Image.new("RGB", (640, 480), "red").save(photo, "JPEG")

    st = perf.SessionTrace("session_20260101_120000", "manual")
    st.trigger = 50.0
    tr = st.shot(1)
    tr.mark("capture_request", 53.0)                  # 3 s countdown
    tr.daemon({"s2_down_ms": 5.0, "s2_ack_ms": 10.0, "download_ms": 1505.0,
               "ready_ms": 1506.0}, 53.0, 54.51)
    tr.stored(photo)
    tr.t["stored"] = 54.6
    st.shared = {"faces_done": 55.0, "indexed": 55.02, "published": 55.1}
    st.faces = 2
    st.finish({"sync_pending": 3})

    (rec,) = perf.load()
    assert rec["capture_id"] == "session_20260101_120000_01"
    assert rec["countdown_ms"] == 3000.0
    sm = rec["stages_ms"]
    assert sm["capture_request"] == 0.0
    assert sm["shutter_sent"] == 5.0 and sm["transfer_done"] == 1505.0
    assert sm["stored"] == 1600.0 and sm["gallery_available"] == 1600.0   # inferred
    assert sm["published"] == 2100.0 == rec["total_ms"]
    # nothing invented for what the SDK does not expose, or what hasn't happened yet
    for hidden in ("exposure_done", "camera_processing_done", "transfer_started",
                   "first_bytes", "face_detection_done", "tv_displayed",
                   "ipad_displayed", "thumbnail_done"):
        assert sm[hidden] is None
    assert rec["steps_ms"]["shutter_ack->transfer_done"] == 1495.0
    assert rec["file"]["width"] == 640 and rec["file"]["format"] == "JPEG"
    assert rec["file"]["bytes"] == photo.stat().st_size
    assert rec["throughput_mb_s"] == round(photo.stat().st_size / 1e6 / 1.5, 2)
    assert rec["faces"] == 2 and rec["queue_depth"] == {"sync_pending": 3}
    assert "disk_used_pct" in rec["system"]
    assert set(sm) == set(perf.ORDER)


def test_late_stages_merge_and_count_once():
    _fresh_log()
    st = perf.SessionTrace("session_20260101_130000", "manual")
    st.shot(1)
    st.finish()
    cid = "session_20260101_130000_01"
    assert perf.displayed(cid, "tv", 180) is True
    assert perf.displayed(cid, "tv", 999) is False            # first report wins
    assert perf.displayed(cid, "ipad", None) is True
    assert perf.displayed(cid, "toaster", 1) is False
    assert perf.displayed("session_19990101_000000_01", "tv", 1) is False   # unknown
    (rec,) = perf.load()
    assert rec["stages_ms"]["tv_displayed"] >= 0
    assert rec["stages_ms"]["ipad_displayed"] >= 0
    assert rec["extra"]["tv_displayed"] == {"client_ms": 180.0}
    assert len(perf.log_path().read_text().splitlines()) == 3


def test_failed_capture_is_counted_not_timed():
    _fresh_log()
    st = perf.SessionTrace("session_20260101_140000", "arduino")
    st.finish(ok=False, error="no image downloaded from camera")
    st.finish(ok=False, error="again")                        # idempotent
    recs = perf.load()
    assert len(recs) == 1 and recs[0]["ok"] is False
    s = perf.summarise(recs)
    assert s["captures"] == 0 and s["failed"] == 1


def test_torn_last_line_is_skipped():
    p = _fresh_log()
    st = perf.SessionTrace("session_20260101_150000", "manual")
    st.shot(1)
    st.finish()
    with open(p, "a") as f:
        f.write('{"v":1,"capture_id":"session_x_01","stages_')    # power cut mid-write
    assert len(perf.load()) == 1


def test_summary_and_report():
    recs = []
    for i in range(1, 101):
        recs.append({"capture_id": f"c{i}", "ok": True, "wall": f"t{i}",
                     "countdown_ms": 3000.0,
                     "stages_ms": {"capture_request": 0.0, "stored": 1000.0 + i,
                                   "published": 2000.0 + i},
                     "steps_ms": {"capture_request->stored": 1000.0 + i},
                     "file": {"bytes": 6_000_000, "width": 6240, "height": 4160,
                              "format": "JPEG"},
                     "system": {"cpu_pct": 40.0, "temp_c": 55.0},
                     "queue_depth": {"sync_pending": 0}})
    recs.append({"capture_id": "bad", "ok": False, "stages_ms": {}, "system": {}})
    s = perf.summarise(recs)
    assert s["captures"] == 100 and s["failed"] == 1
    assert s["images"] == {"6240x4160 JPEG": 100}
    assert s["stages"]["stored"]["ms"]["p50"] == 1050.5
    assert s["stages"]["published"]["ms"]["max"] == 2100.0
    assert s["stages"]["exposure_done"] == {"kind": "not_observable", "ms": None}
    assert s["extras"]["file_mb"]["avg"] == 6.0
    text = perf.format_report(s)
    assert "100 ok, 1 failed" in text and "not_observable" in text and "p99" in text


def test_cli_report(tmp_path, capsys):
    log = tmp_path / "captures.jsonl"
    log.write_text(json.dumps({"capture_id": "a_01", "ok": True, "wall": "w",
                               "stages_ms": {"published": 1234.0}, "steps_ms": {},
                               "file": {}, "system": {}, "queue_depth": {}}) + "\n")
    assert perf.main([str(log)]) == 0
    assert "1234" in capsys.readouterr().out
    assert perf.main([str(tmp_path / "missing.jsonl")]) == 1


# ---- through the app ---------------------------------------------------------
def test_a_real_session_is_logged_and_screens_can_report(admin):
    _fresh_log()
    admin.put("/api/settings", json={
        "camera": {"backend": "mock"}, "preview": {"source": "mock"},
        "faces": {"enabled": False},
        "timer": {"countdown_seconds": 0, "num_shots": 2, "review_seconds": 0}})
    assert admin.post("/api/capture").json()["ok"] is True
    recs = _wait_for(lambda: perf.load() if len(perf.load()) >= 2 else None)
    assert recs and len(recs) == 2
    a, b = recs
    assert a["capture_id"].endswith("_01") and b["capture_id"].endswith("_02")
    assert a["ok"] and a["source"] and a["file"]["width"] == 1280
    sm = a["stages_ms"]
    assert 0 <= sm["stored"] <= sm["published"] == a["total_ms"]
    assert sm["shutter_sent"] is None                 # mock camera: no daemon timings
    assert sm["faces_done"] is None                   # face grouping is off

    # the TV reports the photo is on screen
    r = admin.post("/api/perf/displayed",
                   json={"capture_id": a["capture_id"], "client": "tv", "client_ms": 42})
    assert r.json() == {"ok": True}
    assert admin.post("/api/perf/displayed",
                      json={"capture_id": "nope", "client": "tv"}).json() == {"ok": False}

    # preview and thumbnail were built before the screens were told
    assert sm["stored"] <= sm["preview_done"] <= sm["thumbnail_done"] <= sm["published"]
    url = f"/thumbs/{a['session']}/{a['file']['name']}"
    assert admin.get(url).status_code == 200
    rec = [r for r in perf.load() if r["capture_id"] == a["capture_id"]][0]
    assert rec["stages_ms"]["tv_displayed"] >= rec["stages_ms"]["published"]
    assert "thumbnail_done" not in rec.get("extra", {})       # not rebuilt on request

    s = admin.get("/api/perf/summary").json()
    assert s["captures"] == 2 and s["stages"]["tv_displayed"]["ms"]["n"] == 1
    assert len(admin.get("/api/perf/captures?last=1").json()) == 1


def test_summary_needs_the_admin_pin(client):
    assert client.get("/api/perf/summary").status_code == 401
    assert client.get("/api/perf/captures").status_code == 401


def test_review_event_carries_the_capture_id(admin):
    from backend.events import bus
    _fresh_log()
    admin.put("/api/settings", json={
        "camera": {"backend": "mock"}, "preview": {"source": "mock"},
        "timer": {"countdown_seconds": 0, "num_shots": 1, "review_seconds": 0}})
    seen = []
    orig = bus.publish
    bus.publish = lambda ev: (seen.append(ev), orig(ev))[1]
    try:
        admin.post("/api/capture")
        _wait_for(lambda: any(e.get("type") == "review" for e in seen))
    finally:
        bus.publish = orig
    review = [e for e in seen if e.get("type") == "review"][0]
    assert review["capture_id"] == review["session"] + "_01"


def test_daemon_capture_records_the_daemons_timings(tmp_path):
    """daemon_capture against a stand-in for cameraDaemon: it 'downloads' a photo
    into the incoming folder and answers with the timing block the real one sends."""
    import http.server
    import threading
    from PIL import Image
    from backend import camera
    from backend.models import Settings

    incoming, dest = tmp_path / "incoming", tmp_path / "session_20260101_160000"
    incoming.mkdir()
    dest.mkdir()
    asked = []

    class Fake(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            Image.new("RGB", (320, 200), "blue").save(incoming / "booth00001.JPG", "JPEG")
            time.sleep(0.05)
            body = json.dumps({"ok": True, "file": "booth00001.JPG", "timing": {
                "lock_ms": 1.0, "af_ms": 1.2, "s2_down_ms": 1.5, "s2_ack_ms": 6.0,
                "download_ms": 48.0, "ready_ms": 50.0, "prefocus": True, "s2_err": 0}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        _fresh_log()
        s = Settings()
        s.camera.capture_output_dir = str(incoming)
        s.preview.sony_http_url = f"http://127.0.0.1:{srv.server_address[1]}/"
        st = perf.SessionTrace(dest.name, "manual")
        shots = camera.daemon_capture(s, dest, 1, None, st)
        st.mark("published")
        st.finish()
    finally:
        srv.shutdown()

    assert len(shots) == 1 and shots[0].parent == dest
    assert asked == ["/capture?id=session_20260101_160000_01"]
    (rec,) = perf.load()
    sm = rec["stages_ms"]
    assert rec["daemon"]["prefocus"] is True
    assert 0 <= sm["shutter_sent"] < sm["shutter_ack"] < sm["transfer_done"] <= sm["camera_ready"]
    assert round(sm["transfer_done"] - sm["shutter_sent"], 1) == 46.5    # daemon's own numbers
    assert sm["stored"] >= sm["transfer_done"]
    assert rec["daemon_http_overhead_ms"] >= 0
    assert rec["file"]["width"] == 320 and rec["throughput_mb_s"] > 0


# ---- photo announced as soon as it is stored ---------------------------------
def _capture_and_collect(admin, settings, until="idle"):
    from backend.events import bus
    admin.put("/api/settings", json=settings)
    seen = []
    orig = bus.publish
    bus.publish = lambda ev: (seen.append(dict(ev, _t=time.monotonic())), orig(ev))[1]
    try:
        assert admin.post("/api/capture").json()["ok"] is True
        _wait_for(lambda: any(e.get("type") == "indexed" for e in seen)
                  and any(e.get("type") == until for e in seen))
    finally:
        bus.publish = orig
    return seen


_FAST = {"camera": {"backend": "mock"}, "preview": {"source": "mock"},
         "overlay": {"enabled": False}, "ai": {"enabled": False},
         "collage": {"enabled": False}, "faces": {"enabled": False},
         "timer": {"countdown_seconds": 0, "num_shots": 1, "review_seconds": 0}}


def test_review_comes_with_a_ready_preview_and_thumbnail(admin):
    from PIL import Image
    from backend import share
    _fresh_log()
    seen = _capture_and_collect(admin, _FAST)
    types = [e["type"] for e in seen]
    assert "processing" not in types                 # nothing to process: no spinner
    review = next(e for e in seen if e["type"] == "review")
    assert review["preview"] == review["images"][0].replace("/captures/", "/previews/")
    # both files already exist when the screens are told
    rel = review["images"][0][len("/captures/"):]
    thumb = (share.thumbs_dir() / rel).with_suffix(".jpg")
    prev = (share.thumbs_dir() / rel).with_suffix(".preview.jpg")
    assert thumb.is_file() and prev.is_file()
    assert max(Image.open(thumb).size) == share.THUMB_LONG_EDGE
    assert max(Image.open(prev).size) <= share.PREVIEW_LONG_EDGE
    r = admin.get(review["preview"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    # the original is untouched and still served
    orig = config.captures_dir() / rel
    assert Image.open(orig).size == (1280, 853)
    assert admin.get(review["images"][0]).status_code == 200


def test_indexed_follows_review_and_is_not_a_screen_state(admin):
    from backend.events import bus
    seen = _capture_and_collect(admin, _FAST)
    types = [e["type"] for e in seen]
    assert types.index("review") < types.index("indexed")
    idx = next(e for e in seen if e["type"] == "indexed")
    review = next(e for e in seen if e["type"] == "review")
    assert idx["session"] == review["session"] and idx["capture_id"] == review["capture_id"]
    assert idx["faces"] is None                       # face grouping is off
    assert bus.last_state.get("type") != "indexed"    # a reconnecting screen gets a state


def test_slow_face_grouping_does_not_delay_the_photo(admin, monkeypatch):
    """Face grouping taking a second must not hold back the review screen."""
    from backend import faces
    from backend.face_index import index as face_index
    _fresh_log()

    class SlowEngine(faces.FaceEngine):
        def available(self):
            return True, "ready"

        def embed_image(self, path):
            time.sleep(1.0)
            v = [0.0] * 512
            v[0] = 1.0
            return [v]

    monkeypatch.setattr(faces, "make_face_engine", lambda s: SlowEngine())
    before = face_index.stats()["faces"]
    seen = _capture_and_collect(admin, dict(_FAST, faces={"enabled": True}))
    review = next(e for e in seen if e["type"] == "review")
    idx = next(e for e in seen if e["type"] == "indexed")
    assert idx["_t"] - review["_t"] >= 0.9            # the slow part came afterwards
    assert idx["faces"] == 1 and face_index.stats()["faces"] == before + 1
    rec = perf.load()[-1]
    sm = rec["stages_ms"]
    assert sm["published"] < 900                      # announced long before faces finished
    assert sm["faces_done"] >= sm["published"] + 900 and sm["indexed"] >= sm["faces_done"]
    assert rec["extra"]["faces_done"] == {"faces": 1}
    face_index.remove_session(review["session"])


def test_effects_still_finish_before_the_photo_is_shown(admin, tmp_path):
    """An overlay changes the picture, so the screens must get the finished one."""
    from PIL import Image
    frame = tmp_path / "frame.png"
    Image.new("RGBA", (64, 64), (255, 0, 0, 255)).save(frame)
    seen = _capture_and_collect(admin, dict(
        _FAST, overlay={"enabled": True, "apply_to": "each", "frame_png": str(frame)}))
    admin.put("/api/settings", json={"overlay": {"enabled": False, "frame_png": ""}})
    types = [e["type"] for e in seen]
    assert types.index("processing") < types.index("review")
    review = next(e for e in seen if e["type"] == "review")
    from backend import share
    prev = (share.thumbs_dir() / review["images"][0][len("/captures/"):]).with_suffix(".preview.jpg")
    r, g, b = Image.open(prev).convert("RGB").getpixel((10, 10))
    assert r > 200 and g < 60 and b < 60              # the preview shows the overlay


def test_stored_photo_is_flushed_to_disk(tmp_path, monkeypatch):
    import os
    from backend import camera
    f = tmp_path / "shot.jpg"
    f.write_bytes(b"x")
    synced = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))[1])
    camera.make_durable(f)
    assert synced == [f.stat().st_ino, tmp_path.stat().st_ino]    # the file, then its folder
    camera.make_durable(tmp_path / "missing.jpg")                 # never raises


def test_deleting_a_photo_removes_its_preview(admin):
    from backend import share
    seen = _capture_and_collect(admin, _FAST)
    review = next(e for e in seen if e["type"] == "review")
    rel = review["images"][0][len("/captures/"):]
    prev = (share.thumbs_dir() / rel).with_suffix(".preview.jpg")
    assert prev.is_file()
    assert admin.post("/api/gallery/delete", json={"photos": review["images"]}).status_code == 200
    assert not prev.exists()
