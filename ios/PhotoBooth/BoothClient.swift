import Foundation
import SwiftUI

/// Talks to the PhotoBooth backend (FastAPI on the Jetson). One instance is shared
/// through the environment. The booth serves HTTP (or self-signed HTTPS) on the LAN,
/// so the URLSession delegate trusts the configured booth host — see README for the
/// required Info.plist App Transport Security exception.
///
/// Endpoints mirror backend/main.py exactly:
///   GET  /api/system/info            – health/status
///   GET  /api/preview/stream         – MJPEG live view (rendered by LiveView's WKWebView)
///   POST /api/capture                – trigger a session (+ /api/capture/cancel)
///   WS   /ws                         – live state events (countdown, capturing, review…)
///   POST /api/faces/find (multipart) – find-my-photos by selfie
///   GET  /api/share/options          – which share options are enabled
///   POST /api/share/whatsapp         – leave a number for WhatsApp delivery
///   POST /api/share/drive            – opt photos in for Google Drive
///   POST /api/login {pin}            – admin login (sets the session cookie)
///   POST /api/logout                 – drop the session cookie
///   GET  /api/auth/check             – is the session still valid
///   GET  /api/consent/whatsapp/pending, POST /api/consent/whatsapp/sent (admin)
@MainActor
final class BoothClient: ObservableObject {
    @AppStorage("boothBaseURL") var baseURL: String = "http://192.168.50.1:8000"
    // Auto-join the booth hotspot on launch (defaults match the booth's guest AP).
    @AppStorage("wifiAuto") var wifiAuto: Bool = true
    @AppStorage("wifiSSID") var wifiSSID: String = "PhotoBooth"
    @AppStorage("wifiPass") var wifiPass: String = "booth1234"

    @Published var wifiMessage: String?
    @Published var status: SystemInfo?
    @Published var options: ShareOptions = .init()
    @Published var isAdmin = false
    @Published var lastError: String?
    /// Live booth state from the /ws event stream (see BoothState).
    @Published var live: BoothState = .idle
    /// False while the event stream is down — callers fall back to polling `status`.
    @Published var liveConnected = false
    /// Bumped each time a session finishes with new photos (review event).
    @Published var captureCount = 0
    /// The capture announced by the last review event, until this iPad has reported
    /// showing it (see `reportDisplayed`).
    private var reviewCaptureID: String?
    private var reviewReceived = Date()

    /// Is a capture session running? Live state when we have it, else the last poll.
    var sessionActive: Bool { liveConnected ? live.isActive : (status?.busy ?? false) }

    // MARK: - kiosk lock
    /// The iPad faces guests, so the gallery (every guest's photos) and the setup
    /// screens ask for the admin PIN. An unlock lasts a few minutes of staff use and
    /// then lapses on its own — the admin cookie lives for days, so `isAdmin` alone
    /// would leave the kiosk open to the next guest.
    @AppStorage("kioskLock") var kioskLock: Bool = true
    @Published private(set) var unlockedUntil: Date = .distantPast
    static let unlockSeconds: TimeInterval = 300

    var kioskUnlocked: Bool { !kioskLock || unlockedUntil > Date() }
    func lockKiosk() { unlockedUntil = .distantPast }
    private func unlockKiosk() { unlockedUntil = Date().addingTimeInterval(Self.unlockSeconds) }

    private lazy var session: URLSession = {
        let cfg = URLSessionConfiguration.default
        cfg.httpCookieStorage = .shared          // keep the admin session cookie
        // Fail fast instead of hanging: waitsForConnectivity once wedged the whole
        // watchdog loop on stale keep-alive sockets after a booth restart ("No booth"
        // forever while the stream kept playing). The watchdog owns recovery.
        cfg.waitsForConnectivity = false
        cfg.timeoutIntervalForRequest = 10
        cfg.timeoutIntervalForResource = 60      // room for selfie uploads over Wi-Fi
        return URLSession(configuration: cfg, delegate: TrustDelegate(), delegateQueue: nil)
    }()

