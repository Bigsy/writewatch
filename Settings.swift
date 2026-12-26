import AppKit
import SwiftUI

struct SettingsReply: Decodable {
    struct Config: Decodable {
        let revision: Int
        let defaults, factory: [String: Int]
        let overrides: [String: [String: Int]]
        let canUndo: Bool
    }

    struct Preview: Decodable {
        let sampledMinutes, current, proposed: Int
    }

    let id: String?
    let config: Config?
    let apps: [String]?
    let bounds: [String: [Int]]?
    let preview: Preview?
    let error: String?
}

final class RuleEditor: ObservableObject {
    enum Action: String { case read, preview, apply, undo }

    static let fields = [
        ("windowMinutes", "Rolling window", "min"),
        ("totalMB", "Minimum total writes", "MB"),
        ("activeMinutes", "Minimum active minutes", "min"),
        ("activeMB", "Writes per active minute", "MB"),
        ("cooldownMinutes", "Time between alerts", "min")
    ]

    @Published private(set) var config: SettingsReply.Config?
    @Published private(set) var app: String?
    @Published private(set) var draft: [String: String] = [:]
    @Published private(set) var resetting = false
    @Published private(set) var pending: (id: String, action: Action)?
    @Published private(set) var stale = false
    @Published private(set) var error: String?
    @Published private(set) var message: String?
    private(set) var bounds: [String: [Int]] = [:]
    private var observedApps: [String] = []
    private let send: (String) -> String?

    init(send: @escaping (String) -> String?) { self.send = send }

    var apps: [String] {
        let overrides = config?.overrides.keys.sorted() ?? []
        return overrides + observedApps.filter { config?.overrides[$0] == nil }
    }

    var hasOverride: Bool { app.flatMap { config?.overrides[$0] } != nil }
    private var original: [String: Int] {
        app.flatMap { config?.overrides[$0] } ?? config?.defaults ?? [:]
    }
    var dirty: Bool { resetting || draft != original.mapValues(String.init) }
    var canSave: Bool { dirty || (app != nil && !hasOverride) }

    var validation: String? {
        guard config != nil else { return nil }
        for (key, label, _) in Self.fields {
            guard let limits = bounds[key], limits.count == 2 else { return "Reload to get the rule limits." }
            guard let value = Int(draft[key] ?? ""), value >= limits[0], value <= limits[1] else {
                return "\(label) must be a whole number from \(limits[0]) to \(limits[1])."
            }
        }
        if let active = Int(draft["activeMinutes"] ?? ""), let window = Int(draft["windowMinutes"] ?? ""),
           active > window {
            return "Active minutes cannot exceed the rolling window."
        }
        return nil
    }

    func select(_ name: String?) {
        app = name
        draft = original.mapValues(String.init)
        resetting = false
        message = nil
        error = nil
    }

    func edit(_ key: String, _ value: String) {
        draft[key] = value
        message = nil
        error = nil
    }

    func stageReset() {
        guard let config else { return }
        resetting = true
        draft = (app == nil ? config.factory : config.defaults).mapValues(String.init)
        error = nil
        message = nil
    }

    func request(_ action: Action) {
        guard pending == nil else { return }
        var body: [String: Any] = [:]
        if action != .read {
            guard let config, !stale else { return }
            body["revision"] = config.revision
            if action != .undo {
                guard validation == nil else { return }
                if let app { body["app"] = app }
                if resetting { body["set"] = NSNull() }
                else { body["set"] = draft.compactMapValues(Int.init) }
            }
        }
        let id = UUID().uuidString
        let request: [String: Any] = ["id": id, "action": action.rawValue, "body": body]
        message = nil
        error = nil
        do {
            let data = try JSONSerialization.data(withJSONObject: request)
            pending = (id, action)
            if let failure = send("settings " + String(decoding: data, as: UTF8.self)) {
                pending = nil
                error = failure
            }
        } catch {
            self.error = "Unable to send settings."
        }
    }

    func receive(_ reply: SettingsReply?, revision: Int) {
        // Periodic status and replies to an already closed window never replace a draft.
        if let reply, let transaction = pending, reply.id == transaction.id {
            pending = nil
            if let failure = reply.error {
                error = failure
            } else if let preview = reply.preview {
                message = preview.sampledMinutes == 0
                    ? "No completed minutes in the last hour to preview."
                    : "Alerts over the last hour · \(preview.sampledMinutes) min sampled\n\(preview.current) current → \(preview.proposed) proposed"
            } else if let updated = reply.config {
                if let names = reply.apps { observedApps = names }
                if let limits = reply.bounds { bounds = limits }
                config = updated
                select(app)
                if transaction.action == .apply { message = "Saved. Applies from the next completed minute." }
                if transaction.action == .undo { message = "Last rule change undone." }
            }
        }
        let changed = config.map { $0.revision != revision } ?? false
        if changed != stale { stale = changed }
    }

