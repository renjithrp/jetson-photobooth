"""Capture latency instrumentation.

One JSON line per photo in data/perf/captures.jsonl, timed with the monotonic clock
and keyed by a capture ID (`<session>_<shot>`). Every stage is an offset in
milliseconds from the moment the booth asked the camera for the photo
(`capture_request`, i.e. the end of the countdown).

How each stage is known (`kind` in the record):

  measured        timed in this process with time.monotonic()
  daemon          timed inside cameraDaemon with its own monotonic clock and reported
                  as offsets from when it received /capture; placed on this timeline
                  by anchoring that moment to when we sent the request (localhost
                  HTTP, so the anchor is good to about a millisecond)
  inferred        not timed itself; equal to another stage by construction
  client          a screen (TV or iPad) told us it had drawn the photo; the time is
                  when that message ARRIVED here, so it includes the network hop
  not_observable  the Sony SDK gives no event for it — never estimated

Stages that arrive after the record is written (thumbnail built on first request, a
screen reporting the photo is visible) are appended as small "late" lines and merged
back in by `load()`.

Report:  python -m backend.perf [captures.jsonl] [--last N] [--json]
"""
from __future__ import annotations

import glob
import json
import os
import shutil
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from . import config

VERSION = 1

# Every stage of a capture, in pipeline order, with how it is known. The numbers in
# the comments are the stage numbers of the latency audit brief.
STAGES: list[tuple[str, str]] = [
    ("capture_request",        "measured"),        # 1  booth asks the camera (origin, 0 ms)
    ("shutter_sent",           "daemon"),          # 2  S2 "down" handed to the SDK
    ("shutter_ack",            "daemon"),          # 3  that SDK call returned
    ("exposure_done",          "not_observable"),  # 4
    ("camera_processing_done", "not_observable"),  # 5
    ("transfer_started",       "not_observable"),  # 6
    ("first_bytes",            "not_observable"),  # 7
    ("transfer_done",          "daemon"),          # 8  SDK OnCompleteDownload
    ("stored",                 "measured"),        # 9  file is in the session folder
    ("gallery_available",      "inferred"),        # 15 = stored (the gallery lists the folder)
    ("preview_done",           "measured"),        #    screen-sized preview written
    ("thumbnail_done",         "measured"),        # 10 (late only if built on request)
    ("published",              "measured"),        #    review event sent to TV and iPad
    ("tv_displayed",           "client"),          # 11 (late)
    ("ipad_displayed",         "client"),          # 16 (late)
    ("face_detection_done",    "not_observable"),  # 12 InsightFace detects+embeds in one call
    ("faces_done",             "measured"),        # 13 (late: background) detect + embed done
    ("indexed",                "measured"),        # 14 (late: background) face index written
    ("camera_ready",           "daemon"),          # 17 daemon released the camera
]
KIND = dict(STAGES)
ORDER = [name for name, _ in STAGES]
LATE = ("thumbnail_done", "tv_displayed", "ipad_displayed", "faces_done", "indexed")
CLIENTS = {"tv": "tv_displayed", "ipad": "ipad_displayed"}

_lock = threading.Lock()
# capture_id -> {"origin": monotonic, "file": name, "session": id, "late": set()}
# for the most recent captures, so late stages can be placed on their timeline.
_recent: "OrderedDict[str, dict]" = OrderedDict()
_RECENT_MAX = 300


def log_path() -> Path:
    d = config.data_dir() / "perf"
    d.mkdir(parents=True, exist_ok=True)
    return d / "captures.jsonl"


def _append(obj: dict) -> None:
    try:
        with _lock, open(log_path(), "a") as f:
            f.write(json.dumps(obj, separators=(",", ":")) + "\n")
    except OSError as e:                      # never let logging break a capture
        print(f"[perf] cannot write log: {e}")


def _ms(seconds: float) -> float:
    return round(seconds * 1000.0, 1)


