"""Auto-tune sharpness: find the widest aperture at which both the people and the
background are sharp, and set shutter speed and ISO to go with it.

How it works (someone has to stand where guests will stand):

1. Read the camera's exposure. The mode dial must be on M.
2. Fix the shutter at 1/125 (fast enough that people don't blur).
3. For each aperture from about f/2.8 to f/11: set it, raise the ISO by exactly the
   light the smaller aperture loses (so every test photo is as bright as the picture
   was when tuning started), take a test photo and measure how sharp the faces and
   the background are.
4. Pick the widest aperture — least ISO, least noise — at which faces and background
   are both within 15% of the sharpest seen, among the apertures the light allows.
5. Apply it, and say plainly if there was not enough light to get there.

It is measurement and search, not a trained model. Test photos are deleted; they
never reach the gallery or the cloud. The camera is talked to through a small `Rig`
so the whole procedure runs against a simulated camera in tests and on a dev machine.
"""
from __future__ import annotations

import logging
import math
import shutil
import tempfile
import threading
import time
from pathlib import Path

from . import exposure as ex

log = logging.getLogger("booth.autotune")

MODE_M = 0x0001
SHUTTER_SECONDS = 1 / 125          # slowest shutter we allow for people
SWEEP_STOPS = (2.8, 4.0, 5.6, 8.0, 11.0)
GOOD_ENOUGH = 0.85                 # "sharp" = within 15% of the sharpest measured
SHORT_OF_LIGHT = 0.34              # more than a third of a stop under = too dark
GRID = (16, 10)                    # background tiles: columns, rows


class TuneError(Exception):
    """Something the operator can fix; the message is shown as-is."""


class Cancelled(Exception):
    pass


# ---- sharpness measurement -------------------------------------------------
def load_gray(path, width: int = 2000):
    """The photo as a float array 0..1, scaled down to `width` (averaging pixels
    also averages out sensor noise, which would otherwise read as 'detail')."""
    import numpy as np
    from PIL import Image

    im = Image.open(path)
    im.draft("L", (width, width))            # cheap JPEG downscale for 26 MP files
    im = im.convert("L")
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.BILINEAR)
    return np.asarray(im, dtype="float32") / 255.0


def _laplacian(g):
    import numpy as np
    out = np.zeros_like(g)
    out[1:-1, 1:-1] = (4 * g[1:-1, 1:-1] - g[:-2, 1:-1] - g[2:, 1:-1]
                       - g[1:-1, :-2] - g[1:-1, 2:])
    return out


def _score(g, lap, x1, y1, x2, y2) -> float:
    """Fine detail in a pixel box: Laplacian variance, relative to its brightness so
    a slightly darker or brighter test photo doesn't read as softer or sharper."""
    a, b = lap[y1:y2, x1:x2], g[y1:y2, x1:x2]
    if a.size < 64:
        return 0.0
    return float(a.var() / max(float(b.mean()), 0.05) ** 2)


def _px(box, w, h):
    x1, y1, x2, y2 = box
    c = lambda v, n: int(max(0, min(n, round(v * n))))      # noqa: E731
    return c(x1, w), c(y1, h), c(x2, w), c(y2, h)


def person_area(face):
    """The part of the frame a person occupies, from their face box (all 0..1):
    shoulders either side, hair above, and everything below."""
    x1, y1, x2, y2 = face
    w, h = x2 - x1, y2 - y1
    return (x1 - 1.2 * w, y1 - 0.8 * h, x2 + 1.2 * w, 1.0)


def measure(path, faces) -> dict:
    """Sharpness of one test photo: the softest face (so a back row counts) and a
    grid of background tiles with the people masked out."""
    import numpy as np

    g = load_gray(path)
    lap = _laplacian(g)
    h, w = g.shape
    face_scores = [_score(g, lap, *_px(f, w, h)) for f in faces]
    cols, rows = GRID
    tiles = np.zeros((rows, cols), dtype="float32")
    is_bg = np.ones((rows, cols), dtype=bool)
    areas = [person_area(f) for f in faces]
    for r in range(rows):
        for c in range(cols):
            box = (c / cols, r / rows, (c + 1) / cols, (r + 1) / rows)
            tiles[r, c] = _score(g, lap, *_px(box, w, h))
            for (ax1, ay1, ax2, ay2) in areas:
                if box[0] < ax2 and box[2] > ax1 and box[1] < ay2 and box[3] > ay1:
                    is_bg[r, c] = False
    return {"face": min(face_scores) if face_scores else 0.0,
            "tiles": tiles, "is_bg": is_bg}


