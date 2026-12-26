import AppKit
import ServiceManagement
import UserNotifications

struct Writer: Decodable {
    let app: String
    let bytes: Int
    let processes: [Helper]
    struct Helper: Decodable { let name: String; let bytes: Int }
}
struct Alert: Decodable {
    let app: String
    let bytes, time, activeMinutes, windowMinutes: Int
    var message: String { "\(app) wrote \(volume(bytes)) in the last \(windowMinutes) min." }
}
struct UnusualWriter: Decodable {
    let app: String
    let bytes, medianBytes, baselineDays: Int
}
struct MonitorState: Decodable {
    let enabled, undo: Bool
    let count, minutes, total, overrides, revision: Int
    let top: [Writer]
    let alerts, recent: [Alert]
    let unusual: [UnusualWriter]
    let rule: [String:Int]
    let error: String?
    let history: HistorySnapshot?
    let historyError: String?
    let settings: SettingsReply?
}

func volume(_ n: Int) -> String {
    ByteCountFormatter.string(fromByteCount: Int64(n), countStyle: .decimal)
}

@main
final class WriteWatch: NSObject, NSApplicationDelegate, NSMenuDelegate, NSWindowDelegate {
    static func main() {
        let app = NSApplication.shared
        let delegate = WriteWatch()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        withExtendedLifetime(delegate) { app.run() }
    }

