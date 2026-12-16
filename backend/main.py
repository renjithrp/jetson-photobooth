"""FastAPI application: serves the kiosk + admin UIs and the booth API."""
from __future__ import annotations

import asyncio
import base64
import copy
import functools
import io
import json
import logging
from contextlib import asynccontextmanager
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import datetime
import secrets
import time
import urllib.parse
import urllib.request
import pathlib
from pathlib import Path

import qrcode

from fastapi import (Depends, FastAPI, File, HTTPException, Query, Request, Response,
                     UploadFile, WebSocket, WebSocketDisconnect)
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import (analytics, autotune, exposure, auth, config, consent, face_index, faces, gestures, liveview, perf, printing,
               share, uploaders, wifi)
from .sync import worker as sync_worker
from .auth import require_auth
from .faces import make_face_engine
from .camera import make_camera
from .capture_service import CaptureService
from .events import bus
from .sony_hub import hub
from .triggers import TriggerManager
from .watchdog import CameraWatchdog

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("booth")

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
PORT = int(os.environ.get("BOOTH_PORT", "8000"))
SCHEME = os.environ.get("BOOTH_SCHEME", "http")   # set to "https" when TLS is enabled


def get_lan_ip() -> str:
    """Best-effort primary LAN IP (no traffic actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def base_url() -> str:
    return f"{SCHEME}://{get_lan_ip()}:{PORT}"


def guest_base_url() -> str:
    """Guest-facing base URL — the hotspot URL (share.base_url) if set, else the LAN IP."""
    return (config.load().share.base_url or base_url()).rstrip("/")


@functools.lru_cache(maxsize=32)
def _qr_data_uri(text: str) -> str:
    """Render `text` as a QR PNG and return it as a data: URI (for inline <img>).
    Cached — the kiosk polls /api/wifi/info every 30s and the QR text rarely changes."""
    buf = io.BytesIO()
    qrcode.make(text).save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@asynccontextmanager
async def lifespan(app: FastAPI):
    loop = asyncio.get_running_loop()
    bus.bind_loop(loop)
    service.bind_loop(loop)
    app.mount("/captures", StaticFiles(directory=str(config.captures_dir())), name="captures")
    s = config.load()
    # Load numpy + OpenCV once here, in the main thread, BEFORE any worker thread
    # spawns. numpy 2.x raises "cannot load module more than once per process" if its
    # C extension is first imported concurrently from two threads (the faces warmup
    # thread vs. a capture's executor thread), which intermittently broke face grouping
    # until a restart. Eager main-thread import makes every later import a cached no-op.
    try:
        import numpy  # noqa: F401
        import cv2     # noqa: F401
    except Exception as e:
        log.warning("eager numpy/cv2 preload skipped: %s", e)
    sony = s.preview.source == "sony_http"
    if sony:
        hub.configure(s, service.trigger_threadsafe)   # single camera consumer + gesture
        hub.start()
    triggers.start(s, skip_gesture=sony)               # hub handles gesture for Sony
    watchdog.start()                                   # self-heals a wedged camera daemon
    sync_worker.start()                                # background uploads (offline-safe queue)
    if s.faces.enabled:                                # load the face model off the boot path
        threading.Thread(target=faces.warmup, args=(s,), daemon=True).start()
    if s.ai.enabled:                                   # pre-load/fetch the segmentation model
        from . import ai_effects
        threading.Thread(target=ai_effects.warmup, args=(s,), daemon=True).start()
    if s.gaze.enabled:                                 # pre-load the gaze detector (measure scaffold)
        from . import gaze_effects
        threading.Thread(target=gaze_effects.warmup, args=(s,), daemon=True).start()
    log.info("ready at %s (admin: %s/admin)", base_url(), base_url())
    yield
    watchdog.stop()
    triggers.stop()
    hub.stop()
    sync_worker.stop()


app = FastAPI(title="PhotoBooth Pro", version="1.0.0", lifespan=lifespan)
app.mount("/assets", StaticFiles(directory=str(FRONTEND / "assets")), name="assets")
service = CaptureService(base_url)
triggers = TriggerManager(on_trigger=service.trigger_threadsafe,
                          on_print=service.print_last_threadsafe,
                          on_cancel=service.cancel_threadsafe)
watchdog = CameraWatchdog(hub, config, lambda: service.busy)


# ---- UI pages -------------------------------------------------------------
_NO_CACHE = {"Cache-Control": "no-store, max-age=0"}


@app.get("/", response_class=HTMLResponse)
async def kiosk() -> FileResponse:
    return FileResponse(FRONTEND / "kiosk" / "index.html", headers=_NO_CACHE)


@app.get("/admin", response_class=HTMLResponse)
async def admin() -> FileResponse:
    return FileResponse(FRONTEND / "admin" / "index.html", headers=_NO_CACHE)


@app.get("/control", response_class=HTMLResponse)
async def control() -> FileResponse:
    return FileResponse(FRONTEND / "control" / "index.html", headers=_NO_CACHE)


@app.get("/booth", response_class=HTMLResponse)
async def booth() -> HTMLResponse:
    """Public guest page: find-your-photos by selfie + download (offline/hotspot mode).
    Renders the ready-to-download banner server-side when a download is pending."""
    return HTMLResponse(render_guest_page(_pending_view()), headers=_NO_CACHE)


# MAC -> when this process first saw it associated. DHCP leases were tried first
# and are the wrong source: they outlive the connection (4 leases on file while 1
# device was actually associated), and a returning phone reuses its old lease, so a
# guest who had ever joined before never looked "new". Association state is live.
_station_seen: dict[str, float] = {}
_stations_bootstrapped = False
IW = "/usr/sbin/iw"


def _ap_interface() -> str | None:
    """The wireless interface running in AP mode, whatever it's named."""
    try:
        out = subprocess.run([IW, "dev"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return None
    iface = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Interface "):
            iface = line.split()[1]
        elif line.startswith("type ") and line.split()[1] == "AP" and iface:
            return iface
    return None


def _associated_macs(iface: str) -> list[str]:
    try:
        out = subprocess.run([IW, "dev", iface, "station", "dump"],
                             capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return []
    return [ln.split()[1] for ln in out.splitlines() if ln.startswith("Station ")]


def _mac_for_ip(ip: str) -> str | None:
    """Live IP -> MAC from the kernel's ARP table.

    Reads /proc/net/arp, not the DHCP lease file: NetworkManager recreates the
    lease file when the AP restarts, and it was found EMPTY while two devices were
    associated — a lookup there silently returned nothing every time. The caller
    has just made a request, so it is always in the ARP table.
    """
    try:
        rows = pathlib.Path("/proc/net/arp").read_text().splitlines()[1:]
    except OSError:
        return None
    for row in rows:
        f = row.split()
        if len(f) >= 4 and f[0] == ip and f[3] != "00:00:00:00:00:00":
            return f[3]
    return None


@app.get("/api/hotspot/guests")
async def hotspot_guests(request: Request) -> dict:
    """Phones currently associated to the guest hotspot, and how long each has been.

    With no captive sheet, a guest scanning the Wi-Fi QR gets no confirmation at
    all, so the booth confirms it instead — the kiosk shows a banner and the iPad
    advances its QR steps when a phone joins.

    `seconds` is measured from when THIS process first saw the device, so it's
    "recently joined" rather than true association age (the dongle's driver reports
    no connected-time). Devices present at startup are backdated so a backend
    restart doesn't read as everyone joining at once.
    """
    global _stations_bootstrapped
    import hashlib
    iface = _ap_interface()
    macs = _associated_macs(iface) if iface else []
    # Never report the caller to itself. The booth iPad is ON the hotspot and
    # re-associates whenever the app launches, so it looked exactly like a guest
    # arriving and made the iPad skip its own "join the Wi-Fi" step instantly.
    if request.client:
        me = _mac_for_ip(request.client.host)
        if me:
            macs = [m for m in macs if m != me]
    now = time.monotonic()
    if not _stations_bootstrapped:
        for m in macs:
            _station_seen.setdefault(m, now - 86400)     # already here = not a new join
        _stations_bootstrapped = True
    for m in macs:
        _station_seen.setdefault(m, now)
    for gone in set(_station_seen) - set(macs):          # left: forget, so a rejoin counts
        _station_seen.pop(gone, None)
    devices = [{"id": hashlib.sha1(m.encode()).hexdigest()[:10],
                "seconds": int(now - _station_seen[m])} for m in macs]
    return {"count": len(devices),
            "devices": sorted(devices, key=lambda d: d["seconds"])}


@app.get("/api/wifi/info")
async def wifi_info() -> dict:
    """Guest hotspot details + scannable QR codes for the kiosk/guest pages.

    `join_qr` is a standard Wi-Fi QR (most phones offer one-tap join on scan);
    `find_qr`/`find_url` point at the guest find-your-photos page.
    """
    hp = wifi.hotspot_status()
    find_url = f"{guest_base_url()}/booth"
    out = {**hp, "find_url": find_url, "find_qr": _qr_data_uri(find_url)}
    if hp.get("active") and hp.get("ssid"):
        # WIFI: URI scheme — T=auth type, S=ssid, P=passphrase, H=hidden. WPA2-PSK uses "WPA".
        # H:true is REQUIRED for hidden SSIDs or the phone won't probe/join from the QR.
        h = "H:true;" if hp.get("hidden") else ""
        join = f"WIFI:T:WPA;S:{hp['ssid']};P:{hp.get('password', '')};{h};"
        out["join_qr"] = _qr_data_uri(join)
    return out


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    """Browsers request this by convention even though every page also carries an
    explicit <link rel="icon">."""
    return FileResponse(FRONTEND / "assets" / "favicon.ico",
                        headers={"Cache-Control": "public, max-age=86400"})


# ---- session-path safety --------------------------------------------------
def _session_dir(session: str) -> Path:
    """Resolve a capture-session folder name to a path INSIDE the captures dir.

    Replaces three copies of an ad-hoc ``.replace("/","").replace("..","")``
    sanitizer that was both traversal-fragile and — for ``delete_session`` —
    dangerous: inputs like ``"..."`` collapsed to ``"."`` and resolved to the
    captures ROOT, so an rmtree there wiped the whole event. Resolve the real
    path and require it to be a DIRECT child of the captures dir (never the root
    itself, never an ancestor), raising 400 otherwise."""
    root = config.captures_dir().resolve()
    d = (root / session).resolve()
    if d == root or d.parent != root:
        raise HTTPException(400, "invalid session")
    return d


# ---- auth -----------------------------------------------------------------
def _mask_secrets(data: dict) -> dict:
    """Never expose the admin PIN or stored passwords over the API."""
    d = copy.deepcopy(data)
    try:
        d["general"]["admin_pin"] = ""
    except Exception:
        pass
    try:
        d["storage"]["ftp"]["password"] = ""
    except Exception:
        pass
    for path in (["storage", "gdrive", "client_secret"], ["storage", "gdrive", "token"],
                 ["storage", "s3", "secret_access_key"], ["share", "email", "smtp_password"]):
        try:
            node = d
            for k in path[:-1]:
                node = node[k]
            node[path[-1]] = ""
        except Exception:
            pass
    try:
        d["network"]["hotspot_password"] = ""
    except Exception:
        pass
    return d


def _strip_blank_secret(partial: dict, path: list[str]) -> None:
    """Drop a secret from an incoming update if blank (UI sends '' = keep current)."""
    d = partial
    for k in path[:-1]:
        if not isinstance(d, dict) or k not in d:
            return
        d = d[k]
    if isinstance(d, dict) and d.get(path[-1], None) in ("", None):
        d.pop(path[-1], None)


# Brute-force guard for the admin PIN. The captive proxy no longer exposes
# /api/login to the hotspot, but this is defense-in-depth for anyone on the
# management LAN: after too many failures from one IP we lock that IP out for a
# growing window, so a 4-digit PIN can't be exhausted by scripting.
_login_fails: dict[str, list] = {}      # ip -> [fail_count, locked_until_ts]
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK_S = 60


@app.post("/api/login")
async def login(body: dict, request: Request, response: Response) -> dict:
    ip = request.client.host if request.client else "?"
    now = time.time()
    rec = _login_fails.get(ip)
    if rec and rec[1] > now:
        raise HTTPException(429, f"too many attempts — wait {int(rec[1] - now)}s")
    if not auth.check_pin(str(body.get("pin", ""))):
        # count the failure and, past the threshold, lock this IP out for a window
        # that doubles each further failure (60s, 120s, 240s, …, capped at 1h).
        n = (rec[0] if rec else 0) + 1
        lock = now + min(_LOGIN_LOCK_S * 2 ** max(0, n - _LOGIN_MAX_FAILS), 3600) \
            if n >= _LOGIN_MAX_FAILS else 0
        _login_fails[ip] = [n, lock]
        if len(_login_fails) > 1000:      # bound the map on a long-running booth
            _login_fails.clear()
        await asyncio.sleep(0.5)          # blunt rapid online guessing
        raise HTTPException(401, "invalid PIN")
    _login_fails.pop(ip, None)            # clear on success
    response.set_cookie(auth.COOKIE_NAME, auth.make_token(), httponly=True,
                        samesite="lax", max_age=auth.TOKEN_TTL_DAYS * 86400)
    log.info("admin login")
    return {"ok": True}


@app.post("/api/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(auth.COOKIE_NAME)
    return {"ok": True}


@app.get("/api/auth/check")
async def auth_check(_: None = Depends(require_auth)) -> dict:
    return {"ok": True}


@app.get("/s/{session}", response_class=HTMLResponse)
async def share_page(session: str) -> HTMLResponse:
    sess = _session_dir(session)
    safe = sess.name
    if not sess.is_dir():
        raise HTTPException(404, "session not found")
    analytics.record("qr_view")
    imgs = sorted(p.name for p in sess.iterdir()
                  if p.suffix.lower() in (".jpg", ".jpeg", ".png") and p.name != "qr.png")
    items = "".join(
        f'<a href="/captures/{safe}/{n}" download><img src="/thumbs/{safe}/{n}" loading="lazy"></a>'
        for n in imgs)
    zip_qs = "&".join("p=" + urllib.parse.quote(f"/captures/{safe}/{n}") for n in imgs)
    html = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Your Photos</title>
<style>body{{font-family:system-ui;background:#111;color:#eee;text-align:center;margin:0;padding:16px}}
img{{max-width:100%;border-radius:12px;margin:8px 0;box-shadow:0 6px 24px #0008}}
h1{{font-weight:600}} a{{display:block}}
.dl{{display:inline-block;background:#0d9488;color:#fff;text-decoration:none;font-weight:600;
padding:12px 22px;border-radius:12px;margin:6px 0 14px}}</style>
<h1>Your Photos</h1>
<a class="dl" href="/api/download?{zip_qs}">Download all ({len(imgs)})</a>
<p>Or tap an image to download it alone.</p>{items}"""
    return HTMLResponse(html)


# ---- system / settings ----------------------------------------------------
@app.get("/api/system/info")
async def system_info() -> dict:
    s = config.load()
    cam = make_camera(s)
    # For the Sony live-view (its own MJPEG server) the kiosk connects DIRECTLY to
    # avoid proxying a long-lived stream through the backend (which leaks connections
    # and exhausts the CrSDK server's thread pool). Mock/webcam are generated in the
    # backend, so those still go through /api/preview/stream.
    # All preview now flows through the backend (the Sony hub buffers frames),
    # so it's same-origin and there's no cross-origin / leak problem.
    du = shutil.disk_usage(str(config.captures_dir()))
    daemon = hub.connected if s.preview.source == "sony_http" else None
    return {
        "version": app.version,
        "hostname": socket.gethostname(),
        "ip": get_lan_ip(),
        "port": PORT,
        "admin_url": f"{base_url()}/admin",
        "busy": service.busy,
        "camera": cam.status(),
        "trigger_mode": s.trigger.mode,
        "require_face": s.trigger.require_face,
        "face_zone": dict(zip(("x", "y", "w", "h"), gestures.region_box(s.trigger))),
        "preview_url": "/api/preview/stream",
        "preview_enabled": s.preview.enabled,
        "gdrive_connected": bool(s.storage.gdrive.token),
        "daemon_connected": daemon,
        "camera_stream": hub.health() if s.preview.source == "sony_http" else None,
        "watchdog_restarts": watchdog.restarts,
        "disk": {
            "free_gb": round(du.free / 1e9, 1),
            "total_gb": round(du.total / 1e9, 1),
            "used_pct": round(100 * du.used / du.total),
        },
    }


@app.get("/api/settings")
async def get_settings() -> dict:
    return _mask_secrets(config.load().model_dump())


@app.put("/api/settings")
async def put_settings(partial: dict, _: None = Depends(require_auth)) -> dict:
    # blank secrets mean "keep current" (the UI never receives the real values)
    _strip_blank_secret(partial, ["general", "admin_pin"])
    _strip_blank_secret(partial, ["storage", "ftp", "password"])
    _strip_blank_secret(partial, ["storage", "gdrive", "client_secret"])
    _strip_blank_secret(partial, ["storage", "gdrive", "token"])
    _strip_blank_secret(partial, ["storage", "s3", "secret_access_key"])
    _strip_blank_secret(partial, ["share", "email", "smtp_password"])
    _strip_blank_secret(partial, ["network", "hotspot_password"])
    old = config.load()
    try:
        s = config.update(partial)
    except Exception as e:
        raise HTTPException(400, f"invalid settings: {e}")
    # only re-init camera/preview/triggers when those actually changed (no preview blip)
    if old.preview != s.preview or old.trigger != s.trigger or old.camera != s.camera:
        sony = s.preview.source == "sony_http"
        if sony:
            hub.restart(s, service.trigger_threadsafe)
        else:
            hub.stop()
        triggers.restart(s, skip_gesture=sony)
        log.info("camera/trigger settings changed -> reinitialised")
    # nudge live UIs (kiosk) to re-read settings NOW instead of on their 30s poll —
    # overlay/stats/tune-mode toggles and text changes apply the moment admin saves
    bus.publish({"type": "settings"})
    return _mask_secrets(s.model_dump())


# ---- capture / preview ----------------------------------------------------
_bg_tasks: set[asyncio.Task] = set()   # strong refs so the loop can't GC-cancel these


@app.post("/api/capture")
async def manual_capture() -> dict:
    if service.busy:
        return {"ok": False, "reason": "busy"}
    task = asyncio.create_task(service.run_session("manual"))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return {"ok": True}


@app.post("/api/capture/cancel")
async def cancel_capture() -> dict:
    """Abort a session that is still counting down (the remote's stop button, and
    the same action for the kiosk/iPad). Open like /api/capture: a guest who can
    start a countdown must be able to stop it."""
    if not service.busy:
        return {"ok": False, "reason": "idle"}
    service.cancel_threadsafe("api")
    return {"ok": True}


# ---- camera exposure (admin console) ---------------------------------------
def _live_frame(s) -> bytes | None:
    return hub.get_latest() if s.preview.source == "sony_http" else None


@app.get("/api/camera/exposure")
async def camera_exposure(_: None = Depends(require_auth)) -> dict:
    """Aperture / shutter speed / ISO as the camera currently has them, the values
    it would accept, its exposure mode and its meter reading."""
    s = config.load()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: exposure.read(s, _live_frame(s)))


@app.post("/api/camera/exposure")
async def camera_exposure_set(body: dict, _: None = Depends(require_auth)) -> dict:
    """Set one of shutter / fnumber / iso / bias to a value the camera offers."""
    prop = str(body.get("prop", ""))
    try:
        value = int(body.get("value"))
    except (TypeError, ValueError):
        raise HTTPException(400, "value must be a number")
    if prop not in exposure.CONTROLS:
        raise HTTPException(400, "unknown setting")
    if service.busy:
        return {"ok": False, "busy": True, "error": "The booth is taking a photo."}
    s = config.load()
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(None, lambda: exposure.write(s, prop, value))
    # the frame in hand predates the change, so re-read for the meter on the next poll
    if res.get("ok"):
        log.info("exposure: %s set to %s", prop, value)
    return res


# ---- auto-tune sharpness (admin console) -----------------------------------
def _tune_rig(s) -> autotune.Rig:
    if exposure.uses_daemon(s):
        return autotune.DaemonRig(s, make_face_engine(s))
    return autotune.MockRig(delay=0.4)


@app.get("/api/camera/autotune")
async def camera_autotune_status(_: None = Depends(require_auth)) -> dict:
    return autotune.job.public()


@app.post("/api/camera/autotune")
async def camera_autotune_start(_: None = Depends(require_auth)) -> dict:
    """Start the aperture sweep. Holds the session lock for its whole run so no
    trigger can start a photo session on top of the test shots."""
    if service.busy:
        return {"ok": False, "error": "The booth is taking a photo. Try again in a moment."}
    if not autotune.job.begin():
        return {"ok": False, "error": "Auto-tune is already running."}
    rig = _tune_rig(config.load())

    async def run() -> None:
        async with service.exclusive():
            log.info("auto-tune started")
            await asyncio.get_running_loop().run_in_executor(None, autotune.job.run, rig)

    task = asyncio.create_task(run())
    _tune_tasks.add(task)
    task.add_done_callback(_tune_tasks.discard)
    return {"ok": True, **autotune.job.public()}


@app.post("/api/camera/autotune/cancel")
async def camera_autotune_cancel(_: None = Depends(require_auth)) -> dict:
    autotune.job.cancel()
    return {"ok": True}


@app.post("/api/camera/autotune/restore")
async def camera_autotune_restore(_: None = Depends(require_auth)) -> dict:
    """Put the camera back on the settings it had before the last auto-tune."""
    if service.busy:
        return {"ok": False, "error": "The booth is busy."}
    rig = _tune_rig(config.load())
    return await asyncio.get_running_loop().run_in_executor(None, autotune.job.restore, rig)


_tune_tasks: set = set()


@app.post("/api/focus")
async def manual_focus() -> dict:
    """Trigger autofocus via the camera daemon (for the mobile control page)."""
    s = config.load()
    if not (s.camera.backend == "sony" and s.preview.source == "sony_http"):
        return {"ok": False, "reason": "autofocus needs the Sony camera daemon"}
    base = (s.preview.sony_http_url or "http://127.0.0.1:8080/").rstrip("/")
    loop = asyncio.get_running_loop()

    def _focus() -> bytes:
        with urllib.request.urlopen(base + "/focus", timeout=8) as r:  # close the socket
            return r.read()
    try:
        raw = await loop.run_in_executor(None, _focus)
        return json.loads(raw.decode())
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---- gesture detection overlay ------------------------------------------------
# The isolated gesture worker POSTs its per-frame verdict here (hand landmarks +
# why it did/didn't fire); we keep the latest and rebroadcast on the WS bus so the
# kiosk/iPad can draw a live skeleton overlay (trigger.show_gesture_overlay).
_gesture_state: dict = {"hand": False}


@app.post("/api/gesture/state")
async def gesture_state_update(body: dict, request: Request) -> dict:
    if request.client and request.client.host not in ("127.0.0.1", "::1"):
        return {"ok": False}          # loopback publisher (the worker) only
    global _gesture_state
    _gesture_state = {**body, "t": time.time()}
    bus.publish({"type": "gesture", **_gesture_state})
    return {"ok": True}


@app.get("/api/gesture/state")
async def gesture_state() -> dict:
    return _gesture_state


# Real systemd units the admin UI may control. NOTE: there is deliberately no
# "photobooth-kiosk" here — the kiosk is a GNOME autostart entry, not a service,
# so controlling it via systemctl always failed while the UI reported success.
_SERVICES = {"photobooth", "photobooth-camera", "photobooth-captive",
             "photobooth-gesture"}
_ACTIONS = {"start", "stop", "restart"}


@app.get("/api/system/services")
async def service_states(_: None = Depends(require_auth)) -> dict:
    """Active-state of each controllable unit (for the iPad admin's status list)."""
    loop = asyncio.get_running_loop()

    def states() -> dict:
        out = {}
        for svc in sorted(_SERVICES):
            r = subprocess.run(["systemctl", "is-active", f"{svc}.service"],
                               capture_output=True, text=True)
            out[svc] = (r.stdout or "").strip() or "unknown"
        return out

    return await loop.run_in_executor(None, states)


@app.post("/api/system/service")
async def service_control(body: dict, _: None = Depends(require_auth)) -> dict:
    """Start/stop/restart booth services from the admin UI (app runs as root).

    Reports the REAL systemctl outcome. Restarting the backend itself is the one
    case that must be detached — it kills this request — so that returns
    optimistically; every other unit runs synchronously and returns the true
    exit status so a failed restart shows as a failure instead of a false ✓."""
    svc, action = body.get("service"), body.get("action")
    if svc not in _SERVICES or action not in _ACTIONS:
        raise HTTPException(400, "invalid service or action")
    unit = f"{svc}.service"
    if svc == "photobooth":
        # Detach: this restart tears down the process serving the request.
        subprocess.Popen(["sh", "-c", f"sleep 1; systemctl {action} {unit}"])
        return {"ok": True, "detached": True, "service": svc, "action": action}
    loop = asyncio.get_running_loop()
    r = await loop.run_in_executor(None, lambda: subprocess.run(
        ["systemctl", action, unit], capture_output=True, text=True, timeout=30))
    if r.returncode != 0:
        return {"ok": False, "service": svc, "action": action,
                "error": (r.stderr or "systemctl failed").strip()}
    return {"ok": True, "service": svc, "action": action}


@app.get("/api/preview/stream")
async def preview_stream(request: Request) -> StreamingResponse:
    s = config.load()
    media = "multipart/x-mixed-replace; boundary=frame"
    # Sony preview comes from the hub's shared buffer; mock/webcam render per-client.
    # The async stream stops when the client disconnects (no leaked threads/sockets).
    if s.preview.source == "sony_http":
        return StreamingResponse(liveview.stream(request, hub.get_latest, s.preview.fps),
                                 media_type=media)
    src = liveview.make_source(s)
    return StreamingResponse(liveview.stream(request, src.read_jpeg, s.preview.fps, src.close),
                             media_type=media)


# ---- statistics (admin Stats tab) ----------------------------------------
@app.get("/api/stats")
async def booth_stats(day: str = Query("", max_length=10),
                      _: None = Depends(require_auth)) -> dict:
    """Photos, speed and guest activity for one day (YYYY-MM-DD) or "all", plus the
    booth's health right now. Computed on request — nothing runs in the background."""
    loop = asyncio.get_running_loop()
    out = await loop.run_in_executor(None, lambda: analytics.stats(day))
    live = await loop.run_in_executor(None, analytics.health)
    s = config.load()
    live["busy"] = service.busy
    live["camera_connected"] = (hub.health().get("connected")
                                if s.preview.source == "sony_http" else None)
    try:
        live["sync_pending"] = sync_worker.status().get("pending", 0)
    except Exception:
        pass
    try:
        live.update(face_index.index.stats())          # people, faces
    except Exception:
        pass
    out["health"] = live
    return out


# ---- ring-light countdown: aiming it from the admin console ---------------
_kiosk_screen: dict | None = None      # the TV's page size, as the kiosk reported it


@app.post("/api/kiosk/screen")
async def kiosk_screen_report(body: dict, request: Request) -> dict:
    """The kiosk page says how big the TV is, so the admin console can draw the
    ring's path to scale. Only the booth's own browser counts: anyone else who
    opens the kiosk page (a phone, say) has a different screen."""
    global _kiosk_screen
    host = request.client.host if request.client else ""
    w, h = body.get("w"), body.get("h")
    if host not in ("127.0.0.1", "::1", "localhost") or not all(
            isinstance(v, (int, float)) and 100 <= v <= 20000 for v in (w, h)):
        return {"ok": False}
    _kiosk_screen = {"w": int(w), "h": int(h)}
    return {"ok": True}


@app.get("/api/kiosk/screen")
async def kiosk_screen(_: None = Depends(require_auth)) -> dict:
    return {"screen": _kiosk_screen}


@app.post("/api/kiosk/ring-preview")
async def kiosk_ring_preview(body: dict, _: None = Depends(require_auth)) -> dict:
    """Play the ring countdown on the TV with the values being edited, without
    taking a photo and without saving them."""
    if service.busy:
        return {"ok": False, "error": "The booth is taking a photo. Try again in a moment."}
    t = config.load().timer

    def num(key: str, lo: float, hi: float, default: float) -> float:
        v = body.get(key)
        return min(hi, max(lo, float(v))) if isinstance(v, (int, float)) else default
    ring = {"start_x": num("start_x", 0, 100, t.countdown_ring_start_x),
            "start_y": num("start_y", 0, 100, t.countdown_ring_start_y),
            "end_x": num("end_x", 0, 100, t.countdown_ring_end_x),
            "end_y": num("end_y", 0, 100, t.countdown_ring_end_y),
            "size": num("size", 10, 100, t.countdown_ring_size)}
    seconds = int(num("seconds", 1, 10, min(10, max(1, t.countdown_seconds))))
    bus.publish({"type": "ring_preview", "ring": ring, "seconds": seconds})
    return {"ok": True, "ring": ring, "seconds": seconds}


# ---- capture latency log -------------------------------------------------
@app.post("/api/perf/displayed")
async def perf_displayed(body: dict) -> dict:
    """A screen (the TV kiosk or the iPad) reports that a new photo is on screen.
    Open to guests' screens, so it only accepts a capture the booth just took, a
    known client name, and the first report per screen."""
    cid = str(body.get("capture_id") or "")[:80]
    client = str(body.get("client") or "")
    ms = body.get("client_ms")
    ok = perf.displayed(cid, client, ms if isinstance(ms, (int, float)) else None)
    return {"ok": ok}


@app.get("/api/perf/summary")
async def perf_summary(last: int = Query(0, ge=0, le=100000),
                       _: None = Depends(require_auth)) -> dict:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, lambda: perf.summarise(perf.load(last=last or None)))


@app.get("/api/perf/captures")
async def perf_captures(last: int = Query(50, ge=1, le=5000),
                        _: None = Depends(require_auth)) -> list[dict]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: perf.load(last=last))


# ---- faces (group photos by person) --------------------------------------
@app.get("/api/faces/status")
async def faces_status() -> dict:
    s = config.load()
    ok, detail = make_face_engine(s).available()
    provs = faces.active_providers()
    gpu = any("CUDA" in p or "Tensorrt" in p for p in provs)
    return {"enabled": s.faces.enabled, "engine": s.faces.engine,
            "available": ok, "detail": detail,
            "providers": provs, "gpu": gpu, "loaded": bool(provs),
            **face_index.index.stats()}


@app.get("/api/faces/groups")
async def faces_groups(_: None = Depends(require_auth)) -> list[dict]:
    return face_index.index.groups()


@app.post("/api/faces/find")
async def faces_find(selfie: UploadFile = File(...)) -> dict:
    s = config.load()
    if not (s.faces.enabled and s.faces.allow_guest_find):
        raise HTTPException(403, "find-my-photos is disabled")
    eng = make_face_engine(s)
    ok, detail = eng.available()
    if not ok:
        return {"matched": False, "error": detail}
    # unique temp file — concurrent guests must not overwrite each other's selfie
    fd, name = tempfile.mkstemp(dir=str(config.data_dir()), prefix="_find_", suffix=".jpg")
    tmp = Path(name)
    loop = asyncio.get_running_loop()
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(await selfie.read())
        embs = await loop.run_in_executor(None, lambda: eng.embed_image(tmp))
    finally:
        tmp.unlink(missing_ok=True)
    if not embs:
        analytics.record("find", ok=False)
        return {"matched": False, "error": "no face detected — try again"}
    res = face_index.index.match(embs[0], s.faces.match_threshold)
    # Drop any matched photos whose files no longer exist (deleted sessions leave
    # stale face-index entries), so guests never see broken/404 thumbnails.
    if res.get("photos"):
        res["photos"] = [u for u in res["photos"] if share.resolve_capture(u) is not None]
        res["matched"] = bool(res["photos"])
    analytics.record("find", photos=len(res.get("photos") or []), ok=bool(res.get("matched")))
    return res


# ---- screen-sized previews (TV review screen) -------------------------------
@app.get("/previews/{rest:path}")
async def preview_image(rest: str) -> FileResponse:
    """A 1080p-screen-sized copy of a capture. Built when the photo is stored, so
    the review screen never decodes the full-resolution original."""
    loop = asyncio.get_running_loop()
    p = await loop.run_in_executor(None, lambda: share.preview_for(f"/captures/{rest}"))
    if p is None:
        raise HTTPException(404, "not found")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})


# ---- guest sharing (thumbnails / zip download / email / links) -------------
@app.get("/thumbs/{rest:path}")
async def thumb(rest: str) -> FileResponse:
    """Small cached thumbnail for a capture — keeps guest grids fast on hotspot Wi-Fi."""
    loop = asyncio.get_running_loop()
    p = await loop.run_in_executor(None, lambda: share.thumb_for(f"/captures/{rest}"))
    if p is None:
        raise HTTPException(404, "not found")
    return FileResponse(p, headers={"Cache-Control": "public, max-age=86400"})


# "Pending download": the iPad app announces a guest's selected photos right before
# showing the join-Wi-Fi QR; the guest page (auto-opened by the captive popup after
# joining) then shows a direct download button — no second QR scan needed. Ephemeral
# and single-slot by design: one guest uses the booth tablet at a time.
_pending_dl: dict = {}
_PENDING_TTL_S = 600


@app.post("/api/download/announce")
async def download_announce(body: dict) -> dict:
    """Called by the booth tablet (direct :8000 — NOT exposed through the captive
    portal, so hotspot guests can't plant downloads on each other's popups)."""
    urls = [u for u in (body.get("photos") or []) if share.resolve_capture(str(u))]
    if not urls:
        return {"ok": False, "error": "no photos"}
    _pending_dl.clear()
    _pending_dl.update({"photos": urls, "ts": time.time()})
    analytics.record("ipad_code", photos=len(urls))
    return {"ok": True, "count": len(urls)}


def _pending_view() -> dict:
    if not _pending_dl or time.time() - _pending_dl.get("ts", 0) > _PENDING_TTL_S:
        return {"pending": False}
    photos = [u for u in _pending_dl["photos"] if share.resolve_capture(u)]
    if not photos:
        return {"pending": False}
    qs = "&".join("p=" + urllib.parse.quote(u) for u in photos)
    return {"pending": True, "count": len(photos), "photos": photos[:4],
            "download": "/api/download?" + qs}


def render_guest_page(pend: dict) -> str:
    """Substitute the __PENDING_*__ tokens in the guest page. Server-side so the
    ready-to-download banner works even in captive mini-browsers that never run
    JavaScript (the reason the popup showed no banner in live testing)."""
    import html as html_lib
    text = (FRONTEND / "guest" / "index.html").read_text()
    if pend.get("pending"):
        title = f"Your {pend['count']} photo{'s' if pend['count'] > 1 else ''} are ready"
        return (text.replace("__PENDING_DISPLAY__", "block")
                    .replace("__PENDING_TITLE__", title)
                    .replace("__PENDING_URL__", html_lib.escape(pend["download"], quote=True)))
    return (text.replace("__PENDING_DISPLAY__", "none")
                .replace("__PENDING_TITLE__", "")
                .replace("__PENDING_URL__", "#"))


@app.get("/d")
async def download_pending_short() -> RedirectResponse:
    """Short stand-in for the pending download, so the iPad's QR stays small.

    The QR used to encode the full /api/download?p=…&p=… URL, which grows ~74 bytes
    per photo: past ~37 photos it exceeds what a QR can hold and CIQRCodeGenerator
    returns nil — the guest just saw "couldn't create the download code". The booth
    already knows which photos are pending (announced by the iPad), so the code only
    needs to say "that download".

    Falls back to the find-your-photos page rather than erroring if nothing is
    pending — a guest who scans a stale code still lands somewhere useful.
    """
    p = _pending_view()
    return RedirectResponse(p["download"] if p.get("pending") else "/booth",
                            status_code=302, headers=_NO_CACHE)


@app.get("/api/download/pending")
async def download_pending() -> dict:
    """Guest-reachable: what the /booth page shows as a ready-to-download banner."""
    return _pending_view()


@app.get("/api/download")
async def download_zip(p: list[str] = Query([])) -> FileResponse:
    """Single-click download of the selected photos as one ZIP."""
    files = share.resolve_photos(p)
    if not files:
        raise HTTPException(404, "no valid photos selected")
    loop = asyncio.get_running_loop()
    zpath = await loop.run_in_executor(None, lambda: share.build_zip(files))
    analytics.record("download", photos=len(files))
    name = "photos_" + datetime.datetime.now().strftime("%Y%m%d_%H%M") + ".zip"
    return FileResponse(zpath, media_type="application/zip", filename=name,
                        background=BackgroundTask(zpath.unlink, missing_ok=True))


@app.get("/api/share/options")
async def share_options() -> dict:
    """What the guest page can offer: email, public links (WhatsApp), collect-my-
    number for WhatsApp, and opt-in-to-Google-Drive."""
    s = config.load()
    st = s.storage
    e = s.share.email
    return {
        "email": bool(e.enabled and e.smtp_host and e.smtp_user),
        "links": bool((st.s3.enabled and st.s3.bucket and st.s3.access_key_id)
                      or (st.gdrive.enabled and st.gdrive.token)),
        "whatsapp": bool(s.share.whatsapp_optin),
        "drive_optin": bool(s.share.drive_optin and st.gdrive.enabled),
    }


@app.post("/api/share/whatsapp")
async def share_whatsapp(body: dict) -> dict:
    """Guest opt-in: store a phone number + the guest's photos for later WhatsApp
    delivery (collect-only; the admin sends when back online). Deduped."""
    if not config.load().share.whatsapp_optin:
        return {"ok": False, "error": "WhatsApp opt-in is disabled"}
    res = consent.store.whatsapp_optin(str(body.get("phone", "")),
                                       list(body.get("photos") or []))
    if res.get("ok"):
        analytics.record("whatsapp", photos=len(body.get("photos") or []))
    return res


@app.post("/api/share/drive")
async def share_drive(body: dict) -> dict:
    """Guest opt-in: mark a set of photos for Google Drive upload. Each photo is
    enqueued at most once (group photos opted in by several guests upload once)."""
    s = config.load()
    if not (s.share.drive_optin and s.storage.gdrive.enabled):
        return {"ok": False, "error": "Google Drive opt-in is disabled"}
    r = consent.store.drive_optin(list(body.get("photos") or []))
    if r.get("new"):
        files = share.resolve_photos(r["new"])
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: sync_worker.enqueue_drive(files, s))
    if r.get("ok"):
        analytics.record("drive", photos=len(body.get("photos") or []))
    return {"ok": r["ok"], "added": r.get("added", 0), "error": r.get("error")}


@app.get("/api/consent/whatsapp/pending")
async def whatsapp_pending(_: None = Depends(require_auth)) -> dict:
    """Admin send console: recipients with photos not yet sent, each with a wa.me
    click-to-chat link. NOTE: wa.me can only open a chat with prefilled text — the
    photos travel as the download link below, which the guest must be able to reach
    (booth network, or a public Drive/S3 link once uploaded)."""
    base = guest_base_url()
    booth = config.load().general.booth_name
    out = []
    for r in consent.store.whatsapp_pending():
        qs = "&".join("p=" + urllib.parse.quote(u) for u in r["photos"])
        dl = f"{base}/api/download?{qs}"
        text = urllib.parse.quote(f"Hi! Here are your photos from {booth}: {dl}")
        out.append({**r, "download_url": dl,
                    "wa_link": f"https://wa.me/{r['phone']}?text={text}"})
    return {"pending": out, "count": len(out)}


@app.post("/api/consent/whatsapp/prepare")
async def whatsapp_prepare(body: dict, _: None = Depends(require_auth)) -> dict:
    """Admin: upload a recipient's pending photos to the enabled public store
    (S3 / Google Drive) and return a wa.me link whose message carries the PUBLIC
    URLs — deliverable after the guest leaves the booth Wi-Fi. Uploads are
    deterministic per photo (same key/name), so re-preparing or group overlaps
    don't create duplicates in the store."""
    phone = consent.normalize_phone(str(body.get("phone", "")))
    rec = next((r for r in consent.store.whatsapp_pending() if r["phone"] == phone), None)
    if not rec:
        return {"ok": False, "error": "unknown recipient or nothing pending"}
    s = config.load()
    files = share.resolve_photos(rec["photos"])
    if not files:
        return {"ok": False, "error": "photos no longer exist"}
    loop = asyncio.get_running_loop()

    # Preferred: ONE Drive folder link per guest (their photos in guests/<phone>),
    # instead of a wall of per-photo links in the WhatsApp message.
    if s.storage.gdrive.enabled and s.storage.gdrive.token:
        res = await loop.run_in_executor(None, lambda: uploaders.gdrive_upload_folder_link(
            files, s.storage.gdrive, subdir=f"guests/{phone}"))
        if res.get("ok"):
            n = len(files)
            text = urllib.parse.quote(
                f"Hi! Here are your {n} photo{'s' if n > 1 else ''} from "
                f"{s.general.booth_name}: {res['link']}")
            return {"ok": True, "links": [res["link"]], "count": n,
                    "wa_link": f"https://wa.me/{phone}?text={text}"}
        log.warning("drive folder link failed (%s); falling back to per-file links",
                    res.get("error"))

    # Fallback: per-file public links (S3, or Drive folder-link failure).
    res = await loop.run_in_executor(None, lambda: share.public_links(files, s))
    if not res.get("ok") or not res.get("links"):
        return {"ok": False, "error": res.get("error")
                or "no public store enabled — connect Google Drive or S3 in Sharing"}
    text = urllib.parse.quote(
        f"Hi! Here are your photos from {s.general.booth_name}:\n" + "\n".join(res["links"]))
    return {"ok": True, "links": res["links"], "count": len(res["links"]),
            "wa_link": f"https://wa.me/{phone}?text={text}"}


@app.post("/api/consent/whatsapp/sent")
async def whatsapp_sent(body: dict, _: None = Depends(require_auth)) -> dict:
    """Admin: mark a recipient's photos delivered so they're never queued again."""
    return consent.store.whatsapp_mark_sent(str(body.get("phone", "")),
                                            body.get("photos"))


@app.get("/api/consent/stats")
async def consent_stats(_: None = Depends(require_auth)) -> dict:
    return consent.store.stats()


_email_last: dict[str, float] = {}      # client ip -> last send ts (light rate limit)


@app.post("/api/share/email")
async def share_email(body: dict, request: Request) -> dict:
    ip = request.client.host if request.client else "?"
    if time.time() - _email_last.get(ip, 0) < 15:
        return {"ok": False, "error": "please wait a moment before sending again"}
    files = share.resolve_photos(list(body.get("photos") or []))
    if not files:
        return {"ok": False, "error": "no photos selected"}
    s = config.load()
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(
        None, lambda: share.send_email(str(body.get("to", "")).strip(), files, s))
    if res.get("ok"):
        now = time.time()
        if len(_email_last) > 1000:      # bound the map: drop entries past the 15s window
            for k in [k for k, t in _email_last.items() if now - t > 15]:
                _email_last.pop(k, None)
        _email_last[ip] = now
        analytics.record("email", photos=len(files))
    return res


@app.post("/api/share/links")
async def share_links(body: dict) -> dict:
    """Public cloud URLs for the selected photos (guest pastes/sends them in WhatsApp)."""
    files = share.resolve_photos(list(body.get("photos") or []))
    if not files:
        return {"ok": False, "error": "no photos selected"}
    s = config.load()
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(None, lambda: share.public_links(files, s))
    if res.get("ok"):
        analytics.record("links", photos=len(files))
    return res


@app.post("/api/test/email")
async def test_email(body: dict, _: None = Depends(require_auth)) -> dict:
    """Admin: send a test email (no attachments) to verify the SMTP settings."""
    s = config.load()
    e = s.share.email
    to = str(body.get("to", "")).strip() or e.smtp_user
    if not share.valid_email(to):
        return {"ok": False, "error": "enter a destination email address"}
    if not (e.smtp_host and e.smtp_user and e.smtp_password):
        return {"ok": False, "error": "email is not configured (SMTP host/user/password)"}
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = f"{s.general.booth_name} — test email"
    msg["From"] = e.from_addr or e.smtp_user
    msg["To"] = to
    msg.set_content("SMTP settings work — the booth can email photos to guests.")

    def _send():
        try:
            if e.use_tls:
                with smtplib.SMTP(e.smtp_host, e.smtp_port, timeout=30) as c:
                    c.starttls()
                    c.login(e.smtp_user, e.smtp_password)
                    c.send_message(msg)
            else:
                with smtplib.SMTP_SSL(e.smtp_host, e.smtp_port, timeout=30) as c:
                    c.login(e.smtp_user, e.smtp_password)
                    c.send_message(msg)
            return {"ok": True, "to": to}
        except Exception as ex:
            return {"ok": False, "error": str(ex)}

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _send)


# ---- gallery --------------------------------------------------------------
@app.get("/api/gallery")
async def gallery() -> list[dict]:
    root = config.captures_dir()
    out = []
    for d in sorted([p for p in root.iterdir() if p.is_dir()],
                    key=lambda p: p.stat().st_mtime, reverse=True):
        imgs = sorted(p.name for p in d.iterdir()
                      if p.suffix.lower() in (".jpg", ".jpeg", ".png") and p.name != "qr.png")
        if imgs:
            out.append({
                "session": d.name,
                "mtime": d.stat().st_mtime,
                "images": [f"/captures/{d.name}/{n}" for n in imgs],
            })
    return out


@app.delete("/api/gallery/{session}")
async def delete_session(session: str, _: None = Depends(require_auth)) -> dict:
    d = _session_dir(session)
    if not d.is_dir():
        raise HTTPException(404, "not found")
    shutil.rmtree(d, ignore_errors=True)
    return {"ok": True}


@app.post("/api/gallery/delete")
async def delete_photos(body: dict, _: None = Depends(require_auth)) -> dict:
    """Delete individual photos — the iPad gallery's selection.

    Session-level delete already exists above; this is the per-photo case. Paths
    are resolved with share.resolve_photos, so nothing outside the captures tree
    can be targeted however the request is crafted.
    """
    wanted = [str(u) for u in (body.get("photos") or [])]
    files = share.resolve_photos(wanted)
    if not files:
        raise HTTPException(400, "no photos")

    root = config.captures_dir().resolve()
    thumbs = share.thumbs_dir()
    sessions: set[str] = set()
    removed = 0
    for f in files:
        rel = f.relative_to(root)
        sessions.add(rel.parts[0])
        try:
            f.unlink()
        except OSError:
            continue
        removed += 1
        try:                                  # the cached thumbnail goes with it
            (thumbs / rel).with_suffix(".jpg").unlink()
        except OSError:
            pass
        try:
            (thumbs / rel).with_suffix(".preview.jpg").unlink()
        except OSError:
            pass

    face_index.index.remove_photos(wanted)
    for name in sessions:                     # a session emptied by this shouldn't linger
        d = root / name
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass
    return {"ok": True, "deleted": removed}


# ---- destination tests ----------------------------------------------------
# These run rclone/FTP uploads that can block for 30-120s on flaky venue Wi-Fi.
# They MUST go through the executor: called directly in an async handler they
# freeze the whole event loop — kiosk preview, WebSocket state and gesture
# captures all stall — turning one admin "Test" tap into a guest-visible outage.
def _run_upload_test(fname: str, upload) -> dict:
    tmp = config.data_dir() / fname
    tmp.write_text("photobooth upload test")
    try:
        return upload([tmp])
    finally:
        tmp.unlink(missing_ok=True)


@app.post("/api/test/gdrive")
async def test_gdrive(_: None = Depends(require_auth)) -> dict:
    s = config.load()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: _run_upload_test(
        "_gdrive_test.txt", lambda f: uploaders.gdrive_upload(f, s.storage.gdrive)))


@app.post("/api/test/ftp")
async def test_ftp(_: None = Depends(require_auth)) -> dict:
    s = config.load()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: _run_upload_test(
        "_ftp_test.txt", lambda f: uploaders.ftp_upload(f, s.storage.ftp)))


@app.post("/api/test/s3")
async def test_s3(_: None = Depends(require_auth)) -> dict:
    s = config.load()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: _run_upload_test(
        "_s3_test.txt", lambda f: uploaders.s3_upload(f, s.storage.s3)))


