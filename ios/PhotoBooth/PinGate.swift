import SwiftUI

/// The admin PIN prompt, shared by the admin sheet, gesture tuning and the kiosk
/// lock on the booth screen.
///
/// Each of those had its own bare field + "Unlock" button that did nothing visible
/// on a wrong PIN — no message, no cleared field — and couldn't tell a wrong PIN
/// from a lockout or an unreachable booth. This one says which.
struct PinGate: View {
    @EnvironmentObject var booth: BoothClient
    var prompt = "Enter the admin PIN"
    var onUnlock: () -> Void = {}

    @State private var pin = ""
    @State private var checking = false
    @State private var error: String?
    @FocusState private var focused: Bool

    var body: some View {
        VStack(spacing: 16) {
            Image(systemName: "lock.shield").font(.largeTitle)
            Text(prompt).font(.headline).multilineTextAlignment(.center)
            SecureField("PIN", text: $pin).keyboardType(.numberPad)
                .multilineTextAlignment(.center).font(.title2)
                .frame(width: 160).textFieldStyle(.roundedBorder)
                .focused($focused)
                .onSubmit { Task { await submit() } }
            if let error {
                Label(error, systemImage: "exclamationmark.triangle.fill")
                    .font(.subheadline).foregroundStyle(.red)
                    .multilineTextAlignment(.center)
            }
            Button { Task { await submit() } } label: {
                HStack(spacing: 8) {
                    if checking { ProgressView() }
                    Text(checking ? "Checking…" : "Unlock")
                }
            }
            .buttonStyle(.borderedProminent)
            .disabled(pin.isEmpty || checking)
        }
        .padding()
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .onAppear { focused = true }
    }

    private func submit() async {
        guard !pin.isEmpty, !checking else { return }
        checking = true
        let result = await booth.login(pin: pin)
        checking = false
        if result == .ok {
            error = nil
            onUnlock()
        } else {
            error = result.message
            pin = ""
        }
    }
}
