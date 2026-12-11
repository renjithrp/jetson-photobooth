import Foundation
import Photos
import SwiftUI

/// Automatically saves new booth photos into the iPad's Photos library.
///
/// Polls the booth gallery every 20s while the app runs; anything not yet saved is
/// downloaded full-res and added to Photos (add-only permission — the app never
/// reads the library). Saved capture paths are remembered in UserDefaults so each
/// photo lands exactly once, across launches; paths the booth has since deleted are
/// dropped from that list, and photos already on the booth at first run are skipped. Toggle lives in Settings
/// ("Auto-save new photos"), on by default.
@MainActor
final class PhotoSync: ObservableObject {
    static let shared = PhotoSync()
    @Published var lastMessage: String?

    private var task: Task<Void, Never>?
    private let savedKey = "syncedPhotoPaths"
    private let baselineKey = "syncBaselineDone"
    private var syncing = false

    func start(booth: BoothClient) {
        task?.cancel()
        task = Task { [weak booth] in
            while !Task.isCancelled {
                if UserDefaults.standard.object(forKey: "autoSyncPhotos") as? Bool ?? true,
                   let booth {
                    await self.syncOnce(booth: booth)
                }
                try? await Task.sleep(for: .seconds(20))
            }
        }
    }

    func syncOnce(booth: BoothClient) async {
        guard !syncing else { return }
        syncing = true
        defer { syncing = false }

        // nil = booth unreachable. Must not be read as "the booth has no photos":
        // that would wipe the saved list and re-save everything next time.
        guard let sessions = await booth.gallerySessions() else { return }
        let photos = sessions.flatMap { $0.images }
        let d = UserDefaults.standard
        let known = Set(d.stringArray(forKey: savedKey) ?? [])
        // Installs from before the baseline flag existed already have a saved list.
        let baselineDone = d.bool(forKey: baselineKey) || !known.isEmpty
        let plan = SyncPlan.plan(onBooth: photos, saved: known, baselineDone: baselineDone)
        var saved = plan.remember
        d.set(Array(saved), forKey: savedKey)
        d.set(true, forKey: baselineKey)
        let fresh = plan.fetch
        guard !fresh.isEmpty else { return }

        let status = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
        guard status == .authorized || status == .limited else {
            lastMessage = "Photos access denied — enable it in iOS Settings"
            return
        }
        var added = 0
        for path in fresh {                      // capped per cycle; the rest follow next poll
            guard let data = await booth.photoData(path), data.count > 10_000 else { continue }
            do {
                try await PHPhotoLibrary.shared().performChanges {
                    let req = PHAssetCreationRequest.forAsset()
                    req.addResource(with: .photo, data: data, options: nil)
                }
                saved.insert(path)
                added += 1
            } catch { continue }                 // retried on the next cycle
        }
        UserDefaults.standard.set(Array(saved), forKey: savedKey)
        if added > 0 { lastMessage = "Saved \(added) new photo\(added == 1 ? "" : "s") to Photos" }
    }
}