    /// The operator app talks to the backend on :8000 (full API). The booth's captive
    /// portal on :80 only exposes guest routes, so a bare host (no port) is normalized
    /// to :8000 — otherwise live view / trigger / admin / status all 404.
    static func normalized(_ base: String) -> String {
        guard let u = URL(string: base) else { return base }
        if u.port == nil, let h = u.host {
            return "\(u.scheme ?? "http")://\(h):8000"
        }
        return base
    }

    private var effectiveBase: String { Self.normalized(baseURL) }

    func url(_ path: String) -> URL { URL(string: effectiveBase + path)! }

    // MARK: - wi-fi
    private var autoJoin = AutoJoinPolicy()
    private var joining = false

    /// Reach the booth, joining its hotspot if needed, then refresh. Called on launch,
    /// on return from the background, and by the ⋯ menu's Reconnect (`manual`).
    ///
    /// A join that can't complete makes iOS show a system alert, and this used to
    /// run on every activation — including the one caused by dismissing that very
    /// alert — as well as every 12s from the watchdog. With the booth Wi-Fi out of
    /// range the alert came straight back each time it was cancelled and the app
    /// could not be used or left. Now: no join at all when the booth already
    /// answers, automatic joins are rationed (AutoJoinPolicy), and only an explicit
    /// Reconnect always tries.
    func connectAndRefresh(manual: Bool = false) async {
        if manual { autoJoin.reset() }
        if await probe(baseURL) {
            autoJoin.recordReachable()
            wifiMessage = nil
        } else {
            await joinHotspotIfAllowed(manual: manual)
        }
        await refresh()
    }

    private func joinHotspotIfAllowed(manual: Bool) async {
        guard wifiAuto, !joining else { return }
        guard manual || autoJoin.shouldAttempt(now: Date()) else {
            wifiMessage = "Not on the booth Wi-Fi — use Reconnect to try again."
            return
        }
        joining = true
        defer { joining = false }
        autoJoin.recordAttempt(now: Date())
        wifiMessage = "Connecting to \(wifiSSID)…"
        if let failure = await WiFiManager.join(ssid: wifiSSID, passphrase: wifiPass) {
            autoJoin.recordFailure(userDenied: failure.userDenied)
            wifiMessage = "Wi-Fi: \(failure.message)"
        } else {
            wifiMessage = nil
        }
    }

    // MARK: - connectivity watchdog
    private var watchdogTask: Task<Void, Never>?