def background_scores(shots: list[dict]) -> tuple[list[float], bool]:
    """One background number per test photo, from the same tiles in each: the
    quarter of the background that shows the most detail in any photo. Returns the
    scores and whether the background has enough detail to judge at all (a plain
    backdrop has nothing to be sharp or soft)."""
    import numpy as np

    if not shots:
        return [], False
    bg = np.logical_and.reduce([s["is_bg"] for s in shots])
    if bg.sum() < 4:
        return [0.0] * len(shots), False
    best = np.max([s["tiles"] for s in shots], axis=0)
    cut = np.quantile(best[bg], 0.75)
    pick = bg & (best >= cut)
    scores = [float(s["tiles"][pick].mean()) for s in shots]
    face_ref = max((s["face"] for s in shots), default=0.0)
    informative = max(scores) > 0.02 * face_ref and max(scores) > 1e-5
    return scores, informative


# ---- exposure arithmetic ---------------------------------------------------
def shutter_seconds(v: int) -> float | None:
    num, den = (v >> 16) & 0xFFFF, v & 0xFFFF
    if v in (0, 0xFFFFFFFF) or den == 0:
        return None
    return num / den


def pick_shutter(values: list[int], current: int) -> int:
    """The slowest listed speed that is still 1/125 or faster."""
    ok = [(shutter_seconds(v), v) for v in values if shutter_seconds(v)]
    fast = [p for p in ok if p[0] <= SHUTTER_SECONDS * 1.001]
    return max(fast)[1] if fast else current


def plain_isos(values: list[int]) -> list[int]:
    """Fixed, native ISO numbers the camera offers (no Auto, extended or NR modes)."""
    return sorted(v for v in values if v != 0xFFFFFF and (v >> 24) == 0 and v > 0)


def sweep_apertures(values: list[int], current: int, settable: bool) -> list[int]:
    """Roughly whole stops from f/2.8 (or the lens's widest) to f/11."""
    if not settable or len(values) < 2:
        return [current]
    real = sorted(v for v in values if 0 < v < 0xFFFE)
    out: list[int] = []
    for stop in SWEEP_STOPS:
        want = max(stop * 100, real[0])
        v = min(real, key=lambda x: abs(math.log2(x / want)))
        if v not in out and v <= 1300:
            out.append(v)
    return out or [current]


def iso_for(base_iso: int, base_f: int, base_t: float, f: int, t: float,
            isos: list[int]) -> tuple[int, float]:
    """ISO that keeps the picture as bright as it was at (base_f, base_t, base_iso),
    snapped to what the camera offers. Second value: stops still missing when even
    the highest ISO is not enough (0 when the light is sufficient)."""
    need = base_iso * (f / base_f) ** 2 * (base_t / t)
    pick = min(isos, key=lambda v: abs(math.log2(v / need)))
    return pick, max(0.0, math.log2(need / pick))


# ---- the choice ------------------------------------------------------------
def choose(rows: list[dict], bg_informative: bool) -> tuple[int, list[str]]:
    """Index of the winning row and the notes that explain it. Each row has
    face/bg (sharpness relative to the best seen, 0..1) and short (stops too dark)."""
    notes: list[str] = []

    def sharp(r):
        return r["face"] >= GOOD_ENOUGH and (not bg_informative or r["bg"] >= GOOD_ENOUGH)

    def quality(r):
        return min(r["face"], r["bg"]) if bg_informative else r["face"]

    lit = [i for i, r in enumerate(rows) if r["short"] <= SHORT_OF_LIGHT]
    wanted = next((i for i, r in enumerate(rows) if sharp(r)), None)
    if not bg_informative:
        notes.append("The background has no detail to measure (a plain backdrop?), so "
                     "the choice is based on the faces alone.")
    if not lit:
        best = min(range(len(rows)), key=lambda i: rows[i]["short"])
        notes.append(f"There is not enough light even at {rows[best]['aperture']}: it is "
                     f"about {rows[best]['short']:.1f} stops too dark at the highest ISO "
                     "the camera offers. Add light or raise the camera's ISO limit.")
        return best, notes
    pick = next((i for i in lit if sharp(rows[i])), None)
    if pick is not None:
        return pick, notes
    pick = max(lit, key=lambda i: (round(quality(rows[i]), 3), -i))
    if wanted is not None:
        r = rows[wanted]
        notes.append(f"{r['aperture']} would make everything sharp, but there is not "
                     f"enough light for it: it needs about {r['needs_iso']} and the "
                     f"camera offers up to {r['max_iso']}. Add light or raise the "
                     f"camera's ISO limit, then run this again. Using "
                     f"{rows[pick]['aperture']} for now.")
    elif len(rows) > 1:
        notes.append("No aperture made both the faces and the background fully sharp; "
                     "this is the best of those tried.")
    return pick, notes


