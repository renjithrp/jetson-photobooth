"""Camera exposure: label formatting, the admin-facing description, and the API."""
from backend import exposure as ex


def ss(num, den):
    return (num << 16) | den


def test_aperture_labels():
    assert ex.fnumber_label(280) == "f/2.8"
    assert ex.fnumber_label(1100) == "f/11"
    assert ex.fnumber_label(140) == "f/1.4"
    assert ex.fnumber_label(0xFFFE) == "--"
    assert ex.fnumber_label(0xFFFF) == "--"


def test_shutter_labels():
    assert ex.shutter_label(ss(1, 125)) == "1/125"
    assert ex.shutter_label(ss(1, 8000)) == "1/8000"
    assert ex.shutter_label(ss(4, 10)) == '0.4"'
    assert ex.shutter_label(ss(13, 10)) == '1.3"'
    assert ex.shutter_label(ss(300, 10)) == '30"'
    assert ex.shutter_label(ss(1, 1)) == '1"'
    assert ex.shutter_label(0) == "Bulb"
    assert ex.shutter_label(0xFFFFFFFF) == "--"


def test_iso_labels():
    assert ex.iso_label(400) == "ISO 400"
    assert ex.iso_label(0xFFFFFF) == "ISO Auto"
    assert ex.iso_label((1 << 24) | 6400) == "ISO 6400 (Multi Frame NR)"
    assert ex.iso_label(0x10000032) == "ISO 50 (extended)"      # as the A7R IV reports it


def test_ev_labels_are_signed():
    assert ex.bias_label(0) == "±0 EV"
    assert ex.bias_label(700) == "+0.7 EV"
    assert ex.bias_label(0x10000 - 1300) == "-1.3 EV"      # int16 in an unsigned field


def _raw(mode=1, **over):
    props = {
        "fnumber": {"cur": 400, "get": True, "set": True, "values": [280, 400, 560]},
        "shutter": {"cur": ss(1, 125), "get": True, "set": True,
                    "values": [ss(1, 250), ss(1, 125), ss(1, 60)]},
        "iso": {"cur": 400, "get": True, "set": True, "values": [0xFFFFFF, 100, 400]},
        "bias": {"cur": 0, "get": True, "set": False, "values": []},
        "mode": {"cur": mode, "get": True, "set": False, "values": []},
        "meter": {"cur": 0x10000 - 700, "get": True, "set": False, "values": []},
        "lv_effect": {"cur": 1, "get": True, "set": False, "values": []},
    }
    props.update(over)
    return {"ok": True, "props": props}


def test_manual_mode_offers_all_three_and_shows_the_meter():
    d = ex.describe(_raw())
    assert d["ok"] and d["mode"]["short"] == "M" and d["mode"]["hint"] == ""
    by = {c["key"]: c for c in d["controls"]}
    assert by["shutter"]["label"] == "1/125" and by["shutter"]["settable"]
    assert [o["label"] for o in by["fnumber"]["options"]] == ["f/2.8", "f/4", "f/5.6"]
    assert by["iso"]["options"][0]["label"] == "ISO Auto"
    assert not by["bias"]["settable"] and by["bias"]["options"] == []
    assert d["meter"] == {"ev": -0.7, "label": "-0.7 EV", "source": "meter"}
    assert d["preview_effect"] == "on"


def test_aperture_priority_locks_the_shutter_and_explains_why():
    raw = _raw(mode=3, shutter={"cur": ss(1, 60), "get": True, "set": False, "values": []},
               bias={"cur": 300, "get": True, "set": True, "values": [0, 300, 700]})
    d = ex.describe(raw)
    by = {c["key"]: c for c in d["controls"]}
    assert d["mode"]["short"] == "A" and "mode dial to M" in d["mode"]["hint"]
    assert not by["shutter"]["settable"] and by["shutter"]["label"] == "1/60"
    assert by["bias"]["settable"]
    # outside M the readout is the compensation dialled in, not a metered offset
    assert d["meter"] == {"ev": 0.3, "label": "+0.3 EV", "source": "compensation"}


def test_auto_mode_and_unknown_mode_get_a_hint():
    assert "automatic mode" in ex.describe(_raw(mode=0x8000))["mode"]["hint"]
    assert ex.describe(_raw(mode=0x7777))["mode"]["short"] == "?"


def test_current_value_missing_from_the_list_is_still_selectable():
    raw = _raw(fnumber={"cur": 320, "get": True, "set": True, "values": [280, 400]})
    opts = {c["key"]: c for c in ex.describe(raw)["controls"]}["fnumber"]["options"]
    assert [o["value"] for o in opts] == [320, 280, 400]


def test_meter_is_hidden_when_the_camera_has_none():
    raw = _raw(meter={"cur": 0x7FFF, "get": True, "set": False, "values": []})
    assert ex.describe(raw)["meter"] is None
    raw = _raw()
    del raw["props"]["meter"]
    assert ex.describe(raw)["meter"] is None


def test_daemon_failures_are_described_not_raised():
    assert ex.describe({"ok": False, "busy": True})["busy"] is True
    assert "did not answer" in ex.describe({"ok": False})["error"]
    assert ex.describe({"ok": False, "error": "camera not connected"})["error"] == "camera not connected"