    /// Every ~12s: if the booth stops answering, re-probe — the stored address first,
    /// then the default hotspot address (in case the stored one points at a network
    /// the iPad is no longer on) — and re-join the hotspot if the join ration allows.
    /// iOS re-joins the saved hotspot by itself when it comes back in range, so the
    /// probes alone recover the usual case without any alert.
    func startWatchdog() {
        watchdogTask?.cancel()
        watchdogTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(12))
                guard let self, !Task.isCancelled else { return }
                if await self.probe(self.baseURL) {
                    self.autoJoin.recordReachable()
                    await self.refresh()
                    continue
                }
                await self.joinHotspotIfAllowed(manual: false)
                for candidate in [self.baseURL, "http://192.168.50.1:8000"] {
                    if await self.probe(candidate) {
                        if candidate != self.baseURL { self.baseURL = candidate }
                        self.autoJoin.recordReachable()
                        break
                    }
                }
                await self.refresh()
            }
        }
    }

    /// Short-timeout reachability check (separate session: no connectivity-waiting).
    private lazy var probeSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 3
        cfg.timeoutIntervalForResource = 4
        cfg.waitsForConnectivity = false
        return URLSession(configuration: cfg, delegate: TrustDelegate(), delegateQueue: nil)
    }()

    /// Also used by Settings to check a typed-in address before saving it.
    func probe(_ base: String) async -> Bool {
        guard let u = URL(string: Self.normalized(base) + "/api/system/info") else { return false }
        guard let (_, resp) = try? await probeSession.data(from: u) else { return false }
        return (resp as? HTTPURLResponse)?.statusCode == 200
    }

    // MARK: - live event stream
    private var liveTask: Task<Void, Never>?

    /// The event socket idles for minutes between captures, so it needs its own
    /// session: the API session's 10s request timeout would tear it down. Liveness
    /// is checked with pings instead.
    private lazy var liveSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.waitsForConnectivity = false
        cfg.timeoutIntervalForRequest = 24 * 3600
        cfg.timeoutIntervalForResource = 7 * 24 * 3600
        return URLSession(configuration: cfg, delegate: TrustDelegate(), delegateQueue: nil)
    }()

    private var liveURL: URL? {
        guard var c = URLComponents(string: effectiveBase) else { return nil }
        c.scheme = (c.scheme == "https") ? "wss" : "ws"
        c.path = "/ws"
        return c.url
    }

    /// Follow the booth's /ws stream for as long as the app runs, reconnecting
    /// after any drop (booth restart, Wi-Fi change, address change in Settings).
    func startLiveEvents() {
        liveTask?.cancel()
        liveTask = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.runLiveConnection()
                if self.liveConnected {
                    self.liveConnected = false
                    await self.refresh()          // polling takes over until we're back
                }
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }

    private func runLiveConnection() async {
        guard let u = liveURL else { return }
        let base = effectiveBase
        let ws = liveSession.webSocketTask(with: u)
        ws.resume()
        defer { ws.cancel(with: .goingAway, reason: nil) }

        // Ping every 10s: a booth that vanished without closing the socket (power
        // cut, Wi-Fi drop) would otherwise leave us "connected" to nothing. Also
        // notices the booth address being changed and reconnects to the new one.
        let pinger = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(10))
                if Task.isCancelled { return }
                let alive = await Self.ping(ws)
                let moved = self?.effectiveBase != base
                if !alive || moved { ws.cancel(with: .goingAway, reason: nil); return }
            }
        }
        defer { pinger.cancel() }

        while !Task.isCancelled {
            guard let msg = try? await ws.receive() else { return }
            let data: Data
            switch msg {
            case .string(let s): data = Data(s.utf8)
            case .data(let d):   data = d
            @unknown default:    continue
            }
            // The booth sends its current state as the first frame, so receiving
            // anything at all means the stream is genuinely up.
            if !liveConnected { liveConnected = true }
            guard let state = BoothState.parse(data), state != live else { continue }
            live = state
            if state == .review {
                // remember which capture this is, for the latency log
                reviewCaptureID = BoothState.captureID(data)
                reviewReceived = Date()
                captureCount += 1
            }
            if state == .idle { await refresh() }
        }
    }

    /// One ping/pong round trip, false if the pong didn't come back within 5s.
    private static func ping(_ ws: URLSessionWebSocketTask) async -> Bool {
        await withCheckedContinuation { (c: CheckedContinuation<Bool, Never>) in
            let once = OnceFlag()
            ws.sendPing { err in if once.claim() { c.resume(returning: err == nil) } }
            DispatchQueue.global().asyncAfter(deadline: .now() + 5) {
                if once.claim() { c.resume(returning: false) }
            }
        }
    }

    // MARK: - status / options
    func refresh() async {
        async let s: SystemInfo? = get("/api/system/info")
        async let o: ShareOptions? = get("/api/share/options")
        status = await s
        if let o = await o { options = o }
    }

    // MARK: - capture
    /// Start a session. "busy" (someone else already started one) is a different
    /// answer from "the booth didn't reply", and the shutter says which.
    func trigger() async -> TriggerResult {
        struct R: Decodable { let ok: Bool }
        guard let r: R = await post("/api/capture", body: [String: String]()) else { return .unreachable }
        return r.ok ? .started : .busy
    }

    /// Abort a session that is still counting down.
    func cancelCapture() async -> Bool {
        struct R: Decodable { let ok: Bool }
        return (await post("/api/capture/cancel", body: [String: String]()) as R?)?.ok ?? false
    }

    // MARK: - focus
    /// Trigger camera autofocus (same as the web control page's Focus button).
    func focus() async -> Bool {
        struct R: Decodable { var ok: Bool? = nil }
        return (await post("/api/focus", body: [String: String]()) as R?)?.ok ?? false
    }

    // MARK: - gesture trigger tuning (admin)
    // MARK: - camera exposure (admin)
    func exposure() async -> ExposureState? { await get("/api/camera/exposure") }

    func setExposure(_ prop: String, _ value: Int) async -> ExposureState? {
        struct Body: Encodable { let prop: String; let value: Int }
        return await post("/api/camera/exposure", body: Body(prop: prop, value: value))
    }

    // MARK: - auto-tune sharpness (admin)
    private struct Empty: Encodable {}
    func autotune() async -> AutoTuneState? { await get("/api/camera/autotune") }
    func autotuneStart() async -> AutoTuneState? { await post("/api/camera/autotune", body: Empty()) }
    func autotuneCancel() async -> AutoTuneState? { await post("/api/camera/autotune/cancel", body: Empty()) }
    func autotuneRestore() async -> AutoTuneState? { await post("/api/camera/autotune/restore", body: Empty()) }

    func triggerConfig() async -> TriggerConfig? {
        struct S: Decodable { let trigger: TriggerConfig }
        return (await get("/api/settings") as S?)?.trigger
    }

    /// PUT the trigger block (deep-merged server-side). Requires the admin session
    /// cookie (login(pin:)). The gesture worker hot-reloads it within ~3s.
    func saveTrigger(_ t: TriggerConfig) async -> Bool {
        struct Body: Encodable { let trigger: TriggerConfig }
        var req = URLRequest(url: url("/api/settings"))
        req.httpMethod = "PUT"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONEncoder().encode(Body(trigger: t))
        guard let (_, resp) = try? await session.data(for: req) else { return false }
        return (resp as? HTTPURLResponse)?.statusCode == 200
    }

    // MARK: - wifi info (QR self-download flow)
    func wifiInfo() async -> WifiInfo? { await get("/api/wifi/info") }

    // MARK: - latency log
    /// Tell the booth that the newest photo's thumbnail is now on this screen. The
    /// booth logs when the message arrives; `client_ms` is this iPad's own measure
    /// from the review event to the image appearing. Sent once per capture, and only
    /// when the image shown really is that capture's.
    func reportDisplayed(thumb: String) {
        guard let id = reviewCaptureID,
              let session = BoothState.session(ofCaptureID: id),
              thumb.contains("/\(session)/") else { return }
        reviewCaptureID = nil
        let ms = Int(Date().timeIntervalSince(reviewReceived) * 1000)
        Task {
            let _: OkResult? = await post("/api/perf/displayed",
                                          body: DisplayedReport(capture_id: id, client: "ipad",
                                                                client_ms: ms))
        }
    }

    // MARK: - gallery
    /// All photos on the booth, newest session first (real files only — no deleted).
    /// Newest capture session first, or nil if the booth could not be reached.
    ///
    /// The nil matters: collapsing a failed request to an empty list made an
    /// unreachable booth render as "No photos yet", which reads as "the booth took
    /// no pictures" — the opposite of the truth, and it hid real outages.
    func gallerySessions() async -> [GallerySession]? {
        guard let sessions: [GallerySession] = await get("/api/gallery") else { return nil }
        return sessions.sorted { $0.mtime > $1.mtime }
    }

    func gallery() async -> [String] {
        (await gallerySessions() ?? []).flatMap { $0.images }
    }

    /// Seconds since each phone currently associated to the hotspot joined, or nil
    /// if the booth didn't answer.
    func hotspotGuestAges() async -> [Int]? {
        struct Device: Decodable { let id: String; let seconds: Int }
        struct R: Decodable { let devices: [Device] }
        return (await get("/api/hotspot/guests") as R?)?.devices.map(\.seconds)
    }

    /// Permanently delete photos from the booth. Admin-only server-side, so this
    /// fails with the session cookie missing — the caller checks isAdmin first.
    func deletePhotos(_ photos: [String]) async -> OkResult {
        (await post("/api/gallery/delete", body: ["photos": photos]) as OkResult?)
            ?? OkResult(ok: false, error: "Couldn't reach the booth.")
    }

    /// Fetch photos full-res into a temp dir, keeping their .JPG names so AirDrop
    /// and Files deliver real image files. `progress` reports 1-based completion.
    func downloadToTemp(_ paths: [String],
                        progress: @MainActor (Int, Int) -> Void = { _, _ in }) async -> [URL] {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("booth-share", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        var files: [URL] = []
        for (i, p) in paths.enumerated() {
            progress(i + 1, paths.count)
            guard let data = await photoData(p) else { continue }
            let f = dir.appendingPathComponent((p as NSString).lastPathComponent)
            if (try? data.write(to: f)) != nil { files.append(f) }
        }
        return files
    }

    /// Full-res bytes of one photo, or nil. Goes through the booth session (not
    /// URLSession.shared) so it works when the booth serves self-signed HTTPS.
    func photoData(_ path: String) async -> Data? {
        guard let (data, resp) = try? await session.data(from: url(path)),
              (resp as? HTTPURLResponse)?.statusCode == 200 else { return nil }
        return data
    }

    // MARK: - find my photos
    func findPhotos(selfieJPEG: Data) async -> FindResult {
        var req = URLRequest(url: url("/api/faces/find"))
        req.httpMethod = "POST"
        let boundary = "Boundary-\(UUID().uuidString)"
        req.setValue("multipart/form-data; boundary=\(boundary)", forHTTPHeaderField: "Content-Type")
        var body = Data()
        body.append("--\(boundary)\r\n".data(using: .utf8)!)
        body.append("Content-Disposition: form-data; name=\"selfie\"; filename=\"selfie.jpg\"\r\n".data(using: .utf8)!)
        body.append("Content-Type: image/jpeg\r\n\r\n".data(using: .utf8)!)
        body.append(selfieJPEG)
        body.append("\r\n--\(boundary)--\r\n".data(using: .utf8)!)
        req.httpBody = body
        do {
            let (data, _) = try await session.data(for: req)
            return try JSONDecoder().decode(FindResult.self, from: data)
        } catch {
            // Guests read this. The system's wording ("The request timed out.",
            // "The data couldn't be read because it is missing.") means nothing to
            // them; the booth's own messages still come through in `error` above.
            lastError = error.localizedDescription
            return FindResult(matched: false, photos: nil,
                              error: "Couldn't reach the booth — please try again.")
        }
    }

    // MARK: - guest opt-ins
    private struct WhatsappReq: Encodable { let phone: String; let photos: [String] }
    private struct PhotosReq: Encodable { let photos: [String] }

    func whatsappOptin(phone: String, photos: [String]) async -> OptinResult {
        (await post("/api/share/whatsapp", body: WhatsappReq(phone: phone, photos: photos)) as OptinResult?)
            ?? OptinResult(ok: false, error: "network error")
    }

    func driveOptin(photos: [String]) async -> OptinResult {
        (await post("/api/share/drive", body: PhotosReq(photos: photos)) as OptinResult?)
            ?? OptinResult(ok: false, error: "network error")
    }

    /// Announce a guest's selected photos as a "pending download": after they join
    /// the hotspot via the Wi-Fi QR, the captive popup opens /booth showing a
    /// direct download button — no second QR scan needed.
    func announceDownload(photos: [String]) async {
        struct R: Decodable { let ok: Bool }
        _ = await post("/api/download/announce", body: PhotosReq(photos: photos)) as R?
    }

    // MARK: - system status / service control (admin)
    func networkStatus() async -> NetworkStatus? { await get("/api/network/status") }

    func serviceStates() async -> [String: String] {
        (await get("/api/system/services") as [String: String]?) ?? [:]
    }

    func serviceAction(_ service: String, _ action: String) async -> OkResult {
        (await post("/api/system/service", body: ["service": service, "action": action]) as OkResult?)
            ?? OkResult(ok: false, error: "network error")
    }

    // MARK: - booth upstream Wi-Fi (admin)
    func wifiScan() async -> [WifiNet] { (await get("/api/wifi/scan") as [WifiNet]?) ?? [] }

    func wifiConnect(ssid: String, password: String) async -> OkResult {
        (await post("/api/wifi/connect", body: ["ssid": ssid, "password": password]) as OkResult?)
            ?? OkResult(ok: false, error: "network error")
    }

    func wifiForget(ssid: String) async -> OkResult {
        (await post("/api/wifi/forget", body: ["ssid": ssid]) as OkResult?)
            ?? OkResult(ok: false, error: "network error")
    }

    // MARK: - admin
    func login(pin: String) async -> LoginResult {
        var req = URLRequest(url: url("/api/login"))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONEncoder().encode(["pin": pin])
        let reply = try? await session.data(for: req)
        let result = LoginResult.from(status: (reply?.1 as? HTTPURLResponse)?.statusCode,
                                      body: reply?.0)
        if result == .ok { isAdmin = true; unlockKiosk() }
        return result
    }

    /// Really log out. This used to only flip `isAdmin` locally: the session cookie
    /// stayed, so the next launch's checkAuth() quietly restored admin.
    func logout() async {
        struct R: Decodable { let ok: Bool }
        _ = await post("/api/logout", body: [String: String]()) as R?
        // Drop the cookie ourselves too, in case the booth was unreachable.
        let jar = HTTPCookieStorage.shared
        for c in jar.cookies(for: url("/")) ?? [] { jar.deleteCookie(c) }
        isAdmin = false
        lockKiosk()
    }

    func checkAuth() async {
        struct R: Decodable { let ok: Bool }
        isAdmin = (await get("/api/auth/check") as R?)?.ok ?? false
    }

    func whatsappPending() async -> [PendingRecipient] {
        (await get("/api/consent/whatsapp/pending") as PendingResponse?)?.pending ?? []
    }

    func markSent(phone: String) async -> Bool {
        struct R: Decodable { let ok: Bool }
        return (await post("/api/consent/whatsapp/sent", body: ["phone": phone]) as R?)?.ok ?? false
    }

    // MARK: - low-level helpers
    private func get<T: Decodable>(_ path: String) async -> T? {
        do {
            let (data, _) = try await session.data(from: url(path))
            return try JSONDecoder().decode(T.self, from: data)
        } catch { lastError = error.localizedDescription; return nil }
    }

    private func post<T: Decodable>(_ path: String, body: any Encodable) async -> T? {
        var req = URLRequest(url: url(path))
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONEncoder().encode(AnyEncodable(body))
        do {
            let (data, _) = try await session.data(for: req)
            return try JSONDecoder().decode(T.self, from: data)
        } catch { lastError = error.localizedDescription; return nil }
    }
}

