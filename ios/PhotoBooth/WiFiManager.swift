import Foundation
import NetworkExtension

/// Joins the booth's Wi-Fi hotspot by SSID + passphrase using NEHotspotConfiguration
/// (the supported way for an app to join a known network — needs the Hotspot
/// Configuration entitlement). iOS shows a one-time "join Wi-Fi?" prompt the first
/// time; after the guest approves, the app can re-apply it silently.
///
/// Every `apply` that can't complete puts a SYSTEM alert on screen ("Unable to join
/// the network…", or the join prompt again) — so callers must not retry it in a
/// loop. BoothClient rations automatic attempts with AutoJoinPolicy.
enum WiFiManager {
    struct JoinFailure {
        let message: String
        let userDenied: Bool        // the person tapped Cancel on the join prompt
    }

    /// Returns nil on success (including "already connected"), else why it failed.
    static func join(ssid: String, passphrase: String) async -> JoinFailure? {
        guard !ssid.isEmpty else { return JoinFailure(message: "no SSID set", userDenied: false) }
        let config: NEHotspotConfiguration = passphrase.isEmpty
            ? NEHotspotConfiguration(ssid: ssid)
            : NEHotspotConfiguration(ssid: ssid, passphrase: passphrase, isWEP: false)
        config.joinOnce = false                 // persist so it reconnects automatically
        return await withCheckedContinuation { cont in
            NEHotspotConfigurationManager.shared.apply(config) { error in
                let e = error as NSError?
                if e == nil || e?.code == NEHotspotConfigurationError.alreadyAssociated.rawValue {
                    cont.resume(returning: nil)   // joined, or already on it
                } else {
                    cont.resume(returning: JoinFailure(
                        message: e?.localizedDescription ?? "couldn't join",
                        userDenied: e?.domain == NEHotspotConfigurationErrorDomain
                            && e?.code == NEHotspotConfigurationError.userDenied.rawValue))
                }
            }
        }
    }
}
