import SwiftUI
import UIKit

/// Full-screen, camera-app style booth screen: live preview edge to edge, a round
/// shutter on the right, a ⋯ menu (Admin / Settings) top-right, a gallery button
/// bottom-left, and a big "Get your photos" guest call-to-action bottom-center.
/// The screen never auto-locks while the app is frontmost (kiosk).
struct BoothView: View {
    @EnvironmentObject var booth: BoothClient
    @Environment(\.scenePhase) private var scenePhase
    @State private var showGuest = false
    @State private var showGallery = false
    @State private var showAdmin = false
    @State private var showSettings = false
    @State private var showTune = false
    @State private var showExposure = false
    @State private var showSlideshow = false
    @State private var lastActivity = Date() // last touch / session / screen change
    @AppStorage("slideshowOn") private var slideshowOn = true
    @AppStorage("slideshowDelay") private var slideshowDelay = 60
    @State private var triggering = false
    @State private var recentThumb: String?
    @State private var liveReload = 0        // bump to force the MJPEG stream to reconnect
    @State private var focusing = false      // tap-to-focus reticle is showing
    @State private var toast: ToastMessage?  // reconnect / capture feedback
    @State private var wasBackgrounded = false
    @State private var pinFor: Locked?       // screen waiting behind the PIN prompt
    @State private var afterPin: Locked?     // …and the one to open once it's accepted

    /// Screens behind the kiosk lock (see BoothClient.kioskLock).
    enum Locked: String, Identifiable {
        case gallery, tune, exposure, admin, settings
        var id: String { rawValue }
        var title: String {
            switch self {
            case .gallery:  return "the photo gallery"
            case .tune:     return "gesture tuning"
            case .exposure: return "camera exposure"
            case .admin:    return "booth admin"
            case .settings: return "app settings"
            }
        }
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            LiveView(url: booth.url("/api/preview/stream"), reloadID: liveReload).ignoresSafeArea()
                .contentShape(Rectangle())
                .onTapGesture { Task { await focusTap() } }   // tap anywhere = autofocus

            // camera-app style focus reticle while the lens locks
            if focusing {
                RoundedRectangle(cornerRadius: 10)
                    .stroke(.yellow, lineWidth: 3)
                    .frame(width: 96, height: 96)
                    .shadow(radius: 4)
                    .transition(.opacity)
            }

            // top bar: status (left) + ⋯ menu (right)
            VStack {
                HStack(alignment: .top) {
                    statusPill
                    Spacer()
                    // Grouped by how often it gets used: photos every session, booth
                    // setup occasionally, recovery when something is wrong. A flat
                    // five-item list made "Reconnect" as prominent as "Gallery".
                    Menu {
                        Section {
                            Button { open(.gallery) } label: {
                                Label("Photo gallery", systemImage: "photo.on.rectangle")
                            }
                        }
                        Section("Booth setup") {
                            Button { open(.tune) } label: {
                                Label("Gesture tuning", systemImage: "hand.raised")
                            }
                            Button { open(.exposure) } label: {
                                Label("Camera exposure", systemImage: "camera.aperture")
                            }
                            Button { open(.admin) } label: {
                                Label("Booth admin", systemImage: "lock.shield")
                            }
                            Button { open(.settings) } label: {
                                Label("App settings", systemImage: "gearshape")
                            }
                        }
                        Section(booth.status == nil ? "Booth not responding" : "Connected") {
                            Button { Task { await reconnect() } } label: {
                                Label("Reconnect to booth", systemImage: "arrow.clockwise")
                            }
                        }
                        if booth.kioskLock && booth.kioskUnlocked {
                            Section {
                                Button { booth.lockKiosk() } label: {
                                    Label("Lock now", systemImage: "lock")
                                }
                            }
                        }
                    } label: { circleIcon("ellipsis") }
                        .accessibilityLabel("Menu")
                }
                Spacer()
            }
            .padding()

