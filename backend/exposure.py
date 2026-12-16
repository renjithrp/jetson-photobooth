"""Camera exposure for the admin console: aperture, shutter speed, ISO, exposure
compensation, the exposure mode and the camera's own meter reading.

The Sony camera daemon (native/cameraDaemon.cpp, GET /exposure and /exposure/set)
passes the SDK's raw integers through untouched; everything that turns them into
"f/2.8", "1/125" or "ISO 400" lives here, where it can be unit-tested without a
camera. With no Sony daemon (mock / webcam backends) a small in-memory fake stands
in so the admin panel can still be exercised.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request

from .models import Settings

# ---- raw value -> label ----------------------------------------------------
_FNUM_UNKNOWN, _FNUM_NOTHING = 0xFFFE, 0xFFFF
_SS_BULB, _SS_NOTHING = 0x00000000, 0xFFFFFFFF
_ISO_AUTO = 0xFFFFFF
_ISO_MODES = {1: "Multi Frame NR", 2: "Multi Frame NR High"}

# CrExposureProgram: what the mode dial is on, and what that lets the booth change.
_MODES = {
    0x0001: ("M", "Manual"),
    0x0002: ("P", "Program auto"),
    0x0003: ("A", "Aperture priority"),
    0x0004: ("S", "Shutter priority"),
    0x8000: ("Auto", "Intelligent auto"),
    0x8001: ("Auto+", "Superior auto"),
}
_MODE_HINTS = {
    "M": "",
    "A": "Aperture priority: the camera picks the shutter speed. Turn the mode dial "
         "to M to set all three.",
    "S": "Shutter priority: the camera picks the aperture. Turn the mode dial to M to "
         "set all three.",
    "P": "Program auto: the camera picks aperture and shutter speed. Turn the mode "
         "dial to M to set them.",
}
_AUTO_HINT = ("The camera is in an automatic mode and chooses the exposure itself. "
              "Turn the mode dial to M to set it from here.")


def _s16(v: int) -> int:
    """The SDK hands signed 16-bit values back in an unsigned field."""
    v &= 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def fnumber_label(v: int) -> str:
    if v in (_FNUM_UNKNOWN, _FNUM_NOTHING) or v <= 0:
        return "--"
    return f"f/{v / 100:g}"


def shutter_label(v: int) -> str:
    if v == _SS_BULB:
        return "Bulb"
    if v == _SS_NOTHING:
        return "--"
    num, den = (v >> 16) & 0xFFFF, v & 0xFFFF
    if den == 0:
        return "--"
    if num == 1 and den > 1:
        return f"1/{den}"                    # 1/125
    return f'{num / den:g}"'                 # 0.4", 1.3", 30"


def iso_label(v: int) -> str:
    # low 24 bits: the ISO number; top byte: 0x10 = extended range, low nibble = NR mode
    value, flags = v & 0xFFFFFF, (v >> 24) & 0xFF
    text = "ISO Auto" if value == _ISO_AUTO else f"ISO {value}"
    notes = []
    if flags & 0x10:
        notes.append("extended")
    if flags & 0x0F in _ISO_MODES:
        notes.append(_ISO_MODES[flags & 0x0F])
    return f"{text} ({', '.join(notes)})" if notes else text


def frame_ev(jpeg: bytes) -> float | None:
    """How far a live-view frame's overall brightness is from mid-grey, in stops.

    A stand-in meter for bodies that don't report one (the A7R IV doesn't): average
    the frame in linear light and compare with 18% grey. Only meaningful while the
    camera's live view shows the exposure (Setting Effect ON)."""
    try:
        import io
        import math
        from PIL import Image
        im = Image.open(io.BytesIO(jpeg)).convert("L").resize((64, 43))
        px = im.getdata()
        lin = sum(((p / 255) ** 2.2) for p in px) / len(px)
        return max(-5.0, min(5.0, math.log2(max(lin, 1e-4) / 0.18)))
    except Exception:
        return None


def ev_label(ev: float) -> str:
    if abs(ev) < 0.05:
        return "±0 EV"
    return f"{ev:+.1f} EV"


def bias_label(v: int) -> str:
    return ev_label(_s16(v) / 1000)


