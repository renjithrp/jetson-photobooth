import SwiftUI

// MARK: - model (GET/POST /api/camera/exposure)

/// The camera's exposure as the booth describes it: what each control is set to,
/// the values the camera would accept, its mode and a meter reading.
struct ExposureState: Decodable, Equatable {
    struct Mode: Decodable, Equatable { let short: String; let name: String; let hint: String }
    struct Option: Decodable, Equatable, Hashable {
        let value: Int
        let label: String
        var detail: String? = nil        // e.g. what a photo size costs in speed
        /// "L (61 MP) · about 0.4 s slower per photo"
        var menuLabel: String {
            guard let d = detail, !d.isEmpty else { return label }
            return "\(label) · \(d)"
        }
    }
    struct Control: Decodable, Equatable, Identifiable {
        let key: String
        let title: String
        let value: Int
        let label: String
        let settable: Bool
        let options: [Option]
        var id: String { key }
    }
    struct Meter: Decodable, Equatable { let ev: Double; let label: String; let source: String }

    let ok: Bool
    var busy: Bool? = nil
    var error: String? = nil
    var mode: Mode? = nil
    var controls: [Control]? = nil
    var meter: Meter? = nil
    var preview_effect: String? = nil
}

/// GET /api/camera/autotune — progress and result of the booth's aperture sweep.
struct AutoTuneState: Decodable, Equatable {
    struct Settings: Decodable, Equatable {
        let aperture: String; let shutter: String; let iso: String
        var line: String { "\(aperture) · \(shutter) · \(iso)" }
    }
    struct Row: Decodable, Equatable, Identifiable {
        let aperture: String
        let iso_label: String
        let face: Double
        var bg: Double? = nil            // nil: plain backdrop, nothing to measure
        let short: Double                // stops too dark at the highest ISO
        let chosen: Bool
        var id: String { aperture }

        /// "Faces 100% · background 85%" (+ a light warning), relative to the sharpest photo.
        var summary: String {
            var t = "Faces \(Self.pct(face)) · background \(bg.map(Self.pct) ?? "–")"
            if short > 0.34 { t += String(format: " · %.1f stops too dark", short) }
            return t
        }
        static func pct(_ v: Double) -> String { "\(Int((v * 100).rounded()))%" }
    }

    var ok: Bool? = nil                  // only on the start / restore replies
    var error: String? = nil
    var status: String? = nil            // idle | running | done | failed | cancelled
    var step: String? = nil
    var done: Int? = nil
    var total: Int? = nil
    var message: String? = nil
    var chosen: Settings? = nil
    var previous: Settings? = nil
    var rows: [Row]? = nil
    var notes: [String]? = nil
    var changed: Bool? = nil
    var can_restore: Bool? = nil

    var isRunning: Bool { status == "running" }
    var progress: Double {
        guard let done, let total, total > 0 else { return 0 }
        return min(1, Double(done) / Double(total))
    }
}

/// Pure presentation rules for the meter, kept out of the view so they can be tested.
enum ExposureMeter {
    static let range = 3.0                       // the scale runs -3 … +3 EV

    /// Needle position along the scale, 0 (far left, -3 EV) … 1 (far right, +3 EV).
    static func position(ev: Double) -> Double {
        (min(range, max(-range, ev)) + range) / (2 * range)
    }

    /// A stop or more away from the meter: draw the needle in the warning colour.
    static func isOff(ev: Double) -> Bool { abs(ev) >= 1 }

    static func summary(_ m: ExposureState.Meter) -> String {
        switch m.source {
        case "meter":
            if abs(m.ev) < 0.34 { return "Exposure matches the camera's meter." }
            return m.ev < 0 ? "Darker than the camera's meter suggests."
                            : "Brighter than the camera's meter suggests."
        case "preview":
            let verdict = abs(m.ev) < 0.5 ? "about right."
                : m.ev < 0 ? "the picture is on the dark side." : "the picture is on the bright side."
            return "Estimated from the preview's overall brightness (this camera doesn't report its own meter): " + verdict
        default:
            return "The camera sets the exposure itself in this mode; this is the compensation applied."
        }
    }
}

// MARK: - view