def test_api_requires_admin(client):
    assert client.get("/api/camera/exposure").status_code == 401
    assert client.post("/api/camera/exposure", json={"prop": "iso", "value": 100}).status_code == 401


def test_api_reads_and_sets_on_the_mock_camera(admin):
    admin.put("/api/settings", json={"camera": {"backend": "mock"}, "preview": {"source": "mock"}})
    d = admin.get("/api/camera/exposure").json()
    assert d["ok"] and {c["key"] for c in d["controls"]} == {"shutter", "fnumber", "iso", "bias", "size", "quality"}

    iso = next(c for c in d["controls"] if c["key"] == "iso")
    target = next(o for o in iso["options"] if o["label"] == "ISO 1600")
    after = admin.post("/api/camera/exposure", json={"prop": "iso", "value": target["value"]}).json()
    assert after["ok"]
    assert next(c for c in after["controls"] if c["key"] == "iso")["label"] == "ISO 1600"
    assert after["meter"]["ev"] == 2.0            # two stops over the mock's baseline


def test_api_rejects_values_the_camera_does_not_offer(admin):
    admin.put("/api/settings", json={"camera": {"backend": "mock"}, "preview": {"source": "mock"}})
    r = admin.post("/api/camera/exposure", json={"prop": "iso", "value": 123}).json()
    assert r["ok"] is False and "not a value" in r["error"]
    assert admin.post("/api/camera/exposure", json={"prop": "zoom", "value": 1}).status_code == 400
    assert admin.post("/api/camera/exposure", json={"prop": "iso", "value": "x"}).status_code == 400


def _jpeg(level):
    import io
    from PIL import Image
    b = io.BytesIO()
    Image.new("RGB", (96, 64), (level,) * 3).save(b, "JPEG")
    return b.getvalue()


def test_preview_meter_reads_grey_as_zero_and_tracks_brightness():
    assert abs(ex.frame_ev(_jpeg(117))) < 0.15          # 18% grey in sRGB
    assert ex.frame_ev(_jpeg(40)) < -2
    assert ex.frame_ev(_jpeg(230)) > 1.5
    assert ex.frame_ev(b"not a jpeg") is None


def test_preview_meter_fills_in_only_when_the_body_has_none_and_preview_shows_exposure():
    raw = _raw()
    del raw["props"]["meter"]
    assert ex.describe(raw, _jpeg(40))["meter"]["source"] == "preview"
    assert ex.describe(_raw(), _jpeg(40))["meter"]["source"] == "meter"
    raw["props"]["lv_effect"]["cur"] = 2                # Setting Effect OFF
    assert ex.describe(raw, _jpeg(40))["meter"] is None


# ---- photo size and JPEG quality ---------------------------------------------
def test_size_and_quality_labels():
    assert ex.size_label(1) == "L (61 MP)" and ex.size_label(2) == "M (26 MP)"
    assert ex.size_label(3) == "S (15 MP)" and ex.size_label(9) == "Size 9"
    assert ex.quality_label(2) == "Standard" and ex.quality_label(4) == "Extra Fine"
    assert ex.quality_label(7) == "Quality 7"


def test_size_and_quality_are_described_with_their_speed_cost():
    raw = {"ok": True, "props": {
        "mode": {"cur": 1},
        "size": {"cur": 2, "get": True, "set": True, "values": [1, 2, 3]},
        "quality": {"cur": 2, "get": True, "set": True, "values": [4, 3, 2]}}}
    by = {c["key"]: c for c in ex.describe(raw)["controls"]}
    assert by["size"]["title"] == "Photo size" and by["size"]["label"] == "M (26 MP)"
    opts = {o["value"]: o for o in by["size"]["options"]}
    assert "slower" in opts[1]["detail"] and opts[2]["detail"] == "" and "faster" in opts[3]["detail"]
    q = {o["value"]: o for o in by["quality"]["options"]}
    assert [o["label"] for o in by["quality"]["options"]] == ["Extra Fine", "Fine", "Standard"]
    assert "slower" in q[4]["detail"] and "no slower" in q[3]["detail"]


def test_exposure_options_carry_an_empty_detail():
    raw = {"ok": True, "props": {"mode": {"cur": 1},
           "iso": {"cur": 400, "get": True, "set": True, "values": [100, 400]}}}
    (iso,) = ex.describe(raw)["controls"]
    assert all(o["detail"] == "" for o in iso["options"])


def test_size_and_quality_can_be_set_through_the_api(admin):
    admin.put("/api/settings", json={"camera": {"backend": "mock"}, "preview": {"source": "mock"}})
    d = admin.get("/api/camera/exposure").json()
    keys = [c["key"] for c in d["controls"]]
    assert keys[-2:] == ["size", "quality"]
    r = admin.post("/api/camera/exposure", json={"prop": "size", "value": 1}).json()
    assert {c["key"]: c for c in r["controls"]}["size"]["label"] == "L (61 MP)"
    r = admin.post("/api/camera/exposure", json={"prop": "quality", "value": 3}).json()
    assert {c["key"]: c for c in r["controls"]}["quality"]["label"] == "Fine"
    bad = admin.post("/api/camera/exposure", json={"prop": "size", "value": 4}).json()
    assert bad["ok"] is False                       # not a size this camera offers
    admin.post("/api/camera/exposure", json={"prop": "size", "value": 2})
    admin.post("/api/camera/exposure", json={"prop": "quality", "value": 2})
