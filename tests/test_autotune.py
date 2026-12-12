"""Auto-tune sharpness: the arithmetic, the choice, and the whole procedure against
the simulated camera."""
import time

import pytest

from backend import autotune as at
from backend import exposure as ex


def ss(num, den):
    return (num << 16) | den


def cam(**over):
    """A fresh simulated camera (M, f/4, 1/125, ISO 400) so tests don't share state."""
    c = ex._MockCamera()
    for k, v in over.items():
        c.props[k].update(v)
    return c


def test_shutter_is_the_slowest_speed_that_still_freezes_people():
    speeds = [ss(1, 500), ss(1, 250), ss(1, 125), ss(1, 60), ss(1, 30), 0]
    assert at.pick_shutter(speeds, ss(1, 30)) == ss(1, 125)
    assert at.pick_shutter([ss(1, 60), ss(1, 30)], ss(1, 30)) == ss(1, 30)   # nothing faster offered
    assert at.pick_shutter([ss(1, 100), ss(1, 160), ss(1, 200)], ss(1, 100)) == ss(1, 160)


def test_sweep_runs_whole_stops_from_the_widest_usable_aperture():
    lens = [140, 160, 180, 200, 220, 250, 280, 320, 350, 400, 450, 500, 560, 630,
            710, 800, 900, 1000, 1100, 1300, 1400, 1600]
    assert at.sweep_apertures(lens, 140, True) == [280, 400, 560, 800, 1100]
    assert at.sweep_apertures([400, 560, 800, 1100, 1600, 2200], 400, True) == [400, 560, 800, 1100]
    assert at.sweep_apertures(lens, 140, False) == [140]          # ring off "A"
    assert at.sweep_apertures([], 140, True) == [140]


def test_iso_makes_up_exactly_the_light_the_aperture_loses():
    isos = [100, 200, 400, 800, 1600, 3200]
    assert at.iso_for(400, 400, 1 / 125, 800, 1 / 125, isos) == (1600, 0.0)   # two stops
    assert at.iso_for(400, 400, 1 / 60, 400, 1 / 125, isos)[0] == 800         # faster shutter
    iso, short = at.iso_for(400, 400, 1 / 125, 1100, 1 / 125, [100, 200, 400, 800])
    assert iso == 800 and short == pytest.approx(1.92, abs=0.02)             # not enough ISO


def test_only_fixed_native_isos_are_used():
    assert at.plain_isos([0xFFFFFF, 0x10000032, 100, 800, (1 << 24) | 6400]) == [100, 800]


def row(ap, face, bg, short=0.0):
    return {"aperture": ap, "face": face, "bg": bg, "short": short,
            "needs_iso": "ISO 1600", "max_iso": "ISO 800"}


def test_choice_is_the_widest_aperture_where_both_are_sharp():
    rows = [row("f/2.8", 1.0, 0.2), row("f/4", 1.0, 0.5), row("f/5.6", 0.98, 0.9),
            row("f/8", 0.97, 1.0), row("f/11", 0.9, 1.0)]
    assert at.choose(rows, True) == (2, [])


def test_choice_stays_within_the_light_and_says_what_is_missing():
    rows = [row("f/4", 1.0, 0.4), row("f/5.6", 1.0, 0.7), row("f/8", 1.0, 1.0, short=1.0)]
    pick, notes = at.choose(rows, True)
    assert pick == 1
    assert "f/8 would make everything sharp" in notes[0] and "ISO 1600" in notes[0]


def test_choice_with_a_plain_backdrop_goes_by_the_faces():
    rows = [row("f/2.8", 1.0, 0.0), row("f/4", 0.99, 0.0)]
    pick, notes = at.choose(rows, False)
    assert pick == 0 and "no detail to measure" in notes[0]


def test_choice_when_nothing_is_bright_enough():
    pick, notes = at.choose([row("f/4", 1, 1, short=1.5), row("f/8", 1, 1, short=3.5)], True)
    assert pick == 0 and "not enough light even at f/4" in notes[0]


def test_person_area_covers_shoulders_and_everything_below():
    x1, y1, x2, y2 = at.person_area((0.4, 0.2, 0.6, 0.5))
    assert x1 < 0.4 and x2 > 0.6 and y1 < 0.2 and y2 == 1.0


def test_full_run_finds_the_aperture_where_the_background_comes_into_focus(tmp_path):
    c = cam()
    steps = []
    rep = at.tune(at.MockRig(c), lambda text, done, total: steps.append(text))
    assert [r["aperture"] for r in rep["rows"]] == ["f/2.8", "f/4", "f/5.6", "f/8", "f/11"]
    assert rep["chosen"] == {"aperture": "f/8", "shutter": "1/125", "iso": "ISO 1600"}
    assert rep["previous"] == {"aperture": "f/4", "shutter": "1/125", "iso": "ISO 400"}
    assert rep["background_measured"] and rep["changed"] and rep["notes"] == []
    bg = [r["bg"] for r in rep["rows"]]
    assert bg == sorted(bg) and bg[0] < 0.3 and bg[3] >= 0.85
    assert [r["chosen"] for r in rep["rows"]] == [False, False, False, True, False]
    # the camera really is on the chosen settings
    assert (c.props["fnumber"]["cur"], c.props["iso"]["cur"]) == (800, 1600)
    assert steps[0] == "Test photo 1 of 5 at f/2.8" and steps[-1] == "Comparing the test photos"