# ---- talking to the camera -------------------------------------------------
class Rig:
    """What the tuner needs from a camera."""
    face_detection = True

    def raw(self) -> dict: raise NotImplementedError
    def set(self, prop: str, value: int) -> dict: raise NotImplementedError
    def shoot(self, into: Path) -> Path: raise NotImplementedError
    def faces(self, path: Path) -> list: raise NotImplementedError     # boxes, 0..1


class DaemonRig(Rig):
    """The real camera, through the Sony daemon and the booth's face engine."""

    def __init__(self, settings, engine) -> None:
        self.s, self.engine = settings, engine
        self.face_detection = bool(engine and engine.available()[0])

    def raw(self) -> dict:
        for _ in range(4):
            r = ex._daemon(self.s, "/exposure")
            if not r.get("busy"):
                return r
            time.sleep(0.5)
        return r

    def set(self, prop: str, value: int) -> dict:
        import urllib.parse
        q = urllib.parse.urlencode({"prop": prop, "value": int(value)})
        for _ in range(4):
            r = ex._daemon(self.s, "/exposure/set?" + q, timeout=10.0)
            if not r.get("busy"):
                return r
            time.sleep(0.5)
        return r

    def shoot(self, into: Path) -> Path:
        from .camera import daemon_capture
        return daemon_capture(self.s, into, 1)[0]

    def faces(self, path: Path) -> list:
        return self.engine.face_boxes(path) if self.face_detection else []


class MockRig(Rig):
    """A simulated camera and scene: a sharp 'face' in front of a textured wall that
    is out of focus at wide apertures and comes into focus by f/8."""
    FACE = (0.42, 0.22, 0.58, 0.50)

    def __init__(self, cam: "ex._MockCamera | None" = None, delay: float = 0.0,
                 textured_background: bool = True) -> None:
        self.cam = cam or ex._mock
        self.delay = delay
        self.textured = textured_background
        self.n = 0

    def raw(self) -> dict:
        return self.cam.state()

    def set(self, prop: str, value: int) -> dict:
        return self.cam.set(prop, value)

    def faces(self, path: Path) -> list:
        return [self.FACE]

    def shoot(self, into: Path) -> Path:
        import numpy as np
        from PIL import Image, ImageFilter

        time.sleep(self.delay)
        f = self.cam.props["fnumber"]["cur"] / 100
        rng = np.random.default_rng(7)
        w, h = 1200, 800
        wall = rng.integers(60, 200, (h, w)) if self.textured else np.full((h, w), 128)
        bg = Image.fromarray(wall.astype("uint8"), "L")
        blur = max(0.0, 14 / f - 1.75)                # in focus from f/8
        if blur:
            bg = bg.filter(ImageFilter.GaussianBlur(blur))
        x1, y1, x2, y2 = _px(self.FACE, w, h)
        face = rng.integers(60, 200, (y2 - y1, x2 - x1)).astype("uint8")
        bg.paste(Image.fromarray(face, "L"), (x1, y1))
        self.n += 1
        out = Path(into) / f"mock_{self.n:02d}.jpg"
        bg.convert("RGB").save(out, "JPEG", quality=95)
        return out


# ---- the procedure ---------------------------------------------------------
def _prop(raw: dict, key: str) -> dict:
    p = (raw.get("props") or {}).get(key)
    if not p:
        raise TuneError(f"The camera did not report its {ex._TITLES.get(key, key).lower()}.")
    return p


