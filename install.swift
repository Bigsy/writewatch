// Run with make install. Stage on the target volume so upgrades are atomic.
import AppKit

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data("WriteWatch: \(message)\n".utf8))
    exit(1)
}

guard CommandLine.arguments.count == 3, !CommandLine.arguments[2].isEmpty else {
    fail("Expected the built app and an installation directory.")
}
let files = FileManager.default
let source = URL(fileURLWithPath: CommandLine.arguments[1]).standardizedFileURL
let folder = URL(fileURLWithPath: CommandLine.arguments[2]).standardizedFileURL
let target = folder.appendingPathComponent("WriteWatch.app")
let identifier = "local.writewatch.app"
guard Bundle(url: source)?.bundleIdentifier == identifier else {
    fail("Unexpected app at \(source.path).")
}
let sourcePath = source.resolvingSymlinksInPath().path
let targetPath = target.resolvingSymlinksInPath().path
guard targetPath != sourcePath, !targetPath.hasPrefix(sourcePath + "/") else {
    fail("Choose a destination outside the built app.")
}

func install() throws {
    try files.createDirectory(at: folder, withIntermediateDirectories: true)
    let updating = files.fileExists(atPath: target.path)
    if updating {
        guard try target.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink != true,
              Bundle(url: target)?.bundleIdentifier == identifier else {
            fail("Refusing to replace an unrelated app or symlink at \(target.path).")
        }
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: identifier)
        if running.contains(where: { $0.bundleURL?.resolvingSymlinksInPath().path == targetPath }) {
            fail("Quit the installed WriteWatch from the menu bar, then run make install again.")
        }
    }

    let staging = folder.appendingPathComponent(".writewatch-\(UUID().uuidString)")
    try files.createDirectory(at: staging, withIntermediateDirectories: false)
    defer { try? files.removeItem(at: staging) }
    let copy = staging.appendingPathComponent(target.lastPathComponent)
    try files.copyItem(at: source, to: copy)
    let verify = Process()
    verify.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
    verify.arguments = ["--verify", "--strict", copy.path]
    try verify.run()
    verify.waitUntilExit()
    guard verify.terminationStatus == 0 else {
        throw CocoaError(.executableLoad)
    }
    let mode = updating ? RENAME_SWAP : RENAME_EXCL
    guard renamex_np(copy.path, target.path, UInt32(mode)) == 0 else {
        throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    print("Installed \(target.path)")
}

do { try install() } catch { fail(error.localizedDescription) }
