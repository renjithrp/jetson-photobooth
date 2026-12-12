import SwiftUI

struct ContentView: View {
    @EnvironmentObject var booth: BoothClient
    var body: some View {
        BoothView()
            .task {
                await booth.connectAndRefresh()
                await booth.checkAuth()
                booth.startWatchdog()      // self-heal dropped Wi-Fi / booth connection
                booth.startLiveEvents()    // countdown / capture state as it happens
                PhotoSync.shared.start(booth: booth)   // auto-save new photos to Photos
            }
    }
}

/// Booth address + auto-join Wi-Fi settings.
struct SettingsSheet: View {
    @EnvironmentObject var booth: BoothClient
    @Environment(\.dismiss) var dismiss
    @State private var text = ""
    @State private var testing = false
    @State private var testResult: (ok: Bool, note: String)?
    @AppStorage("wifiAuto") private var wifiAuto = true
    @AppStorage("wifiSSID") private var wifiSSID = "PhotoBooth"
    @AppStorage("wifiPass") private var wifiPass = "booth1234"
    @AppStorage("autoSyncPhotos") private var autoSync = true
    @AppStorage("kioskLock") private var kioskLock = true
    @AppStorage(PhotoAlbum.key) private var photoAlbum = PhotoAlbum.defaultName
    @AppStorage("slideshowOn") private var slideshowOn = true
    @AppStorage("slideshowDelay") private var slideshowDelay = 60

    var body: some View {
        NavigationStack {
            Form {
                // A wrong address here is the app's most common failure and used to
                // be invisible: Save accepted anything and the booth screen just said
                // "No booth". Check it before saving.
                Section("Booth address") {
                    TextField("http://192.168.50.1:8000", text: $text)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                        .keyboardType(.URL)
                    if text != HOTSPOT_URL {
                        Button("Use booth hotspot address") { text = HOTSPOT_URL; testResult = nil }
                    }
                    Button {
                        Task { await test() }
                    } label: {
                        HStack {
                            Label("Test connection", systemImage: "antenna.radiowaves.left.and.right")
                            Spacer()
                            if testing { ProgressView() }
                        }
                    }
                    .disabled(testing || text.isEmpty)
                    if let r = testResult {
                        Label(r.note, systemImage: r.ok ? "checkmark.circle.fill" : "xmark.circle.fill")
                            .font(.footnote).foregroundStyle(r.ok ? .green : .red)
                    }
                }
                Section("Booth Wi-Fi") {
                    Toggle("Auto-join on open", isOn: $wifiAuto)
                    TextField("Network name (SSID)", text: $wifiSSID)
                        .textInputAutocapitalization(.never).autocorrectionDisabled()
                    SecureField("Password", text: $wifiPass)
                }
                Section("Kiosk lock") {
                    Toggle("Ask for the admin PIN", isOn: $kioskLock)
                    Text("When on, the photo gallery, gesture tuning, booth admin and these settings ask for the admin PIN, and lock again after 5 minutes. Guests can still take photos and use “Get your photos”. Turn off if staff are always at the iPad.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Section("Photos") {
                    Toggle("Auto-save new photos to this iPad", isOn: $autoSync)
                    if autoSync {
                        HStack {
                            Text("Album")
                            TextField("No album", text: $photoAlbum)
                                .multilineTextAlignment(.trailing)
                                .autocorrectionDisabled()
                                .onChange(of: photoAlbum) { v in
                                    let n = PhotoAlbum.normalized(v)
                                    if n != v { photoAlbum = n }
                                }
                        }
                    }
                    Text("New booth photos are saved into the Photos app automatically (checked every 20s), into the album named here; it is created if it doesn't exist. Change the name to start a new collection, for example one per event. Leave it empty to save without an album. Photos already on the booth when auto-save is first turned on are skipped. The first save asks for full access to Photos, which an album needs.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Section("Slideshow") {
                    Toggle("Show recent photos when idle", isOn: $slideshowOn)
                    if slideshowOn {
                        Picker("Start after", selection: $slideshowDelay) {
                            ForEach(SlideshowPolicy.delays, id: \.seconds) { d in
                                Text(d.label).tag(d.seconds)
                            }
                        }
                    }
                    Text("When nobody has touched the booth screen for this long, it shows the most recent photos full screen. A touch, or a photo started by gesture or remote, brings the camera back. Guests can see everyone's recent photos this way, even with the gallery locked.")
                        .font(.footnote).foregroundStyle(.secondary)
                }
                Section { Text("Point the app at the booth backend on port 8000 (hotspot: http://192.168.50.1:8000, or the LAN IP). Auto-join connects to the booth hotspot on open (iOS asks once).").font(.footnote) }
            }
            .navigationTitle("Settings")
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") { booth.baseURL = text.isEmpty ? booth.baseURL : text
                        Task { await booth.refresh() }; dismiss() }
                }
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() } }
            }
            .onAppear { text = booth.baseURL }
        }
    }

    private func test() async {
        testing = true
        let ok = await booth.probe(text)
        testing = false
        testResult = ok
            ? (true, "Booth answered at \(BoothClient.normalized(text)).")
            : (false, "No answer. Check the iPad is on the booth Wi-Fi and the address is right.")
    }
}

/// The booth's own guest AP — the address the iPad uses at an event.
private let HOTSPOT_URL = "http://192.168.50.1:8000"