def _set(rig: Rig, prop: str, value: int) -> None:
    r = rig.set(prop, value)
    if not r.get("ok"):
        raise TuneError(f"Could not set {ex._TITLES[prop].lower()} to "
                        f"{ex._LABELS[prop](value)}: {r.get('error') or 'the camera is busy'}.")
    if _prop(r, prop).get("cur") != value:
        raise TuneError(f"The camera did not take {ex._LABELS[prop](value)}.")


def tune(rig: Rig, progress=lambda text, done, total: None,
         cancelled=lambda: False) -> dict:
    """Run the whole procedure. Returns the report; raises TuneError / Cancelled
    (after putting the camera back as it was)."""
    raw = rig.raw()
    if not raw.get("ok"):
        raise TuneError(raw.get("error") or "The camera did not answer.")
    if _prop(raw, "mode").get("cur") != MODE_M:
        raise TuneError("Turn the camera's mode dial to M, then run this again.")
    fp, sp, ip = _prop(raw, "fnumber"), _prop(raw, "shutter"), _prop(raw, "iso")
    if not (sp.get("set") and ip.get("set")):
        raise TuneError("The camera is not letting the booth change shutter speed and ISO.")
    isos = plain_isos(ip.get("values") or [])
    if not isos:
        raise TuneError("The camera offers no fixed ISO values to choose from.")
    orig = {"fnumber": fp["cur"], "shutter": sp["cur"], "iso": ip["cur"]}
    base_f = orig["fnumber"]
    base_t = shutter_seconds(orig["shutter"])
    base_iso = orig["iso"] & 0xFFFFFF
    if not base_t:
        raise TuneError("Set a normal shutter speed (not Bulb) before tuning.")
    if orig["iso"] == 0xFFFFFF or (orig["iso"] >> 24):
        raise TuneError("Set a fixed ISO (not Auto) and a good exposure before tuning: "
                        "the tuner keeps the picture as bright as it is when it starts.")
    if not 0 < base_f < 0xFFFE:
        raise TuneError("The camera is not reporting the lens's aperture.")

    aperture_locked = not (fp.get("set") and len(fp.get("values") or []) > 1)
    apertures = sweep_apertures(fp.get("values") or [], base_f, not aperture_locked)
    shutter = pick_shutter(sp.get("values") or [], orig["shutter"])
    t = shutter_seconds(shutter) or base_t
    total = len(apertures) + 1
    tmp = Path(tempfile.mkdtemp(prefix="autotune_"))
    shots: list[dict] = []
    rows: list[dict] = []
    changed = False
    try:
        changed = True
        _set(rig, "shutter", shutter)
        for n, f in enumerate(apertures):
            if cancelled():
                raise Cancelled()
            label = ex.fnumber_label(f)
            progress(f"Test photo {n + 1} of {len(apertures)} at {label}", n, total)
            if not aperture_locked:
                _set(rig, "fnumber", f)
            iso, short = iso_for(base_iso, base_f, base_t, f, t, isos)
            _set(rig, "iso", iso)
            time.sleep(0.3)
            path = rig.shoot(tmp)
            faces = rig.faces(path)
            if not faces and rig.face_detection:
                raise TuneError("No face was found in the test photo. Someone needs to "
                                "stand where guests will stand, facing the camera.")
            if not faces:
                faces = [(0.35, 0.2, 0.65, 0.6)]      # no detector: judge the centre
            shots.append(measure(path, faces))
            path.unlink(missing_ok=True)
            need = base_iso * (f / base_f) ** 2 * (base_t / t)
            rows.append({"fnumber": f, "aperture": label, "iso": iso,
                         "iso_label": ex.iso_label(iso), "short": round(short, 2),
                         "needs_iso": f"ISO {int(round(need, -2))}",
                         "max_iso": ex.iso_label(isos[-1]), "people": len(faces)})
        if cancelled():
            raise Cancelled()
        progress("Comparing the test photos", len(apertures), total)
        bg, informative = background_scores(shots)
        face_best = max(s["face"] for s in shots) or 1.0
        bg_best = max(bg) or 1.0
        for r, s, b in zip(rows, shots, bg):
            r["face"] = round(s["face"] / face_best, 2)
            r["bg"] = round(b / bg_best, 2) if informative else None
        pick, notes = choose([dict(r, bg=r["bg"] or 0.0) for r in rows], informative)
        win = rows[pick]
        if not aperture_locked:
            _set(rig, "fnumber", win["fnumber"])
        _set(rig, "iso", win["iso"])
    except BaseException:
        if changed:
            restore(rig, orig, locked=aperture_locked)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if aperture_locked:
        notes.insert(0, "The camera would not let the booth change the aperture (lens "
                        "aperture ring off “A”, or a manual lens), so only "
                        f"{win['aperture']} could be tested. Set the ring to “A” and run "
                        "this again to compare apertures."
                        + ("" if not informative or win["bg"] is None else
                           " At this aperture the background shows about "
                           f"{round(100 * min(1.0, bg[pick] / (shots[pick]['face'] or 1)))}% "
                           "of the fine detail the faces do."))
    if not rig.face_detection:
        notes.append("Face detection is switched off on the booth, so the centre of the "
                     "frame was treated as the people.")
    for r in rows:
        r["chosen"] = r is win
        for k in ("fnumber", "needs_iso", "max_iso"):
            r.pop(k, None)
    new = {"fnumber": win_value(apertures, pick, base_f, aperture_locked),
           "shutter": shutter, "iso": win["iso"]}
    return {"chosen": _labels(new), "previous": _labels(orig), "rows": rows,
            "notes": notes, "background_measured": informative,
            "changed": new != orig, "_orig": orig, "_locked": aperture_locked}