# ---- system snapshot ---------------------------------------------------------
def _cpu_times() -> tuple[int, int] | None:
    """(busy, total) jiffies from /proc/stat, or None off Linux."""
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()[1:]
        vals = [int(x) for x in parts]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals) - idle, sum(vals)
    except (OSError, ValueError, IndexError):
        return None


def _read_num(path: str) -> float | None:
    try:
        with open(path) as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return None


_GPU_LOAD_GLOBS = ("/sys/devices/platform/gpu.0/load",
                   "/sys/devices/platform/bus@0/*.gpu/load",
                   "/sys/devices/gpu.0/load",
                   "/sys/devices/platform/*.gpu/load")


def _gpu_percent() -> float | None:
    """Jetson GPU load (the sysfs node reports tenths of a percent). None when the
    node is absent — the value is then simply missing from the record."""
    for pat in _GPU_LOAD_GLOBS:
        for p in glob.glob(pat):
            v = _read_num(p)
            if v is not None:
                return round(v / 10.0, 1)
    return None


def _temperature_c() -> float | None:
    temps = []
    for z in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        v = _read_num(z)
        if v is not None and v > 0:
            temps.append(v / 1000.0)
    return round(max(temps), 1) if temps else None


def _memory() -> dict:
    out: dict = {}
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, rest = line.partition(":")
                info[k] = int(rest.split()[0])          # kB
        total, avail = info["MemTotal"], info["MemAvailable"]
        out["mem_used_pct"] = round(100.0 * (total - avail) / total, 1)
        out["mem_available_mb"] = round(avail / 1024.0)
        if info.get("SwapTotal"):
            out["swap_used_mb"] = round((info["SwapTotal"] - info["SwapFree"]) / 1024.0)
    except (OSError, KeyError, ValueError, IndexError):
        pass
    return out