# ---- Google Drive OAuth (configured entirely from the admin panel) --------
_GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
_GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
_GDRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
_gdrive_states: dict[str, dict] = {}   # state -> {redirect_uri, ts}


def _gdrive_result_page(ok: bool, msg: str) -> str:
    color = "#16a34a" if ok else "#dc2626"
    icon = (f"<svg width='56' height='56' viewBox='0 0 24 24' fill='none' stroke='{color}' "
            f"stroke-width='2' stroke-linecap='round' stroke-linejoin='round'>"
            + ("<circle cx='12' cy='12' r='10'/><path d='m9 12 2 2 4-4'/>" if ok else
               "<circle cx='12' cy='12' r='10'/><line x1='12' y1='8' x2='12' y2='12'/>"
               "<line x1='12' y1='16' x2='12.01' y2='16'/>") + "</svg>")
    return (f"<!doctype html><meta charset=utf-8><title>Google Drive</title>"
            f"<body style='font-family:system-ui;background:#0f172a;color:#e2e8f0;"
            f"display:flex;align-items:center;justify-content:center;height:100vh;margin:0'>"
            f"<div style='text-align:center;max-width:32rem;padding:2rem'>"
            f"<div>{icon}</div>"
            f"<h2 style='color:{color}'>{'Google Drive connected' if ok else 'Connection failed'}</h2>"
            f"<p style='opacity:.8'>{msg}</p>"
            f"<p style='opacity:.6'>You can close this tab and return to the admin panel.</p>"
            f"</div></body>")