    let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    // Keep the same template footprint when the API or alert state changes.
    private static func menuIcon(_ symbol: String? = nil, api: Bool = false) -> NSImage {
        let glyph = symbol.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: nil) }
        let icon = NSImage(size: NSSize(width: 16, height: 18), flipped: false) { rect in
            if let glyph {
                let scale = 14 / max(glyph.size.width, glyph.size.height)
                let w = glyph.size.width * scale, h = glyph.size.height * scale
                glyph.draw(in: NSRect(x: rect.midX - w/2, y: rect.midY - h/2, width: w, height: h))
            } else {
                let path = NSBezierPath()
                path.lineWidth = 1.5
                path.lineCapStyle = .round
                path.lineJoinStyle = .round
                path.move(to: NSPoint(x: 1, y: 12.5))
                for point in [(2.75, 12.5), (5.25, 5), (8, 11.5), (10.75, 5), (13.25, 12.5), (15, 12.5)] {
                    path.line(to: NSPoint(x: point.0, y: point.1))
                }
                NSColor.black.setStroke()
                path.stroke()
            }
            if api {
                NSColor.black.setFill()
                NSBezierPath(ovalIn: NSRect(x: 12.5, y: 14.5, width: 3, height: 3)).fill()
            }
            return true
        }
        icon.isTemplate = true
        return icon
    }
    private let waveform = menuIcon()
    private let waveformAPI = menuIcon(api: true)
    private let bell = menuIcon("bell.fill")
    private let bellAPI = menuIcon("bell.fill", api: true)
    private let warning = menuIcon("exclamationmark.triangle")
    let menu = NSMenu()
    let process = Process()
    let input = Pipe(), output = Pipe()
    let defaults = UserDefaults.standard
    var state: MonitorState?
    var historyWindow: HistoryWindow?
    var settingsWindow: SettingsWindow?
    var stopped = false
    var unseen = false
    var busy = false
    var error: String?
    var notifications: Bool { defaults.bool(forKey: "banners") }

    func applicationDidFinishLaunching(_ note: Notification) {
        status.menu = menu
        menu.delegate = self
        menu.autoenablesItems = false
        menu.minimumWidth = 305
        updateIcon()
        signal(SIGPIPE, SIG_IGN)
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-I", "-B", "-u", Bundle.main.path(forResource:"service",ofType:"py")!]
        process.standardOutput = output
        process.standardInput = input
        process.terminationHandler = { [weak self] _ in
            DispatchQueue.main.async {
                self?.stopped = true
                self?.historyWindow?.model.error = "Monitor stopped. Quit and reopen WriteWatch."
                self?.settingsWindow?.editor.monitorStopped()
                self?.updateIcon()
            }
        }
        do { try process.run() } catch {
            self.error = error.localizedDescription
            stopped = true
            updateIcon()
            return
        }
        DispatchQueue.global(qos: .utility).async { [weak self] in
            var data = Data()
            // This queue task lives for the app's lifetime. Drain Foundation temporaries per read.
            while true {
                let didRead = autoreleasepool {
                    guard let chunk = self?.output.fileHandleForReading.availableData,
                          !chunk.isEmpty else { return false }
                    data.append(chunk)
                    while let end = data.firstIndex(of: 10) {
                        if let snapshot = try? JSONDecoder().decode(MonitorState.self, from: data[..<end]) {
                            DispatchQueue.main.async { self?.received(snapshot) }
                        }
                        data.removeSubrange(...end)
                    }
                    return true
                }
                if !didRead { break }
            }
        }
    }

    func received(_ next: MonitorState) {
        state = next
        settingsWindow?.editor.receive(next.settings, revision: next.revision)
        if let history = next.history {
            historyWindow?.model.snapshot = history
        } else if let error = next.historyError {
            historyWindow?.model.error = error
        }
        busy = false
        if let last = next.error { error = last }
        if !next.alerts.isEmpty {
            unseen = true
            if notifications {
                let content = UNMutableNotificationContent()
                content.title = "Sustained disk writes"
                content.body = next.alerts.prefix(3).map(\.message).joined(separator:"\n")
                UNUserNotificationCenter.current().add(UNNotificationRequest(
                    identifier: UUID().uuidString, content: content, trigger:nil))
            }
        }
        updateIcon()
    }

    func updateIcon() {
        guard let button = status.button else { return }
        let api = !stopped && state?.enabled == true
        let image = unseen ? (api ? bellAPI : bell) : (api ? waveformAPI : waveform)
        button.image = stopped ? warning : image
        button.imagePosition = .imageOnly
        var label = stopped ? "WriteWatch stopped" : "WriteWatch"
        if !stopped && unseen { label += " · New alerts" }
        if api { label += " · REST API enabled" }
        button.setAccessibilityLabel(label)
        button.toolTip = stopped ? label : "\(label) · \(volume(state?.total ?? 0)) written"
    }

    @discardableResult
    func row(_ title: String, _ action: Selector? = nil, symbol: String? = nil, in list: NSMenu? = nil) -> NSMenuItem {
        let item = NSMenuItem(title:title,action:action,keyEquivalent:"")
        item.target = self
        item.isEnabled = action != nil
        if let name = symbol { item.image = NSImage(systemSymbolName:name,accessibilityDescription:nil) }
        (list ?? menu).addItem(item)
        return item
    }

    func menuNeedsUpdate(_ sender: NSMenu) {
        menu.removeAllItems()
        menu.addItem(.sectionHeader(title:"WriteWatch"))
        defer {
            menu.addItem(.separator())
            let status = SMAppService.mainApp.status
            let login = row("Launch at Login", #selector(toggleLogin))
            login.state = status == .enabled ? .on : .off
            if status == .requiresApproval {
                login.title = "Approve Launch at Login…"
                login.state = .mixed
            }
            row("Quit WriteWatch",#selector(quit)).keyEquivalent = "q"
        }
        if let error = error { row(String(error.prefix(70))) }
        if stopped { row("Monitor stopped. Quit and reopen WriteWatch."); return }
        guard let s = state else { row("Starting monitor…"); return }
        let title = s.minutes >= 30 ? "Last 30 min" : "\(s.minutes) min sampled + live"
        let header = row("\(volume(s.total)) written   ·   \(title)")
        header.attributedTitle = NSAttributedString(string:header.title,
             attributes:[.font:NSFont.boldSystemFont(ofSize:14),.foregroundColor:NSColor.labelColor])
        row("\(s.count) processes   ·   Updated every 5 seconds")
        if s.top.isEmpty { row("Waiting for disk activity…") }
        for app in s.top {
            let item = row("\(app.app)    \(volume(app.bytes))",symbol:"app")
            let details = NSMenu()
            row("View App History…", #selector(showAppHistory(_:)), symbol:"chart.bar",
                in:details).representedObject = app.app
            details.addItem(.separator())
            for p in app.processes { row("\(p.name)    \(volume(p.bytes))",in:details) }
            item.submenu = details
            item.isEnabled = true
        }
        row("Write History…", #selector(showHistory), symbol:"chart.bar")
        if !s.unusual.isEmpty {
            let list = NSMenu()
            for writer in s.unusual {
                let label = "\(writer.app)    \(volume(writer.bytes)) today · \(volume(writer.medianBytes)) median"
                let entry = row(label, #selector(showAppHistory(_:)), in: list)
                entry.representedObject = writer.app
                entry.toolTip = "Daily median from \(writer.baselineDays) days. Click for app history."
            }
            let item = row("Unusual Writes Today", symbol:"arrow.up.right.circle.fill")
            item.submenu = list
            item.isEnabled = true
        }
        menu.addItem(.separator())
        menu.addItem(.sectionHeader(title:"Sustained writes"))
        let r = s.rule
        row("\(r["totalMB"]!) MB in \(r["windowMinutes"]!) min   ·   \(r["activeMinutes"]!) active min")
        row("Active at \(r["activeMB"]!) MB/min   ·   \(s.overrides) app overrides")
        row("Alert Settings…", #selector(showSettings), symbol: "slider.horizontal.3").keyEquivalent = ","
        if !s.recent.isEmpty {
            let history = NSMenu()
            for a in s.recent {
                let when = DateFormatter.localizedString(from:Date(timeIntervalSince1970:Double(a.time)),dateStyle:.short,timeStyle:.short)
                row("\(when)   ·   \(a.message)",in:history)
            }
            let recent = row("Recent Alerts",symbol:"clock")
            recent.submenu = history
            recent.isEnabled = true
        }
        row("Show Notification Banners",#selector(toggleBanners)).state = notifications ? .on : .off
        if s.undo { row("Undo Last Rule Change",#selector(undoRule),symbol:"arrow.uturn.backward") }
        menu.addItem(.separator())
        menu.addItem(.sectionHeader(title:"Local access"))
        let api = row("Enable REST API",#selector(toggleAPI))
        api.state = s.enabled ? .on : .off
        api.isEnabled = !busy
        if s.enabled {
            row("127.0.0.1:8765   ·   Read data and edit rules")
            row("Copy API Request",#selector(copyRequest),symbol:"doc.on.doc")
        } else { row("Off   ·   No listening port") }
    }

    func menuDidClose(_ sender: NSMenu) { unseen = false; updateIcon() }

    @objc func showHistory() { openHistory(app: nil) }
    @objc func showAppHistory(_ item: NSMenuItem) {
        openHistory(app: item.representedObject as? String)
    }

    func openHistory(app: String?) {
        if historyWindow == nil {
            let window = HistoryWindow { [weak self] app in self?.refreshHistory(app: app) }
            window.delegate = self
            historyWindow = window
        }
        historyWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate()
        refreshHistory(app: app)
    }

    func refreshHistory(app: String?) {
        guard !stopped, process.isRunning else {
            historyWindow?.model.error = "Monitor stopped. Quit and reopen WriteWatch."
            return
        }
        historyWindow?.model.error = nil
        // Keep even a name containing newlines inside one worker command.
        if let app {
            do {
                let encoded = try JSONEncoder().encode(app)
                send("history " + String(decoding: encoded, as: UTF8.self))
            } catch {
                historyWindow?.model.error = "Unable to request app history."
                return
            }
        } else {
            send("history")
        }
        if let error { historyWindow?.model.error = error }
    }

    @objc func showSettings() {
        if settingsWindow == nil {
            let window = SettingsWindow { [weak self] command in
                guard let self, self.process.isRunning else { return "Monitor stopped." }
                self.send(command)
                return self.error
            }
            window.delegate = self
            settingsWindow = window
            window.editor.request(.read)
        }
        settingsWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate()
    }

    func windowWillClose(_ notification: Notification) {
        if let window = notification.object as? NSWindow {
            if window === historyWindow { historyWindow = nil }
            if window === settingsWindow { settingsWindow = nil }
        }
    }

    func send(_ command: String) {
        guard process.isRunning else { return }
        error = nil
        do { try input.fileHandleForWriting.write(contentsOf:Data((command+"\n").utf8)) }
        catch { self.error = error.localizedDescription }
    }
    @objc func toggleAPI() { busy = true; send(state?.enabled == true ? "off" : "on") }
    @objc func undoRule() { if let s = state { send("undo \(s.revision)") } }
    @objc func copyRequest() {
        let board = NSPasteboard.general
        board.clearContents()
        board.setString(#"curl -q --noproxy '*' -sS -H "@$HOME/Library/Application Support/WriteWatch/api.header" http://127.0.0.1:8765/"#,forType:.string)
    }
    @objc func toggleBanners() {
        if notifications { defaults.set(false,forKey:"banners"); return }
        UNUserNotificationCenter.current().requestAuthorization(options:[.alert]) { allowed,_ in
            DispatchQueue.main.async {
                self.defaults.set(allowed,forKey:"banners")
                if !allowed { self.error = "Enable WriteWatch in System Settings → Notifications." }
            }
        }
    }
    @objc func toggleLogin() {
        let service = SMAppService.mainApp
        error = nil
        do {
            switch service.status {
            case .enabled: try service.unregister()
            case .requiresApproval: SMAppService.openSystemSettingsLoginItems()
            default:
                try service.register()
                if service.status == .requiresApproval { SMAppService.openSystemSettingsLoginItems() }
            }
        } catch {
            self.error = "Launch at Login failed. \(error.localizedDescription)"
        }
    }
    @objc func quit() { NSApp.terminate(nil) }
    func applicationWillTerminate(_ notification: Notification) {
        if process.isRunning {
            send("quit")
            try? input.fileHandleForWriting.close()
            process.waitUntilExit()
        }
    }
}