/// Trusts the booth's self-signed cert / plain HTTP on the LAN host ONLY.
/// This is a deliberate LAN-appliance exception, not a general TLS bypass.
///
/// The host is read from the stored address at challenge time. It used to be captured
/// when the session was first created, so after the address changed (Settings, or the
/// watchdog falling back to the hotspot) the old host stayed trusted until relaunch
/// and the new one was not.
final class TrustDelegate: NSObject, URLSessionDelegate {
    static var boothHost: String {
        let base = UserDefaults.standard.string(forKey: "boothBaseURL") ?? "http://192.168.50.1:8000"
        return URL(string: base)?.host ?? ""
    }
    func urlSession(_ s: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        if challenge.protectionSpace.host == Self.boothHost,
           let trust = challenge.protectionSpace.serverTrust {
            completionHandler(.useCredential, URLCredential(trust: trust))
        } else {
            completionHandler(.performDefaultHandling, nil)
        }
    }
}

/// Session for photo bytes fetched outside BoothClient (the zoomable viewer), with
/// the same booth-host trust as the API session.
enum BoothImages {
    static let session: URLSession = {
        let cfg = URLSessionConfiguration.default
        cfg.waitsForConnectivity = false
        cfg.timeoutIntervalForRequest = 15
        return URLSession(configuration: cfg, delegate: TrustDelegate(), delegateQueue: nil)
    }()
}

/// Lets exactly one of two racing callbacks win.
private final class OnceFlag: @unchecked Sendable {
    private let lock = NSLock()
    private var claimed = false
    func claim() -> Bool {
        lock.lock(); defer { lock.unlock() }
        if claimed { return false }
        claimed = true
        return true
    }
}

/// Type-erased Encodable so `post` can take a heterogeneous JSON body.
private struct AnyEncodable: Encodable {
    let value: any Encodable
    init(_ v: any Encodable) { value = v }
    func encode(to encoder: Encoder) throws { try value.encode(to: encoder) }
}

/// Downloaded files awaiting the iOS share sheet. Shared by the gallery and the
/// full-screen viewer so both present the same sheet.
struct TempFiles: Identifiable {
    let id = UUID()
    let urls: [URL]
}

/// Body of POST /api/perf/displayed.
struct DisplayedReport: Encodable {
    let capture_id: String
    let client: String
    let client_ms: Int
}