@app.get("/api/gdrive/authorize")
async def gdrive_authorize(request: Request, _: None = Depends(require_auth)) -> dict:
    g = config.load().storage.gdrive
    if not (g.client_id and g.client_secret):
        raise HTTPException(400, "Enter the Google OAuth Client ID and Secret, then Save, before connecting.")
    redirect_uri = str(request.base_url).rstrip("/") + "/api/gdrive/oauth/callback"
    # prune states older than 10 min
    cutoff = time.time() - 600
    for k in [k for k, v in _gdrive_states.items() if v["ts"] < cutoff]:
        _gdrive_states.pop(k, None)
    state = secrets.token_urlsafe(24)
    _gdrive_states[state] = {"redirect_uri": redirect_uri, "ts": time.time()}
    params = urllib.parse.urlencode({
        "client_id": g.client_id, "redirect_uri": redirect_uri, "response_type": "code",
        "scope": _GDRIVE_SCOPE, "access_type": "offline", "prompt": "consent", "state": state})
    return {"url": f"{_GOOGLE_AUTH}?{params}", "redirect_uri": redirect_uri}


@app.get("/api/gdrive/oauth/callback")
async def gdrive_oauth_callback(request: Request) -> HTMLResponse:
    q = request.query_params
    state = q.get("state")
    st = _gdrive_states.pop(state, None) if state else None
    if q.get("error") or not q.get("code") or not st:
        return HTMLResponse(_gdrive_result_page(False, q.get("error") or "authorization was cancelled or expired — try Connect again"))
    g = config.load().storage.gdrive
    data = urllib.parse.urlencode({
        "code": q["code"], "client_id": g.client_id, "client_secret": g.client_secret,
        "redirect_uri": st["redirect_uri"], "grant_type": "authorization_code"}).encode()
    # Token exchange over the venue's internet can hang up to 20s — run it in the
    # executor so it never blocks the event loop (kiosk/preview/gestures) mid-event.
    loop = asyncio.get_running_loop()
    try:
        raw = await loop.run_in_executor(None, lambda: urllib.request.urlopen(
            urllib.request.Request(_GOOGLE_TOKEN, data=data), timeout=20).read())
        tok = json.loads(raw)
    except Exception as e:
        return HTMLResponse(_gdrive_result_page(False, f"token exchange failed: {e}"))
    if "refresh_token" not in tok:
        return HTMLResponse(_gdrive_result_page(
            False, "Google did not return a refresh token. Remove this app under your Google Account → "
                   "Security → Third-party access, then click Connect again."))
    expiry = (datetime.datetime.now(datetime.timezone.utc)
              + datetime.timedelta(seconds=int(tok.get("expires_in", 3600)))).isoformat()
    rclone_token = json.dumps({
        "access_token": tok["access_token"], "token_type": tok.get("token_type", "Bearer"),
        "refresh_token": tok["refresh_token"], "expiry": expiry})
    config.update({"storage": {"gdrive": {"token": rclone_token, "enabled": True}}})
    return HTMLResponse(_gdrive_result_page(True, "The booth can now upload photos to your Google Drive."))


