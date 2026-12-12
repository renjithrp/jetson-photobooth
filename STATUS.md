# PhotoBooth — Current Deployment Specs & State

Snapshot as of **2026-08-15**. Live booth: `pb@192.168.86.26` on 2026-12-12 (LAN; the address drifts), app at `/opt/photobooth`.

## Hardware / Platform
| | |
|---|---|
| Board | NVIDIA Jetson Orin Nano Developer Kit (`tegra234`) |
| CPU | 6 cores, pinned @ 1510 MHz (`jetson_clocks`) |
| RAM | 7.3 GiB usable |
| Swap | 19 GiB — zram 3.7 G (prio 100) + `/swapfile` 16 G (prio -2) |
| Power mode | 15 W (max on this image; no 25 W MAXN available) |
| L4T | R39 (release) 2.0 · kernel `6.8.12-1021-tegra` |
| Storage | 1.8 TB NVMe, 6% used |
| Display | 4K panel driven at **1920x1080@60** (Chromium snap has no GPU access → software render; 1080p keeps it ~0.6 core) |

## Software
| | |
|---|---|
| Backend | Python 3.12.3, FastAPI, `/opt/photobooth/venv` |
| AI runtime | onnxruntime-gpu (CUDA EP; TensorRT EP present but dropped from provider lists) |
| Face grouping | InsightFace `buffalo_l` (SCRFD + ArcFace) on CUDA |
| Segmentation | rembg (AI background — currently disabled) |
| Gesture | MediaPipe in isolated `/opt/photobooth/gesture-venv` (numpy<2, can't share main venv) |
| Uploads | rclone v1.60.1 (Google Drive / S3 / FTP) |
| Kiosk | Chromium snap, `--kiosk`, forced fullscreen via wmctrl |

## Services (all active + enabled)
`photobooth` · `photobooth-camera` · `photobooth-captive` · `photobooth-gesture` · `jetson-clocks` · `zramswap`
(kiosk starts via `~/.config/autostart` in the pb GNOME session)

## Camera / Live view
- Sony A7R IV via CrSDK daemon on `:8080`; backend hub buffers frames (multi-client).
- Live-view source `sony_http`, ~1024×680 MJPEG, kiosk stream throttled to **10 fps**, selfie-mirrored.

## Network
| Role | Interface | Details |
|---|---|---|
| Management / SSH / internet | `wlP1p1s0` (onboard) | LAN "Virus-5G", `192.168.86.30/24` — **never used for the AP** |
| Guest hotspot (AP) | `wlx782051871b2c` (USB dongle) | SSID **PhotoBooth** / pass **booth1234**, `192.168.50.1/24`, 2.4 GHz, visible |
| Captive portal | — | `:80` reverse-proxy, **probe-only hijack** (`photobooth-captive.conf`): only the OS probe domains resolve to the booth, so **guests keep real internet** and the sign-in sheet still fires on join — the only thing iOS opens automatically. The sheet lands on **`/welcome`**, whose sole job is handing the guest to Safari (`x-safari-http://`), because the sign-in window cannot open the camera. It has NO success/"connected" screen: that was tried and removed as pure friction. Three routes in, weakest first: auto-redirect (meta refresh + JS — observed being IGNORED, WebKit wants a user gesture for an app scheme), tap anywhere (whole body carries the link, so any tap is that gesture), and the explicit button. Written fallback steps below. The full hijack is off, backed up at `/root/captive-full-hijack.conf.disabled`; `setup-captive.sh install probe|proxy|offline` switches modes. Guests are firewalled off every RFC1918 net (`deploy/guest-lan-block` NM dispatcher, re-inserted at the head of FORWARD on every AP up) so they can't reach the LAN or the booth's admin on it. **Guest-facing name: `photos.internal`** (also `photobooth.internal`) → 192.168.50.1, served by the hotspot's dnsmasq (`deploy/booth-hostname.conf`); `.internal` is ICANN-reserved so it can never collide with a real domain. `share.base_url = http://photos.internal`, so both the photos QR and the post-capture share QR carry the name. ⚠ It resolves ONLY through the booth's resolver — a phone on encrypted DNS (private DNS profile, DoH, iCloud Private Relay) gets NXDOMAIN where the IP would have worked, which matters now that guests have their own internet. The IP stays the fallback: `/welcome` shows it under the name, and the "Open photo booth" button uses it. |

## Feature state
- **Trigger**: gesture, `wave` (open palm swung side-to-side, 3 alternating swings ≈ waving
  twice; ~20 fps sampling for wave, 6 fps for static poses), plus a **wireless RF remote**
  whose receiver is wired to an **ESP32-S3** (not an Arduino Nano — see
  `native/arduino/booth_trigger_esp32s3/`) on `/dev/ttyACM0`.
  **Button A toggles**: press to start, press again during the countdown to cancel.
  ⚠ **Button B is NOT wired** — a scan of all 27 safe GPIOs saw zero transitions from it,
  so its receiver channel needs a jumper before it can do anything.
  The remote rests LOW on GPIO4 and pulses HIGH (opposite of a button-to-GND), so the
  sketch learns the press edge at boot rather than assuming one.
- **Countdown display**: parked at the **left edge** on a black column by default —
  guests stare at the number, and a centred one pulled their eyes off the lens.
  `timer.countdown_position` (left/right/center/**blackout**/hidden) and
  `timer.countdown_last_seconds` (0 = whole countdown) are admin-controlled.
  `timer.countdown_black_background` blacks the screen for ANY position, so
  left/right become a full black screen with the number at that edge (and the number
  grows, since there's no preview left to keep clear). The `blackout` position is
  that plus centring. All of these hide the live preview and the admin badge for the
  duration, by design — there is nothing to look at but the number.
  ⚠ A frontend deploy does NOT reload the kiosk browser — `deploy.sh` restarts the
  backend services only, so Chromium keeps running the old HTML/CSS and the change
  looks like it didn't apply. Reload it with:
  `ssh pb@<booth> 'DISPLAY=:0 xdotool key --window $(DISPLAY=:0 xdotool search --onlyvisible --class chromium | head -1) ctrl+shift+r'`
- **Kiosk guest QR corner OFF** (2026-08-29, `general.show_guest_qr=false`): the
  join-Wi-Fi + get-photos QR pair and the "phone connected" banner are hidden, since
  guests are handled on the booth iPad. The kiosk is then just a live view, the
  welcome line and the countdown. The face-zone dashed guide stays — it's drawn from
  `trigger.require_face` and tells guests where to stand for a gesture to count.
- **Debug overlays OFF for launch** (2026-08-29): `trigger.show_gesture_overlay`,
  `show_gesture_stats` and `tune_mode` are all false. The overlay draws a yellow hand
  skeleton and verdict text on the kiosk — invisible against a busy preview, glaring
  on a blacked-out countdown. `tune_mode` must stay false or gestures never fire.
- **Face grouping**: ON (CUDA). **AI background**: OFF. **Gaze correction**: OFF (measure-only scaffold).
- **Printing** (CUPS): OFF.
- **Cloud uploads**: S3/FTP OFF. **Google Drive CONNECTED** (2026-08-16; OAuth web client
  865464360538-…, `drive.file` scope, folder `PhotoBooth`, share links on). Connect/reconnect
  recipe: Google only accepts localhost redirect URIs now → `ssh -N -L 8000:localhost:8000
  pb@<booth>` then Connect from `http://localhost:8000/admin` (network-independent).
  OAuth app published to production 2026-08-16. ⚠ One step pending: reconnect Drive once
  (Connect in admin) so the token is re-issued under production status — the current token
  was minted during "Testing" and may still carry that mode's 7-day expiry.
- **Google Drive guest opt-in**: ON and verified live — "Save to Drive" (iPad app + guest
  page) queues via the sync worker; per-photo dedup (a group shot uploads once).
- **WhatsApp opt-in**: ON (collect-only), verified end-to-end. Admin send queue (admin →
  Sharing, or iOS app ⋯ → Admin): **"Send with cloud links"** uploads the guest's pending
  photos to Drive under `guests/<phone>/` and opens wa.me with **ONE public folder link**
  (per-file links are the S3/fallback path). Idempotent + deduped: re-opt-ins add only new
  photos, the folder link never changes, sent photos are never re-queued. Keyed to the
  normalized phone number — typos create separate guests.
- **Guest self-download**: photos selected on the iPad are announced as a pending
  download, and step 2 of the iPad's QR flow is a DIRECT download QR for exactly
  those photos. With no captive sheet there is no automatic popup, so the join is
  confirmed from the booth side instead: `GET /api/hotspot/guests` returns opaque
  ids taken from the hotspot's DHCP leases, and a newly-seen device (a) lights
  "✓ Phone connected — scan this one next" on the kiosk attract screen and (b) makes
  the **iPad advance from QR 1 to QR 2 by itself**. The guest's phone never tells
  the booth anything — the DHCP lease does. Enablers: full DNS hijack (see Network table —
  probe-only proved flaky on iOS), the kiosk iPad's probes are
  answered with "Success" so it never sees the sheet (reserved 192.168.50.203,
  BOOTH_KIOSK_IPS drop-in), captive proxy retries stale sockets after backend restarts.
  The direct-download QR remains as step-2 fallback.
- **Clock guard**: captures hold up to 10 s for NTP sync after boot (no more 1969 sessions);
  failed captures remove their empty session folder.
- **Camera Wi-Fi fallback: NOT possible with the A7R IV.** cameraDaemon was rebuilt
  on-device (busy-spin fix now live) with a network fallback (`BOOTH_CAMERA_IP`/`_MAC`
  env → `CreateCameraObjectInfoEthernetConnection`), and it was tested live — the SDK
  returns `Api_NotSupportModelOfEthernet` for ILCE-7RM4A: the model is in the header
  enum but the runtime only allows network remote for newer bodies (7RM5/A7IV/A1/FX3…).
  Its Wi-Fi PC Remote only talks to Sony's Imaging Edge. Even spoofing a
  network-capable model id (7M4/7RM5) past the local check was probed live: object
  creation succeeds but Connect() fails instantly (0x8000) — no protocol path exists.
  The fallback code stays in the
  daemon (dormant, env unset) and works as-is if the camera is ever upgraded to a
  network-capable body; the camera's hotspot MAC e8:4f:25:fd:af:47 has a dnsmasq
  reservation at 192.168.50.29. Backup binary at external/crsdk/cameraDaemon.bak.
  Practical USB backup instead: a spare USB cable + the second USB port (the
  camera-usb-kick service already self-heals the stale-session case). After the test the
  camera was returned to PC Remote > USB and normal operation verified (reconnect + live
  view at ~15 fps). To (re)test the fallback with a future network-capable body: camera in
  PC Remote > Wi-Fi on the PhotoBooth hotspot → drop-in
  `photobooth-camera.service.d/wifi-fallback.conf` with `BOOTH_CAMERA_IP/_MAC` →
  `daemon-reload` + restart with USB unplugged → journal shows "trying Wi-Fi fallback"
  then "Connected"; finish with a test capture, then remove the drop-in / replug USB.

## iPad app (kiosk tablet)
**On TestFlight since 2026-08-28** (build 1); latest upload **1.0 (build 8), 2026-12-12**,
with the App Store Connect API key; `ITSAppUsesNonExemptEncryption=false` is declared so builds
don't stall on export compliance. Bump `CURRENT_PROJECT_VERSION` in `ios/project.yml`
for every further upload. ⚠ The app is inert without a booth on the same Wi-Fi — an
external tester (or a Beta App reviewer) just sees "Can't reach the booth".

⚠ **The builds are not actually iPad-only.** `project.yml` sets
`TARGETED_DEVICE_FAMILY: "2"` at project level, but XcodeGen's target preset sets `"1,2"`
at target level and wins, so the shipped app (build 5 checked; earlier builds were built
the same way) declares iPhone + iPad. Move the setting under the target's `settings.base`
to make it iPad-only for real.

Native SwiftUI kiosk app in `ios/` — intended **iPad-only** (TARGETED_DEVICE_FAMILY=2). Source +
XcodeGen spec; regenerate with `xcodegen generate`, build via `xcodebuild` — see
`ios/README.md`. Installed on the iPad Air 11", dev-signed with team `J6QU4CTJD7`,
bundle `com.renjithrp.photobooth`. (An early iPhone install from testing can be deleted
off the phone like any app.)
- Full-screen camera-style booth screen: live view (WKWebView MJPEG, auto-reconnects after
  sheets/foreground), round shutter, ⋯ menu (grouped: Photo gallery · Booth setup ·
  Reconnect, which now reports whether it worked), recent-photo gallery button, big
  "Get your photos" guest CTA.
- Guest flow: selfie → matched photos → WhatsApp (dedicated big-keypad number screen) /
  Drive opt-in / direct-download QR (zip link QR generated on-device — no second selfie).
  QR self-download steps: Wi-Fi join QR then photo QR, with instructions.
- Gallery: **full-screen** (not an iPad form sheet), a flat newest-first grid **3 per
  row** with no date/session headers. Browsing and selecting are separate modes (tap
  opens, "Select" or long-press selects the whole tile) with a large 46pt selection
  badge; Select all; pull-to-refresh; selfie filter; tile + full-photo view with
  pinch/double-tap zoom; AirDrop shows per-photo progress; results report as
  self-dismissing toasts rather than grey footnote text. **Delete** removes the
  selected photos (admin-only, behind a confirmation alert) via
  `POST /api/gallery/delete`, which also drops their thumbnails and face-index
  entries and removes a session emptied by the delete. An unreachable booth says so
  (with the address and a Try again) instead of rendering as "No photos yet"; photos
  captured while the gallery is open are announced as a "N new photos — tap to show"
  bar rather than spliced in under the reader's finger; the full-screen viewer can
  AirDrop/download the photo on screen without going back to the tiles.
- Kiosk behaviors: auto-joins the booth hotspot on open (NEHotspotConfiguration), screen
  never auto-locks, 10 s idle → cancellable 5 s countdown (with mini live view + "Go to
  camera") unwinds to the booth screen.
- **Live session state** (not yet in a TestFlight build): follows the booth's `/ws`
  events, so the countdown number, "Shot 1 of 2", "Processing…", cancel and error
  messages show on the iPad for gesture- and remote-started sessions too. During the
  countdown the shutter turns into a red stop button (`POST /api/capture/cancel`). A
  shutter press the booth refuses or never receives now says so. Falls back to the old
  polling when the event stream is down.
- **Kiosk lock** (App settings → "Ask for the admin PIN", on by default): photo gallery,
  gesture tuning, booth admin and app settings ask for the admin PIN and re-lock after
  5 minutes (or ⋯ → Lock now). The capture shutter and "Get your photos" stay open.
  App settings open without a PIN while the booth is unreachable, since the PIN is
  checked by the booth and the address is what needs fixing then.
- Admin PIN prompt reports wrong PIN / lockout wait / booth unreachable; **Log out**
  calls `POST /api/logout` and drops the cookie (it used to come back on next launch).
- Talks to the backend on **:8000** (the captive :80 only exposes guest routes).
- Self-healing: a connectivity watchdog probes every ~12 s and re-joins Wi-Fi / re-finds
  the booth (fail-fast HTTP timeouts — a booth restart can't wedge it), and the live view
  reconnects itself via a load-event heartbeat (~10 s after a stream drop) instead of
  freezing while the status pill stays green.

## Key changes (2026-12-12 session)
**Phantom photos after a cold boot.** Booth booted 06:55 and took 8 photos by itself
between 06:56 and 07:01 (plus a few countdowns started and immediately cancelled), then
stopped. Every one was tagged `arduino` on `/ws`: the ESP32-S3 remote board on
`/dev/ttyACM0` (303a:1001) was sending `TRIG`. The board did not re-enumerate, so this
was its input pin, not resets. No link found to the Ubuntu/L4T package upgrade of
2026-12-11 16:02 (39.2.1 → 39.2.2, udev, systemd); the raw serial output was not
captured while it misfired, so RF noise on the receiver is the likely cause, not proven.
- **Firmware (both sketches) — ESP32 flashed 07:15 on 2026-12-12** (built on the booth
  with `CDCOnBoot=cdc`; `READY` confirmed on the USB port after a reset; the Nano sketch
  is not compiled or flashed anywhere): a level must hold 50 ms
  to count (the old "debounce" only rate-limited edges, so one 5 ms spike was a press);
  the ESP32 learns its resting level from 200 ms of samples, not one read, and
  reports filtered spikes as `NOISE n`; the Nano seeds from the real pin at boot;
  host-command reads no longer stall polling for up to 1 s.
- **ESP32 must be built with `CDCOnBoot=cdc`** (`esp32:esp32:esp32s3:CDCOnBoot=cdc`). The
  sketch header used to say no build option mattered; with the arduino-cli default
  `Serial` is UART0 only and nothing reaches the booth through the "USB" socket.
  `arduino-cli` is at `~/tools/arduino-cli` on the booth.
- **Backend — deployed 07:14 on 2026-12-12:** every session logs who started it
  (`booth.capture: session started by arduino`), refused and cancelled triggers are
  logged, and the serial reader logs each `TRIG` and each `NOISE` report.
- One `TRIG` arrived at 07:20:30 on the new firmware (logged as `session started by
  arduino`); not known whether that was a real press of the remote. No `NOISE` reports
  seen yet.
- **Drive auto-upload turned ON** (`storage.gdrive.auto_upload`, 07:21): every capture is
  now queued for the flat `PhotoBooth` Drive folder. Verified with one test capture that
  reached Drive (then moved to Drive's trash). It had been off, which is why nothing was
  uploading — the Drive login itself was fine.
- **Booth cleared for a fresh event (07:22).** All 547 sessions (531 from 2026-08-29, 16
  from this morning's tests), thumbnails, `faces.json`, `consent.json` and
  `sync_queue.json` were MOVED, not deleted, to
  `/home/pb/photobooth-archive/2026-12-12/` (2.5 GB, root-owned). Gallery and face index
  are empty; settings untouched. Delete that folder once the August photos are confirmed
  safe elsewhere — they were never uploaded to Drive.
- A second `TRIG` arrived at 07:23:50, after the clean-up, and made
  `session_20261212_072350` (the only session on the booth). Still no `NOISE` reports,
  so the board saw both as clean 50 ms presses. Unresolved: a real press, or the
  receiver's output genuinely pulsing.
- **Camera exposure in the admin console — live on the booth since 07:40.** Capture tab
  → "Camera exposure": live preview, shutter speed / aperture / ISO drop-downs filled
  with what the camera offers, exposure mode badge, and a meter scale.
  - `native/cameraDaemon.cpp`: `GET /exposure` and `GET /exposure/set?prop=&value=`
    (raw SDK integers; a set is refused unless the camera lists the value, and waits
    until the change reads back — the SDK's copy lags ~0.4–0.8 s). Daemon rebuilt on
    the booth; the previous binary is `/opt/CrSDK/external/crsdk/cameraDaemon.bak-20261212`.
  - `backend/exposure.py`: labels ("f/2.8", "1/125", "ISO 400"), mode hints, meter; a
    mock camera for dev. Routes `GET`/`POST /api/camera/exposure`, admin only, refused
    while a session runs. `tests/test_exposure.py` (15 tests).
  - Checked on the real A7R IV (mode M): ISO 250→320→250 and 1/40→1/60→1/40 set and
    read back; an unlisted ISO and an aperture change are refused with a reason. Not
    checked: the admin page itself in a browser against the booth (only against the
    mock camera locally).
  - **This body does not report a meter reading** (`MeteredManualLevel` absent), so in
    M the meter is an estimate from the live preview's average brightness against 18%
    grey — whole-frame, not the camera's metering pattern, and only shown while
    "Setting Effect" is ON.
  - **Aperture came back read-only** (f/1.4, no value list) with the lens fitted on
    2026-12-12 — expected for a lens whose aperture ring is off "A" or a manual lens.
  - **ISO list stopped at 800** (Auto, 50–80 extended, 100–800); probably a range
    limit set in the camera menu, not confirmed.
  - To redo after a daemon change: `./deploy/deploy.sh pb@<ip>`, then on the booth
    `CRSDK=/opt/CrSDK bash /opt/photobooth/native/build.sh` and
    `sudo systemctl restart photobooth-camera`.
- **iPad app: "Camera exposure" in the menu (Booth setup) — uploaded to TestFlight as
  1.0 (build 6) at 07:45 on 2026-12-12** (upload accepted; Apple's processing not
  confirmed). `ios/PhotoBooth/ExposureView.swift`: a
  half-height sheet over the live view with pickers for shutter speed / aperture / ISO
  and the same meter scale; uses the booth's `/api/camera/exposure`, behind the admin
  PIN. Checked in the iPad simulator against a local mock booth (PIN, open, change ISO
  and aperture, meter follows, change survives the next poll); not run against the
  real booth or on a physical iPad. 4 new unit tests (28 total).
- **Auto-tune sharpness — deployed to the booth 08:01 and uploaded to TestFlight as
  1.0 (build 7) 08:03 on 2026-12-12 (Apple's processing not confirmed); no tuning run
  has been done on the booth yet.**
  A button in the admin console's "Camera exposure" card and in the iPad exposure sheet.
  - `backend/autotune.py`: with the dial on M, fixes the shutter at 1/125, steps the
    aperture through about f/2.8–f/11, raises ISO by exactly the light each stop
    loses (so the picture stays as bright as when it started — set a good exposure
    first), takes one test photo per aperture, and measures fine detail on the
    softest face and on the most detailed quarter of the background. Picks the widest
    aperture within 15% of the sharpest for both, among those the available ISO can
    light; otherwise the best it can light, with a note saying what is missing.
    Restores the camera on failure or Stop; "Restore previous settings" afterwards.
  - Test photos go to a temp folder and are deleted (never in the gallery or cloud).
    The run holds the session lock, so triggers are ignored while it runs.
  - Routes: `GET`/`POST /api/camera/autotune`, `POST …/cancel`, `POST …/restore`
    (admin only). `faces.py` gained `face_boxes()`; with face grouping off the centre
    of the frame stands in for the people.
  - Checked only against the simulated camera (`MockRig`): 21 tests, the admin page in
    a browser, the iPad sheet in the simulator. **Never run on the real A7R IV** — the
    sharpness thresholds, the effect of ISO noise on the measurement, and timing with
    26 MP downloads are unproven. With the lens fitted on 2026-12-12 the aperture is
    locked, so it can only test f/1.4 and advise.
  - Limits: measures fine detail, so a plain backdrop cannot be judged (it says so);
    continuous light only — a flash is not accounted for in the ISO arithmetic.
- **iPad app: idle slideshow + Photos album — uploaded to TestFlight as 1.0 (build 8)
  at 08:29 on 2026-12-12 (Apple's processing not confirmed).**
  - Slideshow (`ios/PhotoBooth/Slideshow.swift`): after no touch on the bare booth
    screen for the chosen time (30 s–5 min, default 1 min) the 40 most recent photos
    play full screen, 6 s each, decoded at screen size. A touch, or a session started
    by gesture/remote, brings the live view back. Settings → Slideshow (on by
    default). It shows everyone's recent photos even with the gallery PIN-locked.
  - Album: auto-saved photos now go into a Photos album named in Settings → Photos
    ("PhotoBooth" by default, created if missing; rename it to start a new
    collection; empty = library only). Needs FULL Photos access
    (`NSPhotoLibraryUsageDescription` added) — iOS will ask again on the first save;
    with add-only access photos still save, just not into the album.
  - Screen lock: the app already disables auto-lock while it is in front
    (`isIdleTimerDisabled`, since before build 4); nothing changed there.
  - Checked in the iPad simulator against a local mock booth: slideshow starts when
    idle, a tap ends it, a remotely started session ends it; new photos landed in a
    "PhotoBooth" album and, after renaming, in a second album. 35 unit tests pass.
    Not tried on a physical iPad (the real permission prompt included).
- Side finding: the Jetson boots with its clock at 1969 until NTP syncs (no RTC
  battery), so the first journal lines of a boot carry that date.

## Key changes (2026-12-11 session)
iPad app only — **no booth-side change, nothing deployed**. **1.0 (build 4) uploaded to
TestFlight 2026-12-11** via `xcodebuild -exportArchive` (destination `upload`) with the
App Store Connect API key — see `ios/README.md`. Live `/ws` session state with
on-screen countdown + cancel; shutter failures reported; kiosk lock; real logout and PIN
feedback; guests no longer see raw system error text from a failed selfie search; photo
downloads/auto-save/zoom viewer go through a session that trusts the *current* booth host
(thumbnails still use `AsyncImage`, so they would not load from a self-signed-HTTPS
booth); auto-save forgets photos deleted from the booth and skips whatever is on the
booth at first run, whatever the count. New `PhotoBoothTests` unit-test target (18
tests) — see `ios/README.md`. Verified in the iPad Air simulator against the local
mock-camera backend; not yet run on the real iPad or booth.
· **1.0 (build 5) uploaded to TestFlight 2026-12-11** with the Wi-Fi join loop fix. With
the booth hotspot out of range, the failed-join system alert came back every time it was
dismissed (dismissing it re-activated the scene, which re-ran the join; the watchdog also
re-joined every 12 s), so the app could not be used or left. The app now joins only when
the booth doesn't answer, makes at most two automatic attempts a minute apart (none after
the join prompt is cancelled), and reconnects on return from the background rather than
on every activation. ⋯ → Reconnect still always tries. Unit-tested; the alert itself can
only be reproduced on a real iPad (the simulator has no hotspot API).

## Key changes (2026-08-28 session)
App icon added (six-blade aperture, booth teal): one geometry source in `tools/make_icon.py`
emits `frontend/assets/icon.svg` + favicon/PWA/apple-touch rasters and the iPad
`AppIcon.appiconset` (opaque 1024). `/favicon.ico` now serves a real file; all four web
pages link the icon, and the captive proxy allowlist gained `/assets/` (static frontend
files only) so the guest page can load it. · iPad gallery + ⋯ menu usability pass (see the
iPad app section above), verified in the iPad Air simulator against a mock booth.

## Key changes (2026-08-16 session)
Google Drive connected (localhost-redirect OAuth via SSH tunnel) · WhatsApp send queue
"Send with cloud links": one Drive folder link per guest (`guests/<phone>`), per-file
fallback, all verified live incl. returning-guest merge/dedup · one-scan guest download:
probe-domain DNS hijack + pending-download announce + server-side banner on the captive
sheet + kiosk-iPad probe exemption · captive portal survives backend restarts (fresh
pending lookups, proxy retry) · iPad app: connectivity watchdog + fail-fast timeouts +
live-view heartbeat reconnect; iPad-only target; guest flow (selfie → WhatsApp keypad /
Drive opt-in / instant-download QR), photo viewer with pinch zoom, 10 s idle-return with
cancellable countdown + mini live view, auto Wi-Fi join, keep-awake · test data purged
(consent store, Drive folder, sync queue) — clean baseline for the next event.

## Key changes (2026-08-15 session)
Apport disabled (`enabled=0` in `/etc/default/apport`, service stopped + disabled) so crash
dialogs never appear on the kiosk. Trigger: one-off cameraDaemon SIGSEGV in its
`Connect_TimeOut` path (auto-recovered); core dump archived at `~/crash-archive/`.
· Wave-twice gesture (`wave`) added. · `camera-usb-kick` boot service resets the Type-C
controller when the Sony is missing from USB after a reboot (stale PC-Remote session).
· Full multi-agent code review → fixed critical/high + medium + low findings and deployed
  (3 commits on `main`, pushed to GitHub):
  - **watchdog** now restarts the real `photobooth-camera` unit and checks the result
    (was a silent no-op against a nonexistent `photobooth-liveview`).
  - **captive proxy** restricted to a guest-route allowlist — the hotspot no longer
    exposes `/api/login`, `/api/gallery`, `/api/settings`, `/api/capture`, `/api/system/*`.
  - **login** per-IP lockout; **delete_session** hardened (can't rmtree the captures root).
  - **service controls** report the true systemctl status; phantom `photobooth-kiosk` gone.
  - blocking test/OAuth calls moved off the event loop; **model caches** capped at one entry
    + load-locked (OOM guard); **capture pipeline** decodes/encodes once per shot;
    **SyncWorker** snapshots-then-merges (no more mid-upload dict race); numeric settings
    bounds-checked; leaked camera-daemon sockets closed; admin face-zone preview stream
    now stops on tab-switch.
  - low tier: strong refs on fire-and-forget capture/print tasks; FTP connection closed
    in `finally`; live preview skips byte-identical frames (+ removed 3 dead liveview fns);
    `_prune` now also clears a session's thumbnails + face-index entries (no more matches
    to deleted 404s); trigger `stop()` joins threads (fixes webcam "camera in use" restart
    race); `timer.interval_seconds` wired as the real between-shots gap; `_email_last` map
    bounded; native shutdown busy-spin → yielding sleep (source only — needs an on-device
    CrSDK rebuild); control/guest/kiosk UI: direct-download gallery, kiosk preview reconnects
    on clean stream-end, guest re-fetches share options per find; misleading no-op admin
    knobs removed (Sony transfer size, keep-local).
  - Test suite green on-device (80+). Real Sony capture verified through the rewritten
    pipeline (60 MP JPEG, byte-identical no-effects path). Native busy-spin fix still
    awaits a `boothCapture`/daemon rebuild.

## Key changes (2026-08-15 session — guest sharing + iOS app)
- **Gesture worker settings bug fixed**: it could never read the root-owned settings.json
  (PermissionError silently pinned it to `open_palm`, ignoring ALL trigger config). Now
  loads the trigger block from the backend API. Wave tuned (0.4 hand-lengths/swing, 1.5 s
  idle, ~20 fps sampling) and kiosk prompts "Wave 👋 to start!".
- **Consent + dedup engine** (`backend/consent.py`, persisted to `data/consent.json`):
  WhatsApp collect-only opt-in and per-photo Google Drive opt-in; a photo is never
  delivered twice on either channel (group photos upload/send once). New guest endpoints
  (`/api/share/whatsapp`, `/api/share/drive` — captive-allowlisted) + admin send queue
  (`/api/consent/whatsapp/*`, wa.me links, mark-sent) with UI in admin → Sharing. Drive
  excluded from the automatic per-session upload (opt-in only). Guest web page gained the
  opt-in buttons.
- **iOS app built and installed** (see section above): booth screen, guest flow, QR
  self-download, gallery + zoom, PIN admin, auto Wi-Fi join, idle return, keep-awake.
- **Data hygiene**: `faces/find` filters photos whose files were deleted (no 404 matches);
  zip download clamps pre-1980 file timestamps (1969-mtime photos 500'd the whole zip);
  captures hold for NTP sync (no new 1969 sessions); the 5 old `session_19691231_*`
  sessions renamed to `session_20260815_00xx00` with face-index/consent remapped; failed
  captures clean up their empty folder (6 existing empties removed).

## Key changes (2026-07-08 session)
Kiosk fullscreen (wmctrl) · gesture worker + distance tuning · gaze scaffold · OOM fix (zram+swap) · jetson_clocks · 1080p render + drop TensorRT EP · fix intermittent numpy/cv2 face-grouping race · kiosk hide-preview-during-processing · Google Drive (OAuth) + S3 uploads · captive Wi-Fi (AP IP fix, http/https auto-detect, pass-through default).

## Admin / source
- Admin UI: `http://192.168.86.30:8000/admin` (PIN-gated).
- Repo: <https://github.com/renjithrp/jetson-photobooth> (public), branch `main`.
  A dev clone lives on the Jetson at `~/development/jetson-photobooth` — separate from
  the running install at `/opt/photobooth`, which is not a git checkout.
- Deploy method: `./deploy/deploy.sh pb@192.168.86.30` from a dev machine (rsync +
  restart of `photobooth`, `photobooth-gesture`, `photobooth-captive`). Add `-n` for a
  dry run, `--deps` to also refresh the venv. Runtime dirs (`venv/`, `gesture-venv/`,
  `data/`, `models/`, `wheels/`, `certs/`) are excluded and survive `--delete`.
