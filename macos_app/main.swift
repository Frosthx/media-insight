import Cocoa
import Foundation

/// Pure thin macOS menu bar client for media-insight.
///
/// The backend server runs independently as a headless launchd daemon
/// (com.local.media-insight). This app never spawns or owns the Python
/// server process, so rebuilding or quitting it never interrupts the service.
final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private let launchdLabel = "com.local.media-insight"
    private let envFiles = [
        NSHomeDirectory() + "/.config/media-insight/env",
        NSHomeDirectory() + "/.config/bili-summarizer-server/env",
    ]

    private var statusItem: NSStatusItem!
    private var statusMenuItem: NSMenuItem!
    private var healthTimer: Timer?
    private var healthTask: URLSessionDataTask?

    private var serverURL = "http://127.0.0.1:8787"
    private var apiToken = ""
    private var dataDir = NSHomeDirectory() + "/.local/share/media-insight"
    private var notesDir = NSHomeDirectory() + "/.local/share/media-insight/notes"
    private var logFile = NSHomeDirectory() + "/.local/share/media-insight/logs/server.log"

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        loadConfig()
        if isAnotherInstanceRunning() {
            openWebUI()
            NSApp.terminate(nil)
            return
        }
        setupMenuBar()
        refreshHealth()
        healthTimer = Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            self?.refreshHealth()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        healthTimer?.invalidate()
        healthTask?.cancel()
    }

    private func isAnotherInstanceRunning() -> Bool {
        guard let bundleId = Bundle.main.bundleIdentifier else { return false }
        let running = NSRunningApplication.runningApplications(withBundleIdentifier: bundleId)
        return running.count > 1
    }

    private func expandTilde(_ path: String) -> String {
        return (path as NSString).expandingTildeInPath
    }

    private func stripMatchingQuotes(_ value: String) -> String {
        if value.count >= 2 {
            if (value.hasPrefix("\"") && value.hasSuffix("\"")) || (value.hasPrefix("'") && value.hasSuffix("'")) {
                return String(value.dropFirst().dropLast())
            }
        }
        return value
    }

    private func loadConfig() {
        var env = ProcessInfo.processInfo.environment
        for envFile in envFiles {
            if let content = try? String(contentsOfFile: envFile, encoding: .utf8) {
                for rawLine in content.components(separatedBy: .newlines) {
                    let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
                    if line.isEmpty || line.hasPrefix("#") { continue }
                    if let idx = line.firstIndex(of: "=") {
                        let k = String(line[..<idx]).trimmingCharacters(in: .whitespaces)
                        let rawV = String(line[line.index(after: idx)...]).trimmingCharacters(in: .whitespaces)
                        let v = stripMatchingQuotes(rawV)
                        if !k.isEmpty && (env[k] ?? "").isEmpty { env[k] = v }
                    }
                }
                break
            }
        }

        if let explicitURL = env["MEDIA_INSIGHT_SERVER_URL"] ?? env["BILI_SERVER_URL"],
           !explicitURL.trimmingCharacters(in: .whitespaces).isEmpty {
            serverURL = explicitURL.trimmingCharacters(in: .whitespaces).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        } else {
            var host = (env["BILI_SERVER_HOST"] ?? "127.0.0.1").trimmingCharacters(in: .whitespaces)
            if host.isEmpty || host == "0.0.0.0" || host == "::" { host = "127.0.0.1" }
            let port = (env["BILI_SERVER_PORT"] ?? "8787").trimmingCharacters(in: .whitespaces)
            serverURL = "http://\(host):\(port.isEmpty ? "8787" : port)"
        }

        apiToken = env["BILI_API_TOKEN"] ?? ""
        dataDir = expandTilde(env["MEDIA_INSIGHT_DATA_DIR"] ?? "~/.local/share/media-insight")
        notesDir = expandTilde(env["BILI_NOTES_DIR"] ?? "\(dataDir)/notes")
        logFile = expandTilde(env["BILI_LOG_FILE"] ?? "\(dataDir)/logs/server.log")
    }

    private func setupMenuBar() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            if let img = NSImage(systemSymbolName: "play.tv.fill", accessibilityDescription: "MediaInsight") {
                img.isTemplate = true
                btn.image = img
            } else {
                btn.title = "MI"
            }
            btn.toolTip = "MediaInsight 客户端"
        }

        let menu = NSMenu()
        menu.delegate = self
        statusMenuItem = NSMenuItem(title: "状态：检测中...", action: nil, keyEquivalent: "")
        statusMenuItem.isEnabled = false
        menu.addItem(statusMenuItem)
        menu.addItem(.separator())

        menu.addItem(makeItem("打开网页界面", #selector(openWebUI), "o"))
        menu.addItem(makeItem("提交剪贴板链接", #selector(submitClipboard), "v"))
        menu.addItem(.separator())

        menu.addItem(makeItem("打开笔记目录", #selector(openNotesDir), ""))
        menu.addItem(makeItem("查看服务日志", #selector(openServiceLog), ""))
        menu.addItem(makeItem("重启后台守护服务", #selector(restartDaemon), "r"))
        menu.addItem(.separator())

        menu.addItem(makeItem("退出菜单栏图标（后台继续运行）", #selector(quitClient), "q"))
        statusItem.menu = menu
    }

    func menuWillOpen(_ menu: NSMenu) {
        loadConfig()
        refreshHealth()
    }

    private func makeItem(_ title: String, _ action: Selector, _ key: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
        item.target = self
        return item
    }

    private func refreshHealth() {
        healthTask?.cancel()
        guard let url = URL(string: "\(serverURL)/api/health") else { return }
        var req = URLRequest(url: url)
        req.timeoutInterval = 3.0
        let task = URLSession.shared.dataTask(with: req) { [weak self] _, resp, err in
            if let urlErr = err as? URLError, urlErr.code == .cancelled { return }
            DispatchQueue.main.async {
                guard let self = self else { return }
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                if err == nil && (200...299).contains(code) {
                    self.statusMenuItem.title = "状态：在线 (\(self.serverURL))"
                } else {
                    self.statusMenuItem.title = "状态：未连接 (\(self.serverURL))"
                }
            }
        }
        healthTask = task
        task.resume()
    }

    @objc private func openWebUI() {
        if let url = URL(string: "\(serverURL)/") {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func openNotesDir() {
        try? FileManager.default.createDirectory(atPath: notesDir, withIntermediateDirectories: true)
        NSWorkspace.shared.open(URL(fileURLWithPath: notesDir))
    }

    @objc private func openServiceLog() {
        let dir = (logFile as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        if !FileManager.default.fileExists(atPath: logFile) {
            FileManager.default.createFile(atPath: logFile, contents: nil)
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: logFile))
    }

    @objc private func restartDaemon() {
        let uid = getuid()
        let label = launchdLabel
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
            p.arguments = ["kickstart", "-k", "gui/\(uid)/\(label)"]
            do {
                try p.run()
                p.waitUntilExit()
                if p.terminationStatus == 0 {
                    self?.notify("已触发后台服务重启")
                } else {
                    self?.notify("未检测到 launchd 服务，请先运行 scripts/install_launchd.sh")
                }
            } catch {
                self?.notify("重启失败：\(error.localizedDescription)")
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
                self?.refreshHealth()
            }
        }
    }

    @objc private func submitClipboard() {
        guard let text = NSPasteboard.general.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty else {
            notify("剪贴板为空，请先复制链接或分享文案")
            return
        }
        guard let url = URL(string: "\(serverURL)/api/tasks"),
              let body = try? JSONSerialization.data(withJSONObject: ["source": text]) else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !apiToken.isEmpty { req.setValue(apiToken, forHTTPHeaderField: "X-API-Key") }
        req.httpBody = body
        URLSession.shared.dataTask(with: req) { [weak self] data, resp, err in
            if let err = err { self?.notify("提交失败：\(err.localizedDescription)"); return }
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            if (200...299).contains(code) {
                self?.notify("已提交分析任务")
            } else {
                let msg = data.flatMap { String(data: $0, encoding: .utf8) } ?? "HTTP \(code)"
                self?.notify("提交失败：\(msg)")
            }
        }.resume()
    }

    private func notify(_ text: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        p.arguments = [
            "-e", "on run argv",
            "-e", "display notification (item 1 of argv) with title \"MediaInsight\"",
            "-e", "end run",
            "--", text,
        ]
        try? p.run()
    }

    @objc private func quitClient() {
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