# ---- background sync ------------------------------------------------------
@app.get("/api/sync/status")
async def sync_status() -> dict:
    return sync_worker.status()


@app.post("/api/sync/retry")
async def sync_retry(_: None = Depends(require_auth)) -> dict:
    sync_worker.retry_now()
    return {"ok": True}


# ---- printing -------------------------------------------------------------
@app.get("/api/print/printers")
async def print_printers(_: None = Depends(require_auth)) -> dict:
    ok, detail = printing.available()
    return {"available": ok, "detail": detail, "printers": printing.printers(),
            "queue": printing.queue()}


@app.post("/api/print")
async def print_now(body: dict, _: None = Depends(require_auth)) -> dict:
    """Print the last session, or a specific session folder. Used for the admin Test
    print and a manual reprint."""
    s = config.load()
    session = body.get("session")
    if session:
        d = _session_dir(str(session))
        files = sorted(str(p) for p in d.iterdir()
                       if p.suffix.lower() in (".jpg", ".jpeg", ".png") and p.name != "qr.png") \
            if d.is_dir() else []
    else:
        files = service.last_finals
    if not files:
        return {"ok": False, "error": "nothing to print yet"}
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: printing.print_files(
        files, s.printing.printer, int(body.get("copies") or s.printing.copies),
        s.printing.media, s.printing.fit_to_page))