/// Shutter speed, aperture and ISO from the iPad. Presented as a half-height sheet so
/// the live view behind it IS the preview: a change shows up there within a second.
/// Changes apply to the camera immediately. Requires the admin PIN.
struct ExposureView: View {
    @EnvironmentObject var booth: BoothClient
    @Environment(\.dismiss) var dismiss

    @State private var state: ExposureState?
    @State private var problem: String?
    @State private var setting: String?          // key of the control being changed
    @State private var tune: AutoTuneState?
    @State private var tuneBusy = false          // a start / stop / restore request is out

    var body: some View {
        NavigationStack {
            Group { if booth.isAdmin { form } else { PinGate(prompt: "Admin PIN required") } }
                .navigationTitle("Camera exposure")
                .navigationBarTitleDisplayMode(.inline)
                .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Done") { dismiss() } } }
        }
        .task(id: booth.isAdmin) { await poll() }
    }

    private var form: some View {
        Form {
            if let s = state, let controls = s.controls {
                Section {
                    ForEach(controls) { c in control(c) }
                } header: {
                    Text(s.mode.map { "Mode \($0.short) · \($0.name)" } ?? "Camera")
                } footer: {
                    Text("Changes apply to the camera straight away. Watch the live view above.")
                }
                if let m = s.meter {
                    Section("Metering") {
                        VStack(alignment: .leading, spacing: 8) {
                            Text(m.label).font(.headline).monospacedDigit()
                            MeterScale(ev: m.ev)
                            Text(ExposureMeter.summary(m)).font(.footnote).foregroundStyle(.secondary)
                        }
                        .padding(.vertical, 4)
                        .accessibilityElement(children: .combine)
                    }
                }
                if let hint = s.mode?.hint, !hint.isEmpty { note(hint) }
                if s.preview_effect == "off" {
                    note("The camera's “Live View Display” is set to Setting Effect OFF, so the live view will not get brighter or darker as you change the exposure. Turn Setting Effect ON in the camera menu.")
                }
            } else if problem == nil {
                Section { HStack { ProgressView(); Text("Reading the camera…").foregroundStyle(.secondary) } }
            }
            if let p = problem { note(p) }
            if state?.controls != nil { tuneSection }
        }
    }

    @ViewBuilder
    private func control(_ c: ExposureState.Control) -> some View {
        if c.settable {
            Picker(c.title, selection: Binding(
                get: { c.value },
                set: { v in Task { await change(c.key, to: v) } })) {
                ForEach(c.options, id: \.self) { o in Text(o.menuLabel).tag(o.value) }
            }
            .disabled(setting != nil || tune?.isRunning == true)
        } else {
            LabeledContent(c.title) {
                VStack(alignment: .trailing, spacing: 2) {
                    Text(c.label)
                    Text("not adjustable in this camera mode").font(.caption2)
                }
            }
            .foregroundStyle(.secondary)
        }
    }

    private func note(_ text: String) -> some View {
        Section {
            Label(text, systemImage: "exclamationmark.triangle")
                .font(.footnote).foregroundStyle(.orange)
        }
    }

    // MARK: - auto-tune sharpness