def test_full_run_with_too_little_light_settles_for_what_it_can_light():
    c = cam(iso={"values": [0xFFFFFF, 100, 200, 400, 800]})
    rep = at.tune(at.MockRig(c))
    assert rep["chosen"]["aperture"] == "f/5.6" and rep["chosen"]["iso"] == "ISO 800"
    assert "f/8 would make everything sharp" in rep["notes"][0]
    assert rep["rows"][3]["short"] == 1.0


def test_full_run_with_a_locked_aperture_only_advises():
    c = cam(fnumber={"cur": 140, "set": False, "values": []},
            shutter={"cur": ss(1, 30)}, iso={"cur": 100})
    rep = at.tune(at.MockRig(c))
    assert len(rep["rows"]) == 1 and rep["chosen"]["aperture"] == "f/1.4"
    assert rep["chosen"]["shutter"] == "1/125" and rep["chosen"]["iso"] == "ISO 400"   # two stops
    assert "would not let the booth change the aperture" in rep["notes"][0]
    assert c.props["fnumber"]["cur"] == 140


def test_plain_backdrop_is_reported_not_guessed():
    rep = at.tune(at.MockRig(cam(), textured_background=False))
    assert rep["background_measured"] is False
    assert all(r["bg"] is None for r in rep["rows"])
    assert rep["chosen"]["aperture"] == "f/2.8"


@pytest.mark.parametrize("change,phrase", [
    ({"mode": {"cur": 3}}, "mode dial to M"),
    ({"iso": {"cur": 0xFFFFFF}}, "fixed ISO"),
    ({"shutter": {"cur": 0}}, "not Bulb"),
])
def test_refuses_to_start_from_a_state_it_cannot_tune(change, phrase):
    c = cam(**change)
    before = {k: c.props[k]["cur"] for k in ("fnumber", "shutter", "iso")}
    with pytest.raises(at.TuneError, match=phrase):
        at.tune(at.MockRig(c))
    assert {k: c.props[k]["cur"] for k in before} == before


def test_no_face_stops_the_run_and_puts_the_camera_back():
    c = cam()
    rig = at.MockRig(c)
    rig.faces = lambda path: []
    with pytest.raises(at.TuneError, match="No face was found"):
        at.tune(rig)
    assert (c.props["fnumber"]["cur"], c.props["iso"]["cur"]) == (400, 400)


def test_cancel_puts_the_camera_back():
    c = cam()
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 2
    with pytest.raises(at.Cancelled):
        at.tune(at.MockRig(c), cancelled=cancelled)
    assert (c.props["fnumber"]["cur"], c.props["shutter"]["cur"], c.props["iso"]["cur"]) == \
        (400, ss(1, 125), 400)


def test_job_reports_and_restores():
    c = cam()
    j = at.Job()
    assert j.begin() and not j.begin()                 # one at a time
    j.run(at.MockRig(c))
    st = j.public()
    assert st["status"] == "done" and st["can_restore"] and "_orig" not in st
    assert j.restore(at.MockRig(c)) == {"ok": True, "error": None}
    assert (c.props["fnumber"]["cur"], c.props["iso"]["cur"]) == (400, 400)
    assert j.public() == {"status": "idle"}
    assert j.restore(at.MockRig(c))["ok"] is False     # nothing left to restore


def test_api_requires_admin(client):
    for method, path in [("get", "/api/camera/autotune"), ("post", "/api/camera/autotune"),
                         ("post", "/api/camera/autotune/cancel"),
                         ("post", "/api/camera/autotune/restore")]:
        assert getattr(client, method)(path).status_code == 401


def test_api_runs_a_tune_and_blocks_sessions_meanwhile(admin):
    admin.put("/api/settings", json={"camera": {"backend": "mock"}, "preview": {"source": "mock"}})
    ex._mock.__init__()
    at.job.__init__()
    r = admin.post("/api/camera/autotune").json()
    assert r["ok"] and r["status"] == "running"
    assert admin.post("/api/camera/autotune").json()["ok"] is False        # already running
    saw_busy = False
    for _ in range(100):
        st = admin.get("/api/camera/autotune").json()
        saw_busy = saw_busy or admin.get("/api/system/info").json()["busy"]
        if st["status"] != "running":
            break
        time.sleep(0.1)
    assert st["status"] == "done", st
    assert saw_busy                                     # triggers were locked out
    assert st["chosen"]["aperture"] == "f/8"
    time.sleep(0.2)
    assert admin.get("/api/system/info").json()["busy"] is False
    assert admin.post("/api/camera/autotune/restore").json()["ok"] is True
    d = admin.get("/api/camera/exposure").json()
    assert next(c for c in d["controls"] if c["key"] == "fnumber")["label"] == "f/4"