    func monitorStopped() {
        pending = nil
        error = "Monitor stopped. Quit and reopen WriteWatch."
    }
}

final class SettingsWindow: NSWindow {
    let editor: RuleEditor

    init(send: @escaping (String) -> String?) {
        editor = RuleEditor(send: send)
        super.init(contentRect: NSRect(x: 0, y: 0, width: 550, height: 454),
                   styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        title = "WriteWatch Alert Settings"
        isReleasedWhenClosed = false
        contentView = NSHostingView(rootView: SettingsView(editor: editor))
        center()
    }
}

private struct SettingsView: View {
    @ObservedObject var editor: RuleEditor
    @State private var picking = false

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Button { picking = true } label: {
                    HStack {
                        Image(systemName: editor.app == nil ? "slider.horizontal.3" : "app")
                        Text(verbatim: editor.app ?? "Default rule").lineLimit(1).truncationMode(.middle)
                        Image(systemName: "chevron.down").font(.caption)
                    }.font(.title3.bold())
                }
                .buttonStyle(.plain).help("Select the default rule or an app")
                .disabled(editor.config == nil || editor.dirty || editor.stale)
                .popover(isPresented: $picking) {
                    AppPicker(apps: editor.apps, overrides: Set(editor.config?.overrides.keys.sorted() ?? [])) { name in
                        picking = false
                        editor.select(name)
                    }
                }
                Spacer()
                if let config = editor.config {
                    Text(config.overrides.count == 1 ? "1 app override" : "\(config.overrides.count) app overrides")
                        .foregroundStyle(.secondary).fixedSize()
                }
                Button { editor.request(.read) } label: { Image(systemName: "arrow.clockwise") }
                    .accessibilityLabel("Reload saved rules").help("Reload saved rules and discard edits")
                    .disabled(editor.dirty && !editor.stale)
            }
            if let config = editor.config {
                Text(scopeNote).font(.callout).foregroundStyle(.secondary)
                VStack(spacing: 9) {
                    ForEach(RuleEditor.fields.indices, id: \.self) { index in
                        let (key, label, unit) = RuleEditor.fields[index]
                        HStack {
                            Text(label)
                            Spacer()
                            if let limits = editor.bounds[key], limits.count == 2 {
                                Text("\(limits[0])–\(limits[1])").font(.caption).foregroundStyle(.secondary)
                            }
                            TextField(label, text: Binding(
                                get: { editor.draft[key] ?? "" },
                                set: { editor.edit(key, $0) }
                            ))
                            .multilineTextAlignment(.trailing).monospacedDigit().frame(width: 88)
                            Text(unit).foregroundStyle(.secondary).frame(width: 30, alignment: .leading)
                        }
                    }
                }
                .padding(16).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 10))
                .disabled(editor.resetting || editor.stale)
                HStack {
                    Button(editor.app == nil ? "Restore Factory Values" : "Remove Override") { editor.stageReset() }
                        .disabled(editor.stale || editor.resetting ||
                                  (editor.app == nil ? config.defaults == config.factory : !editor.hasOverride))
                    Spacer()
                    Button("Undo Last Rule Change") { editor.request(.undo) }
                        .help("Undo the most recent change across all rules")
                        .disabled(!config.canUndo || editor.dirty || editor.stale)
                }
            }
            feedback
            Spacer(minLength: 0)
            Divider()
            HStack {
                Button("Preview") { editor.request(.preview) }
                    .disabled(editor.config == nil || editor.validation != nil || editor.stale)
                Spacer()
                Button("Discard Edits") { editor.select(editor.app) }.disabled(!editor.dirty)
                Button("Save") { editor.request(.apply) }
                    .keyboardShortcut(.defaultAction)
                    .disabled(!editor.canSave || editor.validation != nil || editor.stale)
            }
        }
        .disabled(editor.pending != nil)
        .padding(22)
        .background(Color(nsColor: .windowBackgroundColor))
    }

    private var scopeNote: String {
        if editor.app == nil { return "Applies to apps without overrides. Choose an app above to set its own rule." }
        if editor.resetting { return "Save to remove this override and follow the default rule." }
        if editor.hasOverride { return "This app uses an independent rule. Other apps are unaffected." }
        return "Using the default rule. Save to create an independent override for this app."
    }

    @ViewBuilder private var feedback: some View {
        if editor.stale {
            HStack {
                Label("Rules changed elsewhere. Reload discards your edits.", systemImage: "exclamationmark.triangle")
                Spacer()
                Button("Reload") { editor.request(.read) }
            }
        } else if let issue = editor.error ?? editor.validation {
            Label(issue, systemImage: "exclamationmark.triangle").foregroundStyle(.red)
        } else if editor.pending != nil {
            Text("Updating…").foregroundStyle(.secondary)
        } else {
            Label(editor.message ?? "Preview simulates the last hour with no initial cooldown. It saves nothing.",
                  systemImage: "info.circle")
                .foregroundStyle(.secondary)
        }
    }
}