def win_value(apertures, pick, base_f, locked):
    return base_f if locked else apertures[pick]


def _labels(v: dict) -> dict:
    return {"aperture": ex.fnumber_label(v["fnumber"]),
            "shutter": ex.shutter_label(v["shutter"]), "iso": ex.iso_label(v["iso"])}


def restore(rig: Rig, orig: dict, locked: bool = False) -> bool:
    """Put aperture, shutter speed and ISO back. Best effort; True if all took."""
    ok = True
    for prop in ("fnumber", "shutter", "iso"):
        if prop == "fnumber" and locked:
            continue
        try:
            _set(rig, prop, orig[prop])
        except Exception as e:
            ok = False
            log.warning("auto-tune: could not restore %s: %s", prop, e)
    return ok


# ---- one job at a time, with progress the admin page can poll ---------------
class Job:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self.state: dict = {"status": "idle"}
        self._undo: tuple | None = None          # (orig values, aperture locked)

    @property
    def running(self) -> bool:
        return self.state.get("status") == "running"

    def public(self) -> dict:
        with self._lock:
            return {k: v for k, v in self.state.items() if not k.startswith("_")}

    def _put(self, **kw) -> None:
        with self._lock:
            self.state = kw

    def begin(self) -> bool:
        with self._lock:
            if self.state.get("status") == "running":
                return False
            self._cancel.clear()
            self.state = {"status": "running", "step": "Reading the camera",
                          "done": 0, "total": 1}
            return True

    def cancel(self) -> None:
        self._cancel.set()

    def run(self, rig: Rig) -> None:
        """Blocking; call from a worker thread after begin()."""
        def progress(text, done, total):
            self._put(status="running", step=text, done=done, total=total)
        try:
            rep = tune(rig, progress, self._cancel.is_set)
            self._undo = (rep.pop("_orig"), rep.pop("_locked"))
            self._put(status="done", can_restore=rep["changed"], **rep)
            log.info("auto-tune: chose %s (was %s)", rep["chosen"], rep["previous"])
        except Cancelled:
            self._put(status="cancelled",
                      message="Stopped. The camera is back on its previous settings.")
        except TuneError as e:
            self._put(status="failed", message=str(e))
        except Exception as e:
            log.exception("auto-tune failed")
            self._put(status="failed", message=f"Auto-tune stopped unexpectedly: {e}")

    def restore(self, rig: Rig) -> dict:
        if self.running or not self._undo:
            return {"ok": False, "error": "There is nothing to restore."}
        orig, locked = self._undo
        ok = restore(rig, orig, locked)
        if ok:
            self._undo = None
            self._put(status="idle")
        return {"ok": ok, "error": None if ok else "The camera did not take every setting back."}


job = Job()