# ---- network / Wi-Fi / hotspot --------------------------------------------
@app.get("/api/network/status")
async def network_status() -> dict:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, wifi.status)


@app.get("/api/wifi/scan")
async def wifi_scan(_: None = Depends(require_auth)) -> list[dict]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, wifi.scan)


@app.post("/api/wifi/connect")
async def wifi_connect(body: dict, _: None = Depends(require_auth)) -> dict:
    ssid = str(body.get("ssid", "")).strip()
    if not ssid:
        raise HTTPException(400, "ssid required")
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, lambda: wifi.connect(ssid, str(body.get("password", ""))))


@app.post("/api/wifi/forget")
async def wifi_forget(body: dict, _: None = Depends(require_auth)) -> dict:
    ssid = str(body.get("ssid", "")).strip()
    if not ssid:
        raise HTTPException(400, "ssid required")
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: wifi.forget(ssid))


@app.post("/api/hotspot")
async def hotspot_control(body: dict, _: None = Depends(require_auth)) -> dict:
    """Bring the guest hotspot up/down. Uses the saved network settings (SSID/password/
    band) and always runs on the spare radio — never the management interface."""
    action = body.get("action")
    s = config.load()
    loop = asyncio.get_running_loop()
    if action == "up":
        n = s.network
        res = await loop.run_in_executor(None, lambda: wifi.hotspot_up(
            n.hotspot_ssid, n.hotspot_password, band=n.hotspot_band, hidden=n.hotspot_hidden))
        if res.get("ok"):
            config.update({"network": {"hotspot_enabled": True}})
        return res
    if action == "down":
        res = await loop.run_in_executor(None, wifi.hotspot_down)
        config.update({"network": {"hotspot_enabled": False}})
        return res
    raise HTTPException(400, "action must be 'up' or 'down'")


# ---- websocket (events) ---------------------------------------------------
@app.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
    await websocket.accept()
    q = bus.subscribe()
    try:
        await websocket.send_json(bus.last_state)  # current state for new client
        while True:
            event = await q.get()
            await websocket.send_json(event)
    except WebSocketDisconnect:
        pass
    finally:
        bus.unsubscribe(q)
