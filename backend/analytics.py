"""Booth statistics for the admin console's Stats tab.

Two sources, both plain append-only files on the booth:

- data/perf/captures.jsonl     one line per photo (see backend/perf.py)
- data/analytics/events.jsonl  one line per guest action, written here

Guest actions are counted, never identified: a line holds the time, the kind of
action and how many photos it involved — no IP address, phone number, email
address or face. Recording one is a single small append; nothing runs in the
background, and the summary is only computed when the admin page asks for it.
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import config, perf

# kind -> label shown in the admin console (also the display order)
KINDS: dict[str, str] = {
    "qr_view":   "Share page opened (QR scan)",
    "find":      "Find-my-photos searches",
    "download":  "Downloads",
    "ipad_code": "Download codes shown on the iPad",
    "drive":     "Saved to Google Drive",
    "email":     "Sent by email",
    "whatsapp":  "WhatsApp sign-ups",
    "links":     "Share links created",
}

_lock = threading.Lock()


def events_path() -> Path:
    d = config.data_dir() / "analytics"
    d.mkdir(parents=True, exist_ok=True)
    return d / "events.jsonl"


def record(kind: str, photos: int = 0, ok: bool | None = None) -> None:
    """Count one guest action. Never raises: statistics must not break sharing."""
    if kind not in KINDS:
        return
    line: dict = {"t": round(time.time(), 1), "kind": kind}
    if photos:
        line["photos"] = int(photos)
    if ok is not None:
        line["ok"] = bool(ok)
    try:
        with _lock, open(events_path(), "a") as f:
            f.write(json.dumps(line, separators=(",", ":")) + "\n")
    except OSError as e:
        print(f"[analytics] cannot write: {e}")


def load_events(path: Path | None = None) -> list[dict]:
    try:
        lines = (Path(path) if path else events_path()).read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if isinstance(o.get("t"), (int, float)) and o.get("kind") in KINDS:
            out.append(o)
    return out


# ---- sessions on disk ---------------------------------------------------------
def gallery_sessions(root: Path | None = None) -> list[dict]:
    """Every session folder that still has photos: when it was taken and how many.
    Read from the folder names, so events from before the latency log count too."""
    root = root or config.captures_dir()
    out = []
    try:
        dirs = [d for d in root.iterdir() if d.is_dir() and d.name.startswith("session_")]
    except OSError:
        return out
    for d in dirs:
        try:
            when = datetime.strptime(d.name[len("session_"):], "%Y%m%d_%H%M%S")
            n = sum(1 for p in d.iterdir()
                    if p.suffix.lower() in (".jpg", ".jpeg", ".png") and p.name != "qr.png")
        except (ValueError, OSError):
            continue
        if n:
            out.append({"session": d.name, "when": when, "photos": n})
    out.sort(key=lambda s: s["when"])
    return out


def _rec_time(r: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(r["wall"])
    except (KeyError, ValueError, TypeError):
        return None


def _diff(r: dict, a: str, b: str) -> float | None:
    sm = r.get("stages_ms") or {}
    x, y = sm.get(a), sm.get(b)
    if isinstance(x, (int, float)) and isinstance(y, (int, float)) and y >= x:
        return y - x
    return None


def _brief(values: list) -> dict | None:
    vals = [v for v in values if isinstance(v, (int, float))]
    s = perf.stats(vals)
    return {"n": s["n"], "p50": s["p50"], "p95": s["p95"], "max": s["max"]} if s else None


def summarise(day: str, sessions: list[dict], records: list[dict],
              events: list[dict]) -> dict:
    """Everything the Stats tab shows for one day ("YYYY-MM-DD") or for "all".
    Pure: takes the three data sets, so it can be tested without a booth."""
    rec_times = [(r, _rec_time(r)) for r in records]
    rec_times = [(r, t) for r, t in rec_times if t is not None]
    ev_times = [(e, datetime.fromtimestamp(e["t"])) for e in events]

    days = sorted({s["when"].strftime("%Y-%m-%d") for s in sessions}
                  | {t.strftime("%Y-%m-%d") for _, t in rec_times}
                  | {t.strftime("%Y-%m-%d") for _, t in ev_times}, reverse=True)
    if day != "all" and day not in days:
        day = days[0] if days else "all"
    whole = day == "all"

    def keep(t: datetime) -> bool:
        return whole or t.strftime("%Y-%m-%d") == day

    def bucket(t: datetime) -> str:              # per day for "all", per hour for a day
        return t.strftime("%Y-%m-%d") if whole else t.strftime("%H")

    sess = [s for s in sessions if keep(s["when"])]
    recs = [r for r, t in rec_times if keep(t)]
    rec_t = {id(r): t for r, t in rec_times}
    evs = [(e, t) for e, t in ev_times if keep(t)]
    good = [r for r in recs if r.get("ok", True) and r.get("stages_ms")]
    failed = [r for r in recs if not r.get("ok", True)]

    # ---- photos ----
    per: dict[str, dict] = {}
    for s in sess:
        b = per.setdefault(bucket(s["when"]), {"photos": 0, "failed": 0})
        b["photos"] += s["photos"]
    for r in failed:
        per.setdefault(bucket(rec_t[id(r)]), {"photos": 0, "failed": 0})["failed"] += 1
    if not whole and per:                         # fill quiet hours so the axis is honest
        hours = [int(k) for k in per]
        for h in range(min(hours), max(hours) + 1):
            per.setdefault(f"{h:02d}", {"photos": 0, "failed": 0})
    timeline = [{"bucket": k, **per[k]} for k in sorted(per)]
    times = [s["when"] for s in sess]
    gaps = [(b - a).total_seconds() for a, b in zip(times, times[1:])
            if (b - a).total_seconds() < 1800]    # a half-hour lull is a break, not a gap
    busiest = max(timeline, key=lambda b: b["photos"]) if timeline else None
    photos = {
        "sessions": len(sess),
        "photos": sum(s["photos"] for s in sess),
        "failed": len(failed),
        "first": times[0].isoformat(timespec="minutes") if times else None,
        "last": times[-1].isoformat(timespec="minutes") if times else None,
        "median_gap_s": round(perf.percentile(gaps, 50)) if gaps else None,
        "busiest": busiest if busiest and busiest["photos"] else None,
        "by": "day" if whole else "hour",
        "timeline": timeline,
        "sources": dict(Counter(r.get("source") or "unknown" for r in recs)),
    }

    # ---- speed ----
    def camera(r):                                # shutter command -> photo stored
        return _diff(r, "shutter_sent", "stored") or (r.get("stages_ms") or {}).get("stored")

    stage_rows = [
        ("camera", "Shutter to photo on the booth", [camera(r) for r in good]),
        ("screens", "Shutter to screens notified",
         [(r.get("stages_ms") or {}).get("published") for r in good]),
        ("tv", "Shutter to photo on the TV",
         [(r.get("stages_ms") or {}).get("tv_displayed") for r in good]),
        ("ipad", "Shutter to photo on the iPad",
         [(r.get("stages_ms") or {}).get("ipad_displayed") for r in good]),
        ("faces", "Photo stored to faces grouped", [_diff(r, "stored", "indexed") for r in good]),
    ]
    stages = [{"key": k, "label": lbl, "ms": _brief(v)} for k, lbl, v in stage_rows]
    parts = [
        ("camera", "Camera", [camera(r) for r in good]),
        ("prepare", "Preview and thumbnail", [_diff(r, "stored", "published") for r in good]),
        ("tv", "TV drawing it", [_diff(r, "published", "tv_displayed") for r in good]),
    ]
    breakdown = []
    for k, lbl, v in parts:
        b = _brief(v)
        if b:
            breakdown.append({"key": k, "label": lbl, "ms": b["p50"]})
    series = []
    for r in good[-400:]:                         # plenty for one event; keeps the page light
        sm = r.get("stages_ms") or {}
        end = sm.get("tv_displayed") or sm.get("published")
        if isinstance(end, (int, float)):
            series.append({"t": rec_t[id(r)].strftime("%m-%d %H:%M:%S" if whole else "%H:%M:%S"),
                           "ms": round(end), "camera": round(camera(r) or 0),
                           "on_tv": sm.get("tv_displayed") is not None})
    sizes = Counter()
    for r in good:
        f = r.get("file") or {}
        if f.get("width"):
            sizes[f"{f['width']}×{f['height']}"] += 1
    mb = [((r.get("file") or {}).get("bytes") or 0) / 1e6 for r in good
          if (r.get("file") or {}).get("bytes")]
    speed = {
        "captures": len(good),
        "stages": stages,
        "breakdown": breakdown,
        "series": series,
        "target_ms": 2000,
        "resolution": sizes.most_common(1)[0][0] if sizes else None,
        "file_mb": round(sum(mb) / len(mb), 1) if mb else None,
        "system": {k: _brief([(r.get("system") or {}).get(k) for r in recs])
                   for k in ("cpu_pct", "gpu_pct", "mem_used_pct", "temp_c")},
    }

    # ---- guests ----
    counts: Counter = Counter()
    photo_counts: Counter = Counter()
    gper: Counter = Counter()
    for e, t in evs:
        counts[e["kind"]] += 1
        photo_counts[e["kind"]] += int(e.get("photos") or 0)
        gper[bucket(t)] += 1
    finds = [e for e, _ in evs if e["kind"] == "find"]
    guests = {
        "total": sum(counts.values()),
        "kinds": [{"key": k, "label": lbl, "count": counts.get(k, 0),
                   "photos": photo_counts.get(k, 0)} for k, lbl in KINDS.items()],
        "timeline": [{"bucket": k, "actions": gper[k]} for k in sorted(gper)],
        "by": "day" if whole else "hour",
        "find": {"searches": len(finds),
                 "matched": sum(1 for e in finds if e.get("ok"))},
        "since": (min(t for _, t in ev_times).isoformat(timespec="minutes")
                  if ev_times else None),
    }
    return {"day": day, "days": days, "photos": photos, "speed": speed, "guests": guests}


def stats(day: str = "") -> dict:
    """Blocking: read the logs and the gallery and summarise them."""
    return summarise(day or "", gallery_sessions(), perf.load(), load_events())


# ---- live health ---------------------------------------------------------------
_cpu_prev: tuple[int, int] | None = None


def camera_usb() -> dict | None:
    """The Sony camera's USB link as the kernel sees it (None when not on USB)."""
    import glob
    for vend in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            base = Path(vend).parent
            if Path(vend).read_text().strip().lower() != "054c":
                continue
            mbps = int(float((base / "speed").read_text().strip()))
            return {"mbps": mbps, "product": (base / "product").read_text().strip(),
                    "usb3": mbps >= 5000}
        except (OSError, ValueError):
            continue
    return None


def health() -> dict:
    """CPU (averaged since the previous call), GPU, memory, disk, temperature and
    the camera's USB link — read on demand, only while the Stats tab is open."""
    global _cpu_prev
    prev, _cpu_prev = _cpu_prev, perf._cpu_times()
    out = perf.system_snapshot(prev)
    out["camera_usb"] = camera_usb()
    return out
