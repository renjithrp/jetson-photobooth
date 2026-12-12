import ImageIO
import SwiftUI

/// When the idle slideshow may start, and what it plays. Pure, so it can be tested.
enum SlideshowPolicy {
    static let delays: [(seconds: Int, label: String)] = [
        (30, "30 seconds"), (60, "1 minute"), (120, "2 minutes"), (300, "5 minutes"),
    ]

    /// Only on the bare booth screen, with nobody touching it and no session running.
    static func shouldStart(enabled: Bool, idleFor: TimeInterval, delay: TimeInterval,
                            sessionActive: Bool, screenCovered: Bool) -> Bool {
        enabled && !sessionActive && !screenCovered && idleFor >= delay
    }

    /// The most recent photos, newest session first, each session in shooting order.
    static func playlist(_ sessions: [GallerySession], limit: Int = 40) -> [String] {
        Array(sessions.sorted { $0.mtime > $1.mtime }.flatMap { $0.images }.prefix(limit))
    }
}

/// Full-screen slideshow of the booth's recent photos, shown over the live view while
/// the booth sits idle. Any touch — or a session starting by gesture or remote —
/// takes it away (the owner handles both through `onExit` / removing the view).
struct SlideshowView: View {
    @EnvironmentObject var booth: BoothClient
    var secondsPerPhoto: Double = 6
    var onExit: () -> Void

    @State private var image: UIImage?
    @State private var shownPath: String?

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            if let image {
                Image(uiImage: image)
                    .resizable().scaledToFit()
                    .ignoresSafeArea()
                    .id(shownPath)                       // new identity -> cross-fade
                    .transition(.opacity)
            }
            VStack {
                Spacer()
                Label("Tap to take a photo", systemImage: "hand.tap")
                    .font(.title3.weight(.semibold)).foregroundStyle(.white)
                    .padding(.horizontal, 22).padding(.vertical, 12)
                    .background(.black.opacity(0.55)).clipShape(Capsule())
                    .padding(.bottom, 30)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { onExit() }
        .accessibilityElement(children: .ignore)     // one element, not image + caption
        .accessibilityLabel("Photo slideshow. Tap to take a photo.")
        .accessibilityAddTraits(.isButton)
        .task { await play() }
    }

    /// Loop over the recent photos, re-reading the list each lap so new photos join.
    private func play() async {
        var failures = 0
        while !Task.isCancelled {
            let list = SlideshowPolicy.playlist(await booth.gallerySessions() ?? [])
            if list.isEmpty { onExit(); return }          // nothing to show: back to the camera
            for path in list {
                if Task.isCancelled { return }
                guard let data = await booth.photoData(path),
                      let img = Self.downsampled(data) else {
                    failures += 1
                    if failures > list.count { onExit(); return }   // booth gone: stop trying
                    continue
                }
                failures = 0
                withAnimation(.easeInOut(duration: 0.8)) { image = img; shownPath = path }
                try? await Task.sleep(for: .seconds(secondsPerPhoto))
            }
        }
    }

    /// Booth photos are 26 MP; decode them at screen size instead of in full.
    static func downsampled(_ data: Data, maxPixel: CGFloat = 2400) -> UIImage? {
        guard let src = CGImageSourceCreateWithData(data as CFData, nil) else { return nil }
        let opts: [CFString: Any] = [
            kCGImageSourceCreateThumbnailFromImageAlways: true,
            kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceThumbnailMaxPixelSize: maxPixel,
        ]
        guard let cg = CGImageSourceCreateThumbnailAtIndex(src, 0, opts as CFDictionary) else { return nil }
        return UIImage(cgImage: cg)
    }
}