def system_snapshot(cpu_before: tuple[int, int] | None = None) -> dict:
    """CPU (averaged since `cpu_before`), GPU, memory, storage and temperature.
    Anything this machine cannot report is left out rather than guessed."""
    out: dict = {}
    now = _cpu_times()
    if cpu_before and now and now[1] > cpu_before[1]:
        out["cpu_pct"] = round(100.0 * (now[0] - cpu_before[0]) / (now[1] - cpu_before[1]), 1)
    gpu = _gpu_percent()
    if gpu is not None:
        out["gpu_pct"] = gpu
    out.update(_memory())
    try:
        du = shutil.disk_usage(config.captures_dir())
        out["disk_used_pct"] = round(100.0 * du.used / du.total, 1)
        out["disk_free_gb"] = round(du.free / 1e9, 1)
    except OSError:
        pass
    t = _temperature_c()
    if t is not None:
        out["temp_c"] = t
    try:
        out["load_1m"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    return out


# ---- one photo ---------------------------------------------------------------
class ShotTrace:
    def __init__(self, capture_id: str, shot: int) -> None:
        self.capture_id = capture_id
        self.shot = shot
        self.t: dict[str, float] = {}          # stage -> monotonic seconds
        self.file: dict = {}
        self.daemon_raw: dict | None = None
        self.daemon_overhead_ms: float | None = None
        self.path: Path | None = None

    def mark(self, stage: str, at: float | None = None) -> None:
        self.t[stage] = time.monotonic() if at is None else at

    def daemon(self, timing: dict | None, sent_at: float, received_at: float) -> None:
        """Place the daemon's own timings (ms since it received /capture) on our
        timeline. An older daemon sends none: those stages stay empty."""
        if not isinstance(timing, dict):
            return
        self.daemon_raw = timing
        for stage, key in (("shutter_sent", "s2_down_ms"), ("shutter_ack", "s2_ack_ms"),
                           ("transfer_done", "download_ms"), ("camera_ready", "ready_ms")):
            v = timing.get(key)
            if isinstance(v, (int, float)) and v >= 0:
                self.t[stage] = sent_at + v / 1000.0
        ready = timing.get("ready_ms")
        if isinstance(ready, (int, float)):
            # what the HTTP round trip cost on top of the daemon's own work
            self.daemon_overhead_ms = _ms(received_at - sent_at) - round(float(ready), 1)

    def stored(self, path: Path) -> None:
        self.mark("stored")
        self.path = path
        info: dict = {"name": path.name, "format": path.suffix.lstrip(".").upper()}
        try:
            info["bytes"] = path.stat().st_size
            from PIL import Image
            with Image.open(path) as im:                 # header only — no decode
                info["width"], info["height"] = im.size
                info["format"] = im.format or info["format"]
        except Exception:
            pass
        self.file = info


class SessionTrace:
    """All the photos of one session, plus the stages they share."""

    def __init__(self, session: str, source: str) -> None:
        self.session = session
        self.source = source
        self.trigger = time.monotonic()
        self.wall = datetime.now().isoformat(timespec="milliseconds")
        self.shots: list[ShotTrace] = []
        self.shared: dict[str, float] = {}
        self.faces = None        # known only later, in the background (see extra)
        self._cpu0 = _cpu_times()
        self._done = False

    def shot(self, index: int) -> ShotTrace:
        tr = ShotTrace(f"{self.session}_{index:02d}", index)
        tr.mark("capture_request")
        self.shots.append(tr)
        return tr

    def adopt(self, paths: list, requested_at: float) -> None:
        """For cameras that are not timed per shot (mock, webcam, the one-shot
        helper): every photo shares the request time and is stored 'now'."""
        for i, p in enumerate(paths, 1):
            tr = ShotTrace(f"{self.session}_{i:02d}", i)
            tr.mark("capture_request", requested_at)
            tr.stored(Path(p))
            self.shots.append(tr)

    def mark(self, stage: str) -> None:
        self.shared[stage] = time.monotonic()

    @property
    def capture_id(self) -> str | None:
        return self.shots[0].capture_id if self.shots else None

    def _record(self, tr: ShotTrace, queue_depth: dict, system: dict,
                ok: bool, error: str | None) -> dict:
        origin = tr.t.get("capture_request", self.trigger)
        times = dict(self.shared)
        times.update(tr.t)
        if "stored" in times:
            times["gallery_available"] = times["stored"]
        stages = {name: (_ms(times[name] - origin) if name in times else None)
                  for name in ORDER}
        seen = [(n, stages[n]) for n in ORDER
                if stages[n] is not None and KIND[n] != "inferred"]
        seen.sort(key=lambda kv: kv[1])
        steps = {f"{a}->{b}": round(tb - ta, 1)
                 for (a, ta), (b, tb) in zip(seen, seen[1:]) if a != b}
        rec = {
            "v": VERSION, "capture_id": tr.capture_id, "session": self.session,
            "shot": tr.shot, "source": self.source, "wall": self.wall, "ok": ok,
            "countdown_ms": _ms(origin - self.trigger),
            "stages_ms": stages, "steps_ms": steps,
            "total_ms": stages.get("published"),
            "file": tr.file, "faces": self.faces,
            "queue_depth": queue_depth, "system": system,
        }
        if error:
            rec["error"] = error
        if tr.daemon_raw is not None:
            rec["daemon"] = tr.daemon_raw
            rec["daemon_http_overhead_ms"] = tr.daemon_overhead_ms
        size = tr.file.get("bytes")
        sent, done = stages.get("shutter_sent"), stages.get("transfer_done")
        if size and sent is not None and done is not None and done > sent:
            # The start of the transfer is not observable, so this is the file size
            # over the whole shutter->download window: a LOWER bound on link speed.
            rec["throughput_mb_s"] = round(size / 1e6 / ((done - sent) / 1000.0), 2)
        return rec

    def finish(self, queue_depth: dict | None = None, ok: bool = True,
               error: str | None = None) -> None:
        if self._done:
            return
        self._done = True
        system = system_snapshot(self._cpu0)
        qd = queue_depth or {}
        if not self.shots:                      # failed before any photo was requested
            if not ok:
                _append({"v": VERSION, "capture_id": f"{self.session}_00",
                         "session": self.session, "source": self.source,
                         "wall": self.wall, "ok": False, "error": error,
                         "stages_ms": {}, "system": system, "queue_depth": qd})
            return
        for tr in self.shots:
            rec = self._record(tr, qd, system, ok, error)
            with _lock:
                _recent[tr.capture_id] = {
                    "origin": tr.t.get("capture_request", self.trigger),
                    "file": tr.file.get("name"), "session": self.session,
                    # stages already timed in the record cannot be reported again
                    "late": {n for n in LATE if n in tr.t or n in self.shared}}
                while len(_recent) > _RECENT_MAX:
                    _recent.popitem(last=False)
            _append(rec)


# ---- late stages -------------------------------------------------------------
def late(capture_id: str, stage: str, extra: dict | None = None) -> bool:
    """Record a stage that happened after the capture's line was written. Only the
    first report of a stage per capture counts. False when the capture is unknown."""
    if stage not in LATE:
        return False
    now = time.monotonic()
    with _lock:
        ent = _recent.get(capture_id)
        if ent is None or stage in ent["late"]:
            return False
        ent["late"].add(stage)
        origin = ent["origin"]
    line = {"v": VERSION, "capture_id": capture_id, "late": {stage: _ms(now - origin)}}
    if extra:
        line["extra"] = {stage: extra}
    _append(line)
    return True


def displayed(capture_id: str, client: str, client_ms: float | None = None) -> bool:
    """A screen reports it has drawn the photo. `client_ms` is the screen's own
    measure of event-received -> image-drawn, kept alongside for comparison."""
    stage = CLIENTS.get(client)
    if stage is None:
        return False
    extra = {"client_ms": round(float(client_ms), 1)} if isinstance(
        client_ms, (int, float)) and 0 <= client_ms < 600_000 else None
    return late(capture_id, stage, extra)


def thumbnail_built(url_path: str, build_ms: float) -> None:
    """Called when a gallery thumbnail is generated: /captures/<session>/<file>."""
    parts = url_path.strip("/").split("/")
    if len(parts) < 3:
        return
    session, name = parts[-2], parts[-1]
    with _lock:
        cid = next((c for c, e in _recent.items()
                    if e["session"] == session and e["file"] == name), None)
    if cid:
        late(cid, "thumbnail_done", {"build_ms": round(build_ms, 1)})


# ---- reading the log back ----------------------------------------------------
def load(path: Path | None = None, last: int | None = None) -> list[dict]:
    """Capture records with their late stages merged in, oldest first."""
    p = Path(path) if path else log_path()
    recs: "OrderedDict[str, dict]" = OrderedDict()
    pending: dict[str, list[dict]] = {}
    try:
        lines = p.read_text().splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue                                  # a torn last line after power loss
        cid = o.get("capture_id")
        if not cid:
            continue
        if "late" in o:
            pending.setdefault(cid, []).append(o)
        else:
            recs[cid] = o
    for cid, lates in pending.items():
        rec = recs.get(cid)
        if rec is None:
            continue
        for o in lates:
            rec.setdefault("stages_ms", {}).update(o["late"])
            if o.get("extra"):
                rec.setdefault("extra", {}).update(o["extra"])
    out = list(recs.values())
    return out[-last:] if last else out


def percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (p in 0..100) of a non-empty list."""
    v = sorted(values)
    if len(v) == 1:
        return v[0]
    k = (len(v) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def stats(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"n": len(values), "min": round(min(values), 1),
            "avg": round(sum(values) / len(values), 1),
            "p50": round(percentile(values, 50), 1),
            "p95": round(percentile(values, 95), 1),
            "p99": round(percentile(values, 99), 1),
            "max": round(max(values), 1)}


def _nums(records: list[dict], getter) -> list[float]:
    out = []
    for r in records:
        try:
            v = getter(r)
        except (KeyError, TypeError):
            v = None
        if isinstance(v, (int, float)):
            out.append(float(v))
    return out


def summarise(records: list[dict]) -> dict:
    """P50/P95/P99/min/max/avg for every stage, step and system figure."""
    good = [r for r in records if r.get("ok", True) and r.get("stages_ms")]
    failed = [r for r in records if not r.get("ok", True)]
    stages = {}
    for name in ORDER:
        if name == "capture_request":
            continue
        s = stats(_nums(good, lambda r, n=name: r["stages_ms"].get(n)))
        stages[name] = {"kind": KIND[name], "ms": s}
    step_names: list[str] = []
    for r in good:
        for k in r.get("steps_ms", {}):
            if k not in step_names:
                step_names.append(k)
    steps = {k: stats(_nums(good, lambda r, k=k: r.get("steps_ms", {}).get(k)))
             for k in step_names}
    system = {}
    for key in ("cpu_pct", "gpu_pct", "mem_used_pct", "swap_used_mb", "disk_used_pct",
                "temp_c", "load_1m"):
        s = stats(_nums(records, lambda r, k=key: r.get("system", {}).get(k)))
        if s:
            system[key] = s
    extras = {
        "countdown_ms": stats(_nums(good, lambda r: r.get("countdown_ms"))),
        "file_mb": stats([b / 1e6 for b in _nums(good, lambda r: r["file"].get("bytes"))]),
        "throughput_mb_s": stats(_nums(good, lambda r: r.get("throughput_mb_s"))),
        "thumbnail_build_ms": stats(_nums(
            good, lambda r: r["extra"]["thumbnail_done"]["build_ms"])),
        "sync_queue": stats(_nums(records, lambda r: r["queue_depth"].get("sync_pending"))),
    }
    sizes: dict[str, int] = {}
    for r in good:
        f = r.get("file") or {}
        if f.get("width"):
            key = f"{f['width']}x{f['height']} {f.get('format', '')}".strip()
            sizes[key] = sizes.get(key, 0) + 1
    return {"captures": len(good), "failed": len(failed),
            "first": records[0].get("wall") if records else None,
            "last": records[-1].get("wall") if records else None,
            "images": sizes, "stages": stages, "steps": steps,
            "system": system, "extras": {k: v for k, v in extras.items() if v}}


def format_report(summary: dict) -> str:
    cols = ("n", "min", "avg", "p50", "p95", "p99", "max")

    def row(label: str, s: dict | None, note: str = "") -> str:
        if not s:
            return f"  {label:<34}" + f"{'-':>7}" * len(cols) + (f"   {note}" if note else "")
        fine = abs(s["max"]) < 100                 # small figures keep one decimal
        return (f"  {label:<34}" + "".join(
            f"{s[c]:>7g}" if c == "n" else (f"{s[c]:>7.1f}" if fine else f"{s[c]:>7.0f}")
            for c in cols) + (f"   {note}" if note else ""))

    head = f"  {'':<34}" + "".join(f"{c:>7}" for c in cols)
    out = [f"Captures: {summary['captures']} ok, {summary['failed']} failed"
           f"   ({summary.get('first')} .. {summary.get('last')})"]
    if summary.get("images"):
        out.append("Images:   " + ", ".join(f"{k} x{n}" for k, n in summary["images"].items()))
    out += ["", "Stage, ms after the capture request", head]
    for name, st in summary["stages"].items():
        out.append(row(name, st["ms"], st["kind"]))
    out += ["", "Step, ms between consecutive observed stages", head]
    for name, s in summary["steps"].items():
        out.append(row(name, s))
    if summary["extras"]:
        out += ["", "Other", head]
        for name, s in summary["extras"].items():
            out.append(row(name, s))
    if summary["system"]:
        out += ["", "System at the end of each capture", head]
        for name, s in summary["system"].items():
            out.append(row(name, s))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Capture latency report")
    ap.add_argument("log", nargs="?", help="captures.jsonl (default: the booth's own)")
    ap.add_argument("--last", type=int, help="only the most recent N captures")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    a = ap.parse_args(argv)
    records = load(Path(a.log) if a.log else None, a.last)
    if not records:
        print("no captures recorded yet")
        return 1
    summary = summarise(records)
    print(json.dumps(summary, indent=2) if a.json else format_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
