import Foundation
import Photos
import SwiftUI

/// Automatically saves new booth photos into the iPad's Photos library.
///
/// Polls the booth gallery every 20s while the app runs; anything not yet saved is
/// downloaded full-res and added to Photos, into the album named in Settings
/// ("PhotoBooth" by default; needs full Photos access to create and fill an album —
/// with add-only access, or no album name, photos still land in the library). Saved capture paths are remembered in UserDefaults so each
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

        // An album needs read/write access; plain saving only needs add-only.
        let albumName = PhotoAlbum.normalized(d.string(forKey: PhotoAlbum.key) ?? PhotoAlbum.defaultName)
        var album: PHAssetCollection?
        if !albumName.isEmpty,
           await PHPhotoLibrary.requestAuthorization(for: .readWrite) == .authorized {
            album = await PhotoAlbum.findOrCreate(albumName)
        }
        if album == nil {
            let status = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
            guard status == .authorized || status == .limited else {
                lastMessage = "Photos access denied — enable it in iOS Settings"
                return
            }
        }
        var added = 0
        for path in fresh {                      // capped per cycle; the rest follow next poll
            guard let data = await booth.photoData(path), data.count > 10_000 else { continue }
            do {
                try await PHPhotoLibrary.shared().performChanges {
                    let req = PHAssetCreationRequest.forAsset()
                    req.addResource(with: .photo, data: data, options: nil)
                    if let album, let placeholder = req.placeholderForCreatedAsset {
                        PHAssetCollectionChangeRequest(for: album)?
                            .addAssets([placeholder] as NSArray)
                    }
                }
                saved.insert(path)
                added += 1
            } catch { continue }                 // retried on the next cycle
        }
        UserDefaults.standard.set(Array(saved), forKey: savedKey)
        if added > 0 {
            let place = album == nil ? "Photos" : "the “\(albumName)” album"
            lastMessage = "Saved \(added) new photo\(added == 1 ? "" : "s") to \(place)"
        }
        if album == nil, !albumName.isEmpty {
            lastMessage = "Saved to Photos, but not into the “\(albumName)” album — allow full Photos access in iOS Settings"
        }
    }
}

/// The Photos album booth photos are filed into (name set in the app's Settings).
enum PhotoAlbum {
    static let key = "photoAlbum"
    static let defaultName = "PhotoBooth"

    /// Trimmed, single-line, at most 60 characters. Empty means "no album".
    static func normalized(_ name: String) -> String {
        let oneLine = name.components(separatedBy: .newlines).joined(separator: " ")
        return String(oneLine.trimmingCharacters(in: .whitespaces).prefix(60))
    }

    /// The user album with this exact title, created if it does not exist yet.
    /// Needs read/write Photos access; nil if that fails.
    static func findOrCreate(_ name: String) async -> PHAssetCollection? {
        if let found = find(name) { return found }
        var id: String?
        do {
            try await PHPhotoLibrary.shared().performChanges {
                id = PHAssetCollectionChangeRequest
                    .creationRequestForAssetCollection(withTitle: name)
                    .placeholderForCreatedAssetCollection.localIdentifier
            }
        } catch { return nil }
        guard let id else { return nil }
        return PHAssetCollection.fetchAssetCollections(
            withLocalIdentifiers: [id], options: nil).firstObject
    }

    private static func find(_ name: String) -> PHAssetCollection? {
        var match: PHAssetCollection?
        PHAssetCollection.fetchAssetCollections(with: .album, subtype: .albumRegular, options: nil)
            .enumerateObjects { c, _, stop in
                if c.localizedTitle == name { match = c; stop.pointee = true }
            }
        return match
    }
}