            // gallery (bottom-left) + guest CTA (bottom-center) + shutter (right, centered)
            HStack {
                VStack {
                    Spacer()
                    Button { open(.gallery) } label: { galleryButton }
                        .accessibilityLabel("Photo gallery")
                }
                Spacer()
                Button { Task { await shutterTap() } } label: {
                    ShutterButton(busy: triggering || booth.sessionActive, cancel: canCancel)
                }
                .disabled(triggering || (booth.sessionActive && !canCancel))
                .padding(.trailing, 24)
            }
            .padding()

            liveOverlay

            // big friendly guest call-to-action
            VStack {
                Spacer()
                Button { showGuest = true } label: {
                    Label("Get your photos", systemImage: "sparkles")
                        .font(.title2.bold()).foregroundStyle(.white)
                        .padding(.horizontal, 26).padding(.vertical, 14)
                        .background(.blue.opacity(0.9)).clipShape(Capsule())
                        .shadow(radius: 8)
                }
                .padding(.bottom, 26)
            }

            // idle slideshow of recent photos, over everything; any touch dismisses it
            if showSlideshow {
                SlideshowView { endSlideshow() }
                    .transition(.opacity)
                    .zIndex(10)
            }
        }
        // every touch on the booth screen counts as activity (never steals the tap)
        .simultaneousGesture(TapGesture().onEnded { lastActivity = Date() })
        .task { await watchIdle() }
        // a session started by gesture or remote: the live view must be visible
        .onChange(of: booth.sessionActive) { active in
            lastActivity = Date()
            if active { endSlideshow() }
        }
        .onChange(of: screenCovered) { _ in lastActivity = Date() }
        .statusBarHidden(true)
        .toast($toast)
        .fullScreenCover(isPresented: $showGuest, onDismiss: { liveReload += 1 }) { GuestView() }
        // Full screen, not .sheet: on iPad a sheet is a ~540pt form sheet, which
        // wasted most of the display and squeezed the photo grid.
        .fullScreenCover(isPresented: $showGallery,
                         onDismiss: { liveReload += 1; Task { await loadThumb() } }) { GalleryView() }
        .sheet(item: $pinFor, onDismiss: {
            // open the requested screen only after the PIN sheet is fully gone —
            // presenting it while this one is still dismissing gets dropped
            if let d = afterPin { afterPin = nil; present(d) } else { liveReload += 1 }
        }) { d in
            NavigationStack {
                PinGate(prompt: "Enter the admin PIN to open \(d.title)") {
                    afterPin = d; pinFor = nil
                }
                .navigationBarTitleDisplayMode(.inline)
                .toolbar {
                    ToolbarItem(placement: .cancellationAction) { Button("Cancel") { pinFor = nil } }
                }
            }
        }
        .sheet(isPresented: $showAdmin, onDismiss: { liveReload += 1 }) { AdminView() }
        .sheet(isPresented: $showSettings, onDismiss: { liveReload += 1 }) { SettingsSheet() }
        // half-height so the live view + detection overlay stay visible while tuning
        .sheet(isPresented: $showTune, onDismiss: { liveReload += 1 }) {
            TriggerTuneView().presentationDetents([.medium, .large])
        }
        // half-height for the same reason: the live view above is the exposure preview
        .sheet(isPresented: $showExposure, onDismiss: { liveReload += 1 }) {
            ExposureView().presentationDetents([.medium, .large])
        }
        .onChange(of: scenePhase) { phase in
            // Reconnect Wi-Fi + booth + stream when the app really comes back from
            // the background. Not on every `.active`: a system alert (the Wi-Fi join
            // failure included), Control Centre or a notification also bounce the
            // scene inactive -> active, and reconnecting there re-raised the alert
            // the user had just dismissed.
            switch phase {
            case .background:
                wasBackgrounded = true
            case .active:
                UIApplication.shared.isIdleTimerDisabled = true    // keep the screen awake
                if wasBackgrounded {
                    wasBackgrounded = false
                    liveReload += 1
                    Task { await booth.connectAndRefresh() }
                }
            default:
                break
            }
        }
        .onAppear { UIApplication.shared.isIdleTimerDisabled = true }   // never auto-lock in the booth
        .task { await loadThumb() }
        // a session finished (however it was started) — show its photo on the button
        .onChange(of: booth.captureCount) { _ in Task { await loadThumb() } }
    }

    // MARK: - live session state
    private var canCancel: Bool { booth.liveConnected && booth.live.canCancel }

    /// The booth's session as it happens: the countdown number, then what the
    /// camera is doing. Driven by /ws, so it shows for gesture- and remote-started
    /// sessions too, not just this shutter.
    @ViewBuilder private var liveOverlay: some View {
        if booth.liveConnected {
            Group {
                switch booth.live {
                case .countdown(let n):
                    Text("\(n)")
                        .font(.system(size: 240, weight: .heavy, design: .rounded))
                        .foregroundStyle(.white)
                        .shadow(color: .black.opacity(0.6), radius: 14)
                        .id(n)
                        .transition(.scale(scale: 1.25).combined(with: .opacity))
                case .capturing(let shot, let total):
                    liveBanner(total > 1 ? "Shot \(shot) of \(total)" : "Smile — hold it!",
                               icon: "camera.fill", tint: .white)
                case .processing:
                    liveBanner("Processing…", icon: "hourglass", tint: .white)
                case .cancelled:
                    liveBanner("Cancelled", icon: "xmark.circle.fill", tint: .orange)
                case .error(let message):
                    liveBanner(message.isEmpty ? "The capture failed" : message,
                               icon: "exclamationmark.triangle.fill", tint: .red)
                case .idle, .review:
                    EmptyView()
                }
            }
            .allowsHitTesting(false)
            .animation(.easeOut(duration: 0.2), value: booth.live)
        }
    }

    private func liveBanner(_ text: String, icon: String, tint: Color) -> some View {
        Label(text, systemImage: icon)
            .font(.title.bold()).foregroundStyle(tint)
            .multilineTextAlignment(.center)
            .padding(.horizontal, 28).padding(.vertical, 18)
            .background(.black.opacity(0.6), in: RoundedRectangle(cornerRadius: 22))
            .padding(40)
    }

    // MARK: - idle slideshow
    /// A sheet, cover or PIN prompt is on top of the booth screen.
    private var screenCovered: Bool {
        showGuest || showGallery || showAdmin || showSettings || showTune || showExposure
            || pinFor != nil
    }

    private func watchIdle() async {
        while !Task.isCancelled {
            try? await Task.sleep(for: .seconds(2))
            if !showSlideshow, SlideshowPolicy.shouldStart(
                enabled: slideshowOn, idleFor: Date().timeIntervalSince(lastActivity),
                delay: Double(slideshowDelay), sessionActive: booth.sessionActive,
                screenCovered: screenCovered) {
                withAnimation(.easeInOut(duration: 0.5)) { showSlideshow = true }
            }
        }
    }

    private func endSlideshow() {
        lastActivity = Date()
        guard showSlideshow else { return }
        withAnimation(.easeInOut(duration: 0.3)) { showSlideshow = false }
    }

    // MARK: - kiosk lock
    private func open(_ d: Locked) {
        // Settings stays reachable while the booth is down: the PIN is checked by
        // the booth, and the booth address is exactly what needs fixing then.
        let free = booth.kioskUnlocked || (d == .settings && booth.status == nil)
        if free { present(d) } else { pinFor = d }
    }

    private func present(_ d: Locked) {
        switch d {
        case .gallery:  showGallery = true
        case .tune:     showTune = true
        case .exposure: showExposure = true
        case .admin:    showAdmin = true
        case .settings: showSettings = true
        }
    }

    // MARK: - pieces
    private func circleIcon(_ name: String) -> some View {
        Image(systemName: name).font(.title2.bold()).foregroundStyle(.white)
            .frame(width: 46, height: 46).background(.black.opacity(0.45)).clipShape(Circle())
    }

    private var statusPill: some View {
        let cs = booth.status?.camera_stream
        let streaming = cs?.streaming ?? false
        let recovering = cs?.recovering ?? false
        // A brief self-healing USB drop shows a neutral "Reconnecting…", not a red
        // "Camera offline" — only a sustained outage goes red.
        let state: (String, String, Color) =
            booth.status == nil ? ("No booth", "exclamationmark.triangle", .red)
            : streaming        ? ("Live", "dot.radiowaves.left.and.right", .green)
            : recovering       ? ("Reconnecting…", "arrow.triangle.2.circlepath", .orange)
            :                    ("Camera offline", "video.slash", .red)
        return Label(state.0, systemImage: state.1)
            .font(.caption.bold()).foregroundStyle(.white)
            .padding(.horizontal, 12).padding(.vertical, 8)
            .background(state.2.opacity(0.85))
            .clipShape(Capsule())
            .onTapGesture { if booth.status == nil { open(.settings) } }
    }

    private var galleryButton: some View {
        Group {
            if let t = recentThumb {
                AsyncImage(url: booth.url(t.replacingOccurrences(of: "/captures/", with: "/thumbs/"))) { img in
                    img.resizable().scaledToFill()
                        .onAppear { booth.reportDisplayed(thumb: t) }   // latency log
                } placeholder: { Color.gray.opacity(0.3) }
                .id(t)      // a new photo is a new view, so onAppear fires for each one
            } else {
                Image(systemName: "photo.on.rectangle").font(.title).foregroundStyle(.white)
                    .frame(maxWidth: .infinity, maxHeight: .infinity).background(.black.opacity(0.45))
            }
        }
        .frame(width: 60, height: 60).clipShape(RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(.white, lineWidth: 2))
    }

    // MARK: - actions
    private func shutterTap() async {
        guard canCancel else { await shoot(); return }
        // during the countdown the shutter is a stop button (same as the remote's)
        if await booth.cancelCapture() == false {
            toast = ToastMessage(text: "Too late to cancel — the photo is being taken.")
        }
    }

    private func shoot() async {
        triggering = true
        defer { triggering = false }
        switch await booth.trigger() {
        case .unreachable:
            // Used to be ignored: the shutter spun for 6s+ and came back as if
            // a photo had been taken.
            toast = ToastMessage(text: "Couldn't reach the booth — no photo was started.", kind: .error)
        case .busy:
            toast = ToastMessage(text: "The booth is already taking a photo.")
        case .started:
            if booth.liveConnected {
                // /ws drives the countdown, the shutter state and the thumbnail from
                // here. Hold the shutter only until the session shows up there.
                for _ in 0..<20 where !booth.live.isActive {
                    try? await Task.sleep(for: .milliseconds(100))
                }
                return
            }
            // No event stream (older booth, or it just dropped): estimate, then poll
            // until the session actually ends.
            try? await Task.sleep(for: .seconds(6))     // countdown + capture + process
            for _ in 0..<15 {
                await booth.refresh()
                if booth.status?.busy != true { break }
                try? await Task.sleep(for: .seconds(2))
            }
            await loadThumb()
        }
    }
    /// "Reconnect" used to be silent — you tapped it and nothing visibly happened,
    /// so staff tapped it repeatedly. Say what the outcome was.
    private func reconnect() async {
        toast = ToastMessage(text: "Reconnecting…")
        await booth.connectAndRefresh(manual: true)
        toast = booth.status == nil
            ? ToastMessage(text: "Still can't reach the booth — check the Wi-Fi and App settings.", kind: .error)
            : ToastMessage(text: "Connected to the booth.", kind: .success)
    }
    private func focusTap() async {
        guard !focusing else { return }
        withAnimation(.easeIn(duration: 0.1)) { focusing = true }
        _ = await booth.focus()
        withAnimation(.easeOut(duration: 0.3)) { focusing = false }
    }
    private func loadThumb() async { recentThumb = await booth.gallery().first }
}

/// iOS-camera-style round shutter.
struct ShutterButton: View {
    let busy: Bool
    var cancel = false          // counting down: tap to stop
    var body: some View {
        ZStack {
            Circle().stroke(.white, lineWidth: 5).frame(width: 82, height: 82)
            Circle().fill(cancel ? .red : busy ? .gray : .white).frame(width: 66, height: 66)
            if cancel {
                RoundedRectangle(cornerRadius: 5).fill(.white).frame(width: 24, height: 24)
            } else if busy {
                ProgressView().tint(.black)
            }
        }
        .accessibilityLabel(cancel ? "Cancel countdown" : busy ? "Booth busy" : "Take photo")
    }
}