# CrImageSize / CrImageQuality. The megapixel figures are the A7R IV's full-frame
# 3:2 sizes. The "detail" notes are what each choice cost on this booth, measured
# 2026-12-15 over USB 3 (10 photos each, against M + Standard): shutter to photo
# on the Jetson.
_SIZES = {1: ("L (61 MP)", "about 0.4 s slower per photo"),
          2: ("M (26 MP)", ""),
          3: ("S (15 MP)", "about 0.1 s faster per photo"),
          4: ("VGA", "")}
_QUALITIES = {1: ("Light", ""),
              2: ("Standard", ""),
              3: ("Fine", "no slower than Standard"),
              4: ("Extra Fine", "about 0.15 s slower per photo")}


def size_label(v: int) -> str:
    return _SIZES.get(v, (f"Size {v}", ""))[0]


def quality_label(v: int) -> str:
    return _QUALITIES.get(v, (f"Quality {v}", ""))[0]


_LABELS = {"fnumber": fnumber_label, "shutter": shutter_label,
           "iso": iso_label, "bias": bias_label,
           "size": size_label, "quality": quality_label}
_DETAILS = {"size": lambda v: _SIZES.get(v, ("", ""))[1],
            "quality": lambda v: _QUALITIES.get(v, ("", ""))[1]}
_TITLES = {"fnumber": "Aperture", "shutter": "Shutter speed",
           "iso": "ISO", "bias": "Exposure compensation",
           "size": "Photo size", "quality": "JPEG quality"}
CONTROLS = ("shutter", "fnumber", "iso", "bias", "size", "quality")


def describe(raw: dict, frame: bytes | None = None) -> dict:
    """Turn the daemon's raw exposure state into what the admin panel renders."""
    if not raw.get("ok"):
        if raw.get("busy"):
            return {"ok": False, "busy": True, "error": "The camera is busy taking a photo."}
        return {"ok": False, "error": raw.get("error") or "The camera did not answer."}
    props = raw.get("props") or {}

    mode_raw = (props.get("mode") or {}).get("cur")
    short, name = _MODES.get(mode_raw, ("?", "Unknown mode"))
    hint = _MODE_HINTS.get(short, _AUTO_HINT if mode_raw is not None else "")

    controls = []
    for key in CONTROLS:
        p = props.get(key)
        if not p:
            continue
        label = _LABELS[key]
        detail = _DETAILS.get(key, lambda v: "")
        cur = p.get("cur", 0)
        values = list(p.get("values") or [])
        settable = bool(p.get("set")) and len(values) > 1
        # the current value must be selectable even if the camera left it off its list
        if cur not in values:
            values = [cur] + values
        controls.append({
            "key": key, "title": _TITLES[key], "value": cur, "label": label(cur),
            "settable": settable,
            "options": [{"value": v, "label": label(v), "detail": detail(v)}
                        for v in values] if settable else [],
        })

    # Metering. In M the camera reports how far the chosen exposure is from what its
    # meter wants ("metered manual"). In the automatic modes it exposes to the meter
    # by definition, so the only offset is the exposure compensation dialled in.
    meter = None
    m = props.get("meter")
    if short == "M" and m and m.get("get"):
        ev = _s16(m.get("cur", 0)) / 1000
        if abs(ev) <= 10:                    # out-of-range sentinel: nothing to show
            meter = {"ev": round(ev, 2), "label": ev_label(ev), "source": "meter"}
    if meter is None and short != "M":
        b = props.get("bias")
        if b:
            ev = _s16(b.get("cur", 0)) / 1000
            meter = {"ev": round(ev, 2), "label": ev_label(ev), "source": "compensation"}

    lv = (props.get("lv_effect") or {}).get("cur")
    # No meter from the body in M: estimate one from the preview, if it shows exposure.
    if meter is None and short == "M" and frame and lv == 1:
        ev = frame_ev(frame)
        if ev is not None:
            meter = {"ev": round(ev, 2), "label": ev_label(ev), "source": "preview"}
    return {
        "ok": True,
        "mode": {"short": short, "name": name, "hint": hint},
        "controls": controls,
        "meter": meter,
        # 1 = Setting Effect ON (preview brightness follows the exposure), 2 = OFF
        "preview_effect": {1: "on", 2: "off"}.get(lv, "unknown"),
    }


