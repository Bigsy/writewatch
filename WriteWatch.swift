import AppKit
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
struct State: Decodable {
    let enabled, undo: Bool
    let count, minutes, total, overrides, revision: Int
    let top: [Writer]
    let alerts, recent: [Alert]
    let rule: [String:Int]
    let error: String?
}

func volume(_ n: Int) -> String {
    ByteCountFormatter.string(fromByteCount: Int64(n), countStyle: .decimal)
}

final class WriteWatch: NSObject, NSApplicationDelegate, NSMenuDelegate {
    let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    // A template lets AppKit tint the waveform for the current menu bar.
    private let waveform: NSImage = {
        let icon = NSImage(size: NSSize(width: 20, height: 18), flipped: false) { _ in
            let path = NSBezierPath()
            path.lineWidth = 2
            path.lineCapStyle = .round
            path.lineJoinStyle = .round
            path.move(to: NSPoint(x: 1, y: 14))
            for point in [(4, 14), (7, 4), (10, 13), (13, 4), (16, 14), (19, 14)] {
                path.line(to: NSPoint(x: point.0, y: point.1))
            }
            NSColor.black.setStroke()
            path.stroke()
            return true
        }
        icon.isTemplate = true
        icon.accessibilityDescription = "WriteWatch"
        return icon
    }()
    let menu = NSMenu()
    let process = Process()
    let input = Pipe(), output = Pipe()
    let defaults = UserDefaults.standard
    var state: State?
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
                        if let snapshot = try? JSONDecoder().decode(State.self, from: data[..<end]) {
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

    func received(_ next: State) {
        state = next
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
        let button = status.button
        if stopped || unseen {
            let symbol = stopped ? "exclamationmark.triangle" : "bell.badge.fill"
            button?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: "WriteWatch")
        } else {
            button?.image = waveform
        }
        button?.imagePosition = .imageLeading
        button?.title = stopped ? " !" : (state?.enabled == true ? " API" : "")
        button?.toolTip = stopped ? "WriteWatch stopped" : "WriteWatch  ·  \(volume(state?.total ?? 0)) written"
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
            for p in app.processes { row("\(p.name)    \(volume(p.bytes))",in:details) }
            item.submenu = details
            item.isEnabled = true
        }
        menu.addItem(.separator())
        menu.addItem(.sectionHeader(title:"Sustained writes"))
        let r = s.rule
        row("\(r["totalMB"]!) MB in \(r["windowMinutes"]!) min   ·   \(r["activeMinutes"]!) active min")
        row("Active at \(r["activeMB"]!) MB/min   ·   \(s.overrides) app overrides")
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
    @objc func quit() { NSApp.terminate(nil) }
    func applicationWillTerminate(_ notification: Notification) {
        if process.isRunning {
            send("quit")
            try? input.fileHandleForWriting.close()
            process.waitUntilExit()
        }
    }
}

let app = NSApplication.shared
let delegate = WriteWatch()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