    private var tuneSection: some View {
        Section {
            if tune?.isRunning == true {
                VStack(alignment: .leading, spacing: 8) {
                    Text((tune?.step ?? "Working") + "…").font(.subheadline)
                    ProgressView(value: tune?.progress ?? 0)
                }
                Button("Stop", role: .destructive) { Task { await tuneAction { await booth.autotuneCancel() } } }
                    .disabled(tuneBusy)
            } else {
                Button {
                    Task { await tuneAction { await booth.autotuneStart() } }
                } label: { Label("Auto-tune sharpness", systemImage: "wand.and.stars") }
                    .disabled(tuneBusy || setting != nil)
            }
            if let t = tune, !t.isRunning {
                if let m = t.message, t.status == "failed" || t.status == "cancelled" {
                    Label(m, systemImage: "exclamationmark.triangle")
                        .font(.footnote).foregroundStyle(.orange)
                }
                if t.status == "done", let c = t.chosen {
                    VStack(alignment: .leading, spacing: 2) {
                        Text((t.changed == true ? "Now set to " : "Kept at ") + c.line).font(.headline)
                        if t.changed == true, let p = t.previous {
                            Text("was " + p.line).font(.footnote).foregroundStyle(.secondary)
                        }
                    }
                    ForEach(t.notes ?? [], id: \.self) { n in
                        Label(n, systemImage: "exclamationmark.triangle")
                            .font(.footnote).foregroundStyle(.orange)
                    }
                    ForEach(t.rows ?? []) { r in
                        HStack {
                            Image(systemName: r.chosen ? "checkmark.circle.fill" : "circle")
                                .foregroundStyle(r.chosen ? Color.accentColor : Color.secondary.opacity(0.4))
                            VStack(alignment: .leading, spacing: 1) {
                                Text("\(r.aperture) · \(r.iso_label)")
                                    .fontWeight(r.chosen ? .semibold : .regular)
                                Text(r.summary).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        .accessibilityElement(children: .combine)
                    }
                    if t.can_restore == true {
                        Button("Restore previous settings") {
                            Task { await tuneAction { await booth.autotuneRestore() } }
                        }.disabled(tuneBusy)
                    }
                }
            }
        } header: {
            Text("Auto-tune sharpness")
        } footer: {
            Text("Finds the aperture at which both the people and the background are sharp. Set an exposure that looks right first, and have someone stand where guests will stand. It takes about five test photos; they are deleted afterwards and no session can start while it runs.")
        }
    }

    /// Send a start / stop / restore, show a refusal, then pick up the new state.
    private func tuneAction(_ call: () async -> AutoTuneState?) async {
        tuneBusy = true
        let r = await call()
        if r == nil { problem = "Couldn't reach the booth." }
        else if r?.ok == false { problem = r?.error ?? "The booth refused that." }
        else { problem = nil }
        if let t = await booth.autotune() { tune = t }
        take(await booth.exposure())
        tuneBusy = false
    }

    // MARK: - load / change

    /// Refresh every 1.5 s while the sheet is open (the meter moves with the scene).
    private func poll() async {
        guard booth.isAdmin else { return }
        while !Task.isCancelled {
            if setting == nil { take(await booth.exposure()) }
            if !tuneBusy, let t = await booth.autotune() { tune = t }
            // follow a running tune closely; otherwise the meter's pace is enough
            try? await Task.sleep(for: .milliseconds(tune?.isRunning == true ? 700 : 1500))
        }
    }

    private func change(_ key: String, to value: Int) async {
        guard setting == nil else { return }
        setting = key
        take(await booth.setExposure(key, value), changing: true)
        setting = nil
    }

    private func take(_ s: ExposureState?, changing: Bool = false) {
        guard let s else {
            problem = "Couldn't reach the booth."
            return
        }
        if s.ok {
            // never let a poll that was already in flight undo a change just made
            if changing || setting == nil { state = s }
            problem = nil
        } else if s.busy == true {
            if changing { problem = s.error ?? "The booth is taking a photo." }
        } else {
            problem = s.error ?? "The camera did not answer."
        }
    }
}

/// -3 … +3 EV scale with a needle.
private struct MeterScale: View {
    let ev: Double

    var body: some View {
        VStack(spacing: 2) {
            GeometryReader { geo in
                let w = geo.size.width
                ZStack(alignment: .topLeading) {
                    Rectangle().fill(.quaternary).frame(height: 2).offset(y: 14)
                    ForEach(0..<19, id: \.self) { i in
                        let major = i % 3 == 0
                        Rectangle()
                            .fill(i == 9 ? Color.primary : Color.secondary.opacity(major ? 0.7 : 0.35))
                            .frame(width: 2, height: i == 9 ? 20 : major ? 12 : 8)
                            .offset(x: w * Double(i) / 18 - 1, y: i == 9 ? 5 : major ? 9 : 11)
                    }
                    Image(systemName: "arrowtriangle.down.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(ExposureMeter.isOff(ev: ev) ? Color.orange : Color.accentColor)
                        .frame(width: 14)
                        .offset(x: w * ExposureMeter.position(ev: ev) - 7, y: -4)
                        .animation(.easeOut(duration: 0.25), value: ev)
                }
            }
            .frame(height: 26)
            HStack {
                ForEach(["-3", "-2", "-1", "0", "+1", "+2", "+3"], id: \.self) { t in
                    Text(t).font(.caption2).monospacedDigit().foregroundStyle(.secondary)
                    if t != "+3" { Spacer() }
                }
            }
        }
        .padding(.horizontal, 6)
        .accessibilityHidden(true)
    }
}
