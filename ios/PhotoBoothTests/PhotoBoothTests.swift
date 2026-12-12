import XCTest
@testable import PhotoBooth

@MainActor
final class BoothAddressTests: XCTestCase {
    func testBareHostGetsBackendPort() {
        XCTAssertEqual(BoothClient.normalized("http://192.168.50.1"), "http://192.168.50.1:8000")
        XCTAssertEqual(BoothClient.normalized("https://booth.local"), "https://booth.local:8000")
    }

    func testExplicitPortIsKept() {
        XCTAssertEqual(BoothClient.normalized("http://10.0.0.7:8000"), "http://10.0.0.7:8000")
        XCTAssertEqual(BoothClient.normalized("http://10.0.0.7:9000"), "http://10.0.0.7:9000")
    }

    func testUnparseableAddressIsLeftAlone() {
        XCTAssertEqual(BoothClient.normalized("not a url"), "not a url")
    }
}

@MainActor
final class BoothStateTests: XCTestCase {
    private func parse(_ json: String) -> BoothState? { BoothState.parse(Data(json.utf8)) }

    func testSessionEvents() {
        XCTAssertEqual(parse(#"{"type":"idle"}"#), .idle)
        XCTAssertEqual(parse(#"{"type":"countdown","value":3,"source":"gesture"}"#), .countdown(3))
        XCTAssertEqual(parse(#"{"type":"capturing","total":2}"#), .capturing(shot: 1, total: 2))
        XCTAssertEqual(parse(#"{"type":"shot","index":2,"total":2}"#), .capturing(shot: 2, total: 2))
        XCTAssertEqual(parse(#"{"type":"processing"}"#), .processing)
        XCTAssertEqual(parse(#"{"type":"review","session":"session_1","images":[]}"#), .review)
        XCTAssertEqual(parse(#"{"type":"cancelled","source":"api"}"#), .cancelled)
        XCTAssertEqual(parse(#"{"type":"error","message":"camera gone"}"#), .error("camera gone"))
    }

    /// Telemetry must not replace the UI state — a hand skeleton arriving mid-review
    /// is not "the booth went idle".
    func testNonStateFramesAreIgnored() {
        XCTAssertNil(parse(#"{"type":"gesture","hand":true}"#))
        XCTAssertNil(parse(#"{"type":"settings"}"#))
        XCTAssertNil(parse(#"{"type":"ping"}"#))
        XCTAssertNil(parse(#"{"type":"something_new"}"#))
        XCTAssertNil(parse("not json"))
        XCTAssertNil(parse(#"{"no_type":1}"#))
    }

    func testOnlyIdleIsInactive() {
        XCTAssertFalse(BoothState.idle.isActive)
        for s: BoothState in [.countdown(2), .capturing(shot: 1, total: 1), .processing,
                              .review, .cancelled, .error("x")] {
            XCTAssertTrue(s.isActive, "\(s)")
        }
    }

    func testCancelOnlyDuringCountdown() {
        XCTAssertTrue(BoothState.countdown(1).canCancel)
        for s: BoothState in [.idle, .capturing(shot: 1, total: 1), .processing, .review] {
            XCTAssertFalse(s.canCancel, "\(s)")
        }
    }
}

@MainActor
final class LoginResultTests: XCTestCase {
    func testStatusMapping() {
        XCTAssertEqual(LoginResult.from(status: 200, body: nil), .ok)
        XCTAssertEqual(LoginResult.from(status: 401, body: nil), .wrongPIN)
        XCTAssertEqual(LoginResult.from(status: nil, body: nil), .unreachable)
        XCTAssertEqual(LoginResult.from(status: 500, body: nil), .unreachable)
    }

    func testLockoutCarriesTheBoothsWaitTime() {
        let body = Data(#"{"detail":"too many attempts — wait 42s"}"#.utf8)
        let r = LoginResult.from(status: 429, body: body)
        XCTAssertEqual(r, .lockedOut("too many attempts — wait 42s"))
        XCTAssertEqual(r.message, "Too many attempts — wait 42s.")
    }

    func testEveryFailureHasAMessage() {
        XCTAssertNil(LoginResult.ok.message)
        XCTAssertNotNil(LoginResult.wrongPIN.message)
        XCTAssertNotNil(LoginResult.unreachable.message)
    }
}

@MainActor
final class SyncPlanTests: XCTestCase {
    func testFirstRunAdoptsTheBacklogWhateverItsSize() {
        let small = SyncPlan.plan(onBooth: ["a", "b"], saved: [], baselineDone: false)
        XCTAssertEqual(small.fetch, [])
        XCTAssertEqual(small.remember, ["a", "b"])
        let big = (0..<100).map { "p\($0)" }
        XCTAssertEqual(SyncPlan.plan(onBooth: big, saved: [], baselineDone: false).fetch, [])
    }

    func testOnlyNewPhotosAreFetched() {
        let r = SyncPlan.plan(onBooth: ["new", "old"], saved: ["old"], baselineDone: true)
        XCTAssertEqual(r.fetch, ["new"])
        XCTAssertEqual(r.remember, ["old"])
    }

    func testDeletedPhotosAreForgotten() {
        let r = SyncPlan.plan(onBooth: ["kept"], saved: ["kept", "deleted1", "deleted2"],
                              baselineDone: true)
        XCTAssertEqual(r.fetch, [])
        XCTAssertEqual(r.remember, ["kept"])
    }

    /// After the baseline, an empty saved list means "nothing saved yet", not
    /// "first run" — everything on the booth is new.
    func testEmptySavedListAfterBaselineStillSyncs() {
        let r = SyncPlan.plan(onBooth: ["a", "b"], saved: [], baselineDone: true)
        XCTAssertEqual(r.fetch, ["a", "b"])
    }

    func testPerCycleCap() {
        let many = (0..<50).map { "p\($0)" }
        let r = SyncPlan.plan(onBooth: many, saved: [], baselineDone: true, perCycle: 30)
        XCTAssertEqual(r.fetch, Array(many.prefix(30)))
    }
}

@MainActor
final class GuestQRTests: XCTestCase {
    func testShortLinkMakesAQRCode() {
        let img = QRStepsView.qrCode(from: "http://192.168.50.1/d")
        XCTAssertNotNil(img)
        XCTAssertGreaterThan(img?.size.width ?? 0, 100)
    }

    func testDataURIDecoding() {
        XCTAssertNil(QRStepsView.decode(nil))
        XCTAssertNil(QRStepsView.decode("http://example/qr.png"))
        XCTAssertNil(QRStepsView.decode("data:image/png;base64,not-base64!"))
        // 1x1 transparent PNG
        let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
        XCTAssertNotNil(QRStepsView.decode("data:image/png;base64," + png))
    }

    /// Only a phone that joined AFTER the QR appeared advances the screen; the
    /// iPad's own earlier join, or a staff phone, must not.
    func testJoinDetection() {
        XCTAssertTrue(QRStepsView.joinedSinceOpen(ages: [3], onScreen: 10))
        XCTAssertFalse(QRStepsView.joinedSinceOpen(ages: [40], onScreen: 10))
        XCTAssertTrue(QRStepsView.joinedSinceOpen(ages: [400, 2], onScreen: 10))
        XCTAssertFalse(QRStepsView.joinedSinceOpen(ages: [], onScreen: 10))
    }
}

@MainActor
final class AutoJoinPolicyTests: XCTestCase {
    private let t0 = Date(timeIntervalSince1970: 1_000_000)

    func testFirstAttemptIsAllowed() {
        XCTAssertTrue(AutoJoinPolicy().shouldAttempt(now: t0))
    }

    /// The bug: with the booth Wi-Fi out of range the join was retried on every
    /// activation and every 12s, re-raising the system alert each time.
    func testStopsAfterTwoFailures() {
        var p = AutoJoinPolicy()
        p.recordAttempt(now: t0); p.recordFailure(userDenied: false)
        XCTAssertFalse(p.shouldAttempt(now: t0.addingTimeInterval(12)), "not 12s later")
        XCTAssertTrue(p.shouldAttempt(now: t0.addingTimeInterval(61)), "one more after a minute")
        p.recordAttempt(now: t0.addingTimeInterval(61)); p.recordFailure(userDenied: false)
        XCTAssertFalse(p.shouldAttempt(now: t0.addingTimeInterval(3600)), "then never on its own")
    }

    func testCancellingThePromptStopsImmediately() {
        var p = AutoJoinPolicy()
        p.recordAttempt(now: t0); p.recordFailure(userDenied: true)
        XCTAssertFalse(p.shouldAttempt(now: t0.addingTimeInterval(3600)))
    }

    func testAnAttemptInFlightBlocksAnother() {
        var p = AutoJoinPolicy()
        p.recordAttempt(now: t0)
        XCTAssertFalse(p.shouldAttempt(now: t0.addingTimeInterval(5)))
    }

    func testReachingTheBoothStartsOver() {
        var p = AutoJoinPolicy()
        p.recordAttempt(now: t0); p.recordFailure(userDenied: true)
        p.recordReachable()
        XCTAssertTrue(p.shouldAttempt(now: t0.addingTimeInterval(61)))
    }

    func testManualReconnectStartsOverAtOnce() {
        var p = AutoJoinPolicy()
        p.recordAttempt(now: t0); p.recordFailure(userDenied: true)
        p.reset()
        XCTAssertTrue(p.shouldAttempt(now: t0.addingTimeInterval(1)))
    }
}