# ---- transport -------------------------------------------------------------
def uses_daemon(s: Settings) -> bool:
    return s.camera.backend == "sony" and s.preview.source == "sony_http"


def _daemon(s: Settings, path: str, timeout: float = 6.0) -> dict:
    base = (s.preview.sony_http_url or "http://127.0.0.1:8080/").rstrip("/")
    try:
        with urllib.request.urlopen(base + path, timeout=timeout) as r:   # closes the socket
            return json.loads(r.read().decode())
    except Exception as e:
        # an old daemon answers /exposure with the live-view stream or a 404
        return {"ok": False, "error": f"The camera daemon did not answer ({e}). "
                                      "It may need rebuilding with exposure support."}


class _MockCamera:
    """Stand-in exposure state for the mock / webcam backends (dev, tests)."""

    def __init__(self) -> None:
        f = [140, 180, 200, 280, 400, 560, 800, 1100, 1600]
        ss = [(1 << 16) | d for d in (1000, 500, 250, 125, 60, 30, 15, 8)] + [(10 << 16) | 10]
        iso = [_ISO_AUTO, 100, 200, 400, 800, 1600, 3200, 6400]
        self.props = {
            "fnumber": {"cur": 400, "get": True, "set": True, "values": f},
            "shutter": {"cur": (1 << 16) | 125, "get": True, "set": True, "values": ss},
            "iso": {"cur": 400, "get": True, "set": True, "values": iso},
            "bias": {"cur": 0, "get": True, "set": False, "values": []},
            "size": {"cur": 2, "get": True, "set": True, "values": [1, 2, 3]},
            "quality": {"cur": 2, "get": True, "set": True, "values": [4, 3, 2]},
            "mode": {"cur": 1, "get": True, "set": False, "values": []},
            "meter": {"cur": 0, "get": True, "set": False, "values": []},
            "lv_effect": {"cur": 1, "get": True, "set": False, "values": []},
        }

    def _meter(self) -> None:
        """A toy meter so the readout moves: stops relative to f/4, 1/125, ISO 400."""
        import math
        p = self.props
        f = p["fnumber"]["cur"] / 100
        num, den = p["shutter"]["cur"] >> 16, p["shutter"]["cur"] & 0xFFFF
        iso = 400 if p["iso"]["cur"] == _ISO_AUTO else p["iso"]["cur"]
        if not den or not num or f <= 0 or iso <= 0:      # Bulb / nothing to meter
            p["meter"]["cur"] = 0
            return
        ev = (math.log2((num / den) / (1 / 125)) + math.log2(iso / 400)
              - 2 * math.log2(f / 4))
        p["meter"]["cur"] = int(round(max(-5, min(5, ev)) * 1000)) & 0xFFFF

    def state(self) -> dict:
        self._meter()
        return {"ok": True, "props": self.props}

    def set(self, prop: str, value: int) -> dict:
        p = self.props.get(prop)
        if not p or prop not in CONTROLS:
            return {"ok": False, "error": "unknown setting"}
        if not p["set"]:
            return {"ok": False, "error": "the camera's current mode does not allow changing this"}
        if value not in p["values"]:
            return {"ok": False, "error": "not a value the camera offers right now"}
        p["cur"] = value
        return self.state()


_mock = _MockCamera()


def read(s: Settings, frame: bytes | None = None) -> dict:
    """Blocking. Current exposure state, described for the admin panel. `frame` is
    the latest live-view JPEG, used to estimate a meter when the body has none."""
    return describe(_daemon(s, "/exposure") if uses_daemon(s) else _mock.state(), frame)


def write(s: Settings, prop: str, value: int, frame: bytes | None = None) -> dict:
    """Blocking. Set one control, then return the refreshed state."""
    if prop not in CONTROLS:
        return {"ok": False, "error": "unknown setting"}
    if uses_daemon(s):
        q = urllib.parse.urlencode({"prop": prop, "value": int(value)})
        raw = _daemon(s, "/exposure/set?" + q, timeout=15.0)   # the daemon retries a just-shot camera
    else:
        raw = _mock.set(prop, int(value))
    return describe(raw, frame)
