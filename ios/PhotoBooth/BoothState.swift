import Foundation

/// What the booth is doing right now, as pushed over its `/ws` event stream — the
/// same events that drive the web kiosk's layers (backend/capture_service.py).
///
/// The app used to learn this by polling /api/system/info every ~12s, so a capture
/// started by a gesture or the remote showed no countdown here and left the shutter
/// looking idle until the next poll.
enum BoothState: Equatable {
    case idle
    case countdown(Int)
    case capturing(shot: Int, total: Int)
    case processing
    case review
    case cancelled
    case error(String)

    /// A session holds the booth from the first countdown tick until it publishes
    /// "idle" again (that includes the review and the short cancelled/error holds).
    var isActive: Bool { self != .idle }

    /// The booth only honours a cancel while it is still counting down; once the
    /// shutter is committed /api/capture/cancel is a no-op.
    var canCancel: Bool {
        if case .countdown = self { return true }
        return false
    }

    /// Decode one websocket frame. Returns nil for frames that aren't UI states
    /// (gesture telemetry, settings notifications, pings, anything unknown), so the
    /// caller keeps the state it has.
    /// The capture ID carried by a review event ("session_20261212_143015_01"), used
    /// only for the booth's latency log. Nil for other events and older booths.
    static func captureID(_ data: Data) -> String? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              obj["type"] as? String == "review" else { return nil }
        return obj["capture_id"] as? String
    }

    /// "session_20261212_143015_01" -> "session_20261212_143015" (drops the shot number).
    static func session(ofCaptureID id: String) -> String? {
        guard let cut = id.lastIndex(of: "_"), cut > id.startIndex else { return nil }
        return String(id[..<cut])
    }

    static func parse(_ data: Data) -> BoothState? {
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = obj["type"] as? String else { return nil }
        func int(_ key: String) -> Int? { (obj[key] as? NSNumber)?.intValue }
        switch type {
        case "idle":       return .idle
        case "countdown":  return .countdown(int("value") ?? 0)
        case "capturing":  return .capturing(shot: 1, total: max(1, int("total") ?? 1))
        case "shot":       return .capturing(shot: max(1, int("index") ?? 1),
                                             total: max(1, int("total") ?? 1))
        case "processing": return .processing
        case "review":     return .review
        case "cancelled":  return .cancelled
        case "error":      return .error(obj["message"] as? String ?? "")
        default:           return nil
        }
    }
}

/// Outcome of pressing the shutter.
enum TriggerResult: Equatable { case started, busy, unreachable }

/// Outcome of an admin PIN attempt. The gate used to show nothing at all for a
/// wrong PIN, and couldn't tell that apart from a lockout or an unreachable booth.
enum LoginResult: Equatable {
    case ok
    case wrongPIN
    case lockedOut(String)      // the booth's own "too many attempts — wait 42s"
    case unreachable

    static func from(status: Int?, body: Data?) -> LoginResult {
        switch status {
        case 200: return .ok
        case 401: return .wrongPIN
        case 429:
            let detail = body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }?["detail"] as? String
            return .lockedOut(detail ?? "too many attempts — wait a minute")
        default:  return .unreachable
        }
    }

    var message: String? {
        switch self {
        case .ok:                return nil
        case .wrongPIN:          return "Wrong PIN — try again."
        case .lockedOut(let d):  return d.prefix(1).uppercased() + d.dropFirst() + "."
        case .unreachable:       return "Couldn't reach the booth to check the PIN."
        }
    }
}

/// Which photos the auto-save should fetch, and what to remember afterwards.
/// Pure so it can be tested without a booth or a photo library.
enum SyncPlan {
    /// - Parameters:
    ///   - onBooth: every photo currently on the booth, newest first.
    ///   - saved: paths already saved (or adopted as backlog) on earlier runs.
    ///   - baselineDone: false only on the very first successful sync of an install.
    /// - Returns: `fetch` — photos to save now; `remember` — the saved set to persist
    ///   before fetching (the caller adds each photo as it lands).
    static func plan(onBooth: [String], saved: Set<String>, baselineDone: Bool,
                     perCycle: Int = 30) -> (fetch: [String], remember: Set<String>) {
        // First sync on a booth that already has photos: adopt them all as "seen"
        // rather than dumping an old event into the iPad's library. (This used to
        // apply only above 30 photos, and was re-evaluated whenever the saved set
        // happened to be empty.)
        guard baselineDone else { return ([], Set(onBooth)) }
        // Forget paths the booth no longer has — session names are timestamps and
        // never recur, so remembering them forever only grew UserDefaults.
        let live = saved.intersection(onBooth)
        let fresh = onBooth.filter { !live.contains($0) }
        return (Array(fresh.prefix(perCycle)), live)
    }
}

/// Rations AUTOMATIC attempts to join the booth hotspot.
///
/// Each failed attempt costs the user a system alert they have to dismiss, so the
/// app may only volunteer a couple before going quiet: two tries at least a minute
/// apart, and none at all once the person has declined the join prompt. It starts
/// again when the booth is reached (iOS re-joins a saved network by itself once it
/// is back in range) or when someone asks for it with Reconnect.
struct AutoJoinPolicy {
    static let maxAttempts = 2
    static let minGap: TimeInterval = 60

    private(set) var failures = 0
    private(set) var lastAttempt: Date = .distantPast

    func shouldAttempt(now: Date) -> Bool {
        failures < Self.maxAttempts && now.timeIntervalSince(lastAttempt) >= Self.minGap
    }

    mutating func recordAttempt(now: Date) { lastAttempt = now }

    mutating func recordFailure(userDenied: Bool) {
        failures = userDenied ? Self.maxAttempts : failures + 1
    }

    /// The booth answered: whatever went wrong before is over.
    mutating func recordReachable() { failures = 0 }

    /// Someone explicitly asked to reconnect.
    mutating func reset() { failures = 0; lastAttempt = .distantPast }
}
