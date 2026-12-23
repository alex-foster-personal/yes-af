// Popup.swift -- the floating panel. It judges nothing: the hub's page (ui/popup.html) fetches the asks,
// renders the card and the wings, and posts answers. This file only places the panel, shows or hides
// it, chimes on a new card, and lends it keyboard focus when the user presses the hotkey.
//
// How it avoids stealing focus:
//   1. .accessory activation policy: no Dock tile, never active at launch.
//   2. .nonactivatingPanel: a click on a button does not activate this app.
//   3. orderFrontRegardless(), never makeKeyAndOrderFront, unless the hotkey asked for focus.
//   4. KeyGatedPanel.canBecomeKey is false until the hotkey or the note box: a nonactivating panel that
//      becomes key RECEIVES keystrokes, so a click alone must never make it key.
//   5. FirstMouseWebView accepts the first click, so one click answers (no click-to-focus first).
import AppKit
import WebKit

final class KeyGatedPanel: NSPanel {
    var keyReason: Rules.KeyReason = .none
    override var canBecomeKey: Bool { Rules.mayBecomeKey(keyReason) }
    override var canBecomeMain: Bool { false }
}

final class FirstMouseWebView: WKWebView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    // WebKit's own :hover tracking only runs while the window is key or its app is active, and this panel
    // is neither, so an .activeAlways tracking area tells the page directly.
    private var hoverArea: NSTrackingArea?
    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let hoverArea { removeTrackingArea(hoverArea) }
        let area = NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
                                  owner: self, userInfo: nil)
        addTrackingArea(area)
        hoverArea = area
    }
    override func mouseEntered(with event: NSEvent) {
        super.mouseEntered(with: event)
        evaluateJavaScript("window.AC && AC.hover(true)")
    }
    override func mouseExited(with event: NSEvent) {
        super.mouseExited(with: event)
        evaluateJavaScript("window.AC && AC.hover(false)")
    }
}

@MainActor
final class PopupController: NSObject, WKScriptMessageHandler, WKNavigationDelegate {
    // isolated to the main actor, so watch()'s Task runs its UI calls there
    let panel: KeyGatedPanel
    let webView: FirstMouseWebView
    private let hub: String
    private var lastState: Rules.PageState?
    private var lastLimit: CGFloat = 0
    private var previousApp: NSRunningApplication?
    private var reloadTimer: Timer?
    // a sound that ships with macOS; nothing is bundled
    private let chime = NSSound(named: "Glass")
    private let muted: Bool

    init(hub: String, muted: Bool) {
        self.hub = hub
        self.muted = muted
        let config = WKWebViewConfiguration()
        let controller = WKUserContentController()
        config.userContentController = controller
        webView = FirstMouseWebView(frame: NSRect(x: 0, y: 0, width: 460, height: 300), configuration: config)
        webView.setValue(false, forKey: "drawsBackground")   // transparent: only the card and wings draw
        panel = KeyGatedPanel(contentRect: NSRect(x: 0, y: 0, width: 460, height: 300),
                              styleMask: [.nonactivatingPanel, .borderless], backing: .buffered, defer: false)
        super.init()
        controller.add(self, name: "ac")
        webView.navigationDelegate = self
        panel.contentView = webView
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false                 // the page draws its own shadows per panel
        panel.isFloatingPanel = true
        panel.becomesKeyOnlyIfNeeded = true
        panel.hidesOnDeactivate = false
        panel.level = NSWindow.Level(rawValue: Rules.panelWindowLevel)
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        load()
        watch()
        // Drag by the card's header; the panel then stays where it was put, across restarts.
        NSEvent.addLocalMonitorForEvents(matching: .leftMouseDown) { [weak self] event in
            guard let self, event.window === self.panel, let state = self.lastState else { return event }
            let p = event.locationInWindow
            let drag = Rules.inDragZone(x: p.x, fromTop: self.panel.frame.height - p.y, cardLeft: state.cardLeft, nodrag: state.nodrag)
            guard drag else { return event }
            self.panel.performDrag(with: event)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.05) { MainActor.assumeIsolated { self.saveAnchor() } }
            return nil
        }
    }

    /// WebKit suspends a page whose window is off screen, so a hidden popup's own long-poll never sees
    /// a new ask. This loop only reads the pending COUNT (the page still owns rendering) and brings the
    /// panel back so the page wakes up.
    private func watch() {
        Task { [weak self] in
            var rev = -1
            while let self {
                guard let url = URL(string: "\(self.hub)/api/changes?rev=\(rev)&timeout=25") else { return }
                do {
                    let (data, _) = try await URLSession.shared.data(from: url)
                    let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                    rev = obj?["rev"] as? Int ?? rev
                    let pending = (obj?["pending"] as? [Any])?.count ?? 0
                    if pending > 0 && !self.panel.isVisible {
                        self.log("watch: \(pending) pending while hidden; waking the page")
                        self.panel.orderFrontRegardless()
                        _ = try? await self.webView.evaluateJavaScript("window.AC && AC.kick()")
                    }
                } catch {
                    try? await Task.sleep(nanoseconds: 3_000_000_000)
                }
            }
        }
    }

    private static let anchorKey = "anchor"
    private var anchor: Rules.Anchor? {
        guard let a = UserDefaults.standard.array(forKey: Self.anchorKey) as? [Double], a.count == 2 else { return nil }
        return Rules.Anchor(centreX: a[0], top: a[1])
    }

    private func saveAnchor() {
        guard let state = lastState else { return }
        let a = Rules.anchor(afterDrag: panel.frame, cardLeft: state.cardLeft)
        UserDefaults.standard.set([Double(a.centreX), Double(a.top)], forKey: Self.anchorKey)
        log("moved: card centre x \(Int(a.centreX)), top \(Int(a.top))")
    }

    func load() {
        guard let url = URL(string: hub + "/popup") else { return }
        webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10))
    }

    // MARK: page -> app
    func userContentController(_ ucc: WKUserContentController, didReceive message: WKScriptMessage) {
        // Only the card page may talk to the shell. Wing iframes run agent-supplied HTML and are refused.
        guard message.frameInfo.isMainFrame else { log("[WARN] message from a wing refused"); return }
        guard let body = message.body as? [String: Any], let type = body["type"] as? String else { return }
        switch type {
        case "state":
            guard let state = Rules.parse(body) else { log("[WARN] unparseable state \(body)"); return }
            if state.pending != lastState?.pending { log("state pending=\(state.pending) top=\(state.top ?? "-")") }
            apply(state)
        case "open":
            // a wing's open link: a web page opens in the browser; a path is only revealed in Finder,
            // never launched, because the path comes from whoever posted the ask
            guard let target = body["url"] as? String else { return }
            if let url = URL(string: target), ["http", "https"].contains(url.scheme) {
                NSWorkspace.shared.open(url)
            } else if target.hasPrefix("/"), FileManager.default.fileExists(atPath: target) {
                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: target)])
            } else {
                log("[WARN] open refused or missing: \(target)")
            }
        case "wantKey":
            focus(.note)
        case "unfocus":
            unfocus()
        case "answered":
            log("answered \(body["choice"] as? String ?? "?")")
        default:
            log("unknown message \(type) \(body)")
        }
    }

    private func apply(_ state: Rules.PageState) {
        let chime = Rules.shouldChime(previousTop: lastState?.top, previousQuiet: lastState?.quiet ?? false, state: state)
        let isNew = state.top != nil && state.top != lastState?.top
        lastState = state
        guard state.pending > 0 else {
            if panel.isVisible { panel.orderOut(nil); unfocus() }
            return
        }
        // the screen holding the remembered anchor, else the one under the mouse
        let saved = anchor
        let screen = NSScreen.screens.first(where: { s in saved.map { s.frame.contains(CGPoint(x: $0.centreX, y: $0.top - 1)) } ?? false })
            ?? NSScreen.screens.first(where: { NSMouseInRect(NSEvent.mouseLocation, $0.frame, false) }) ?? NSScreen.main
        guard let visible = screen?.visibleFrame else { return }
        panel.setFrame(Rules.frame(for: state, in: visible, anchor: saved), display: true)
        let limit = Rules.maxPanelHeight(panelTop: panel.frame.maxY, visible: visible)
        if limit != lastLimit {
            lastLimit = limit
            webView.evaluateJavaScript("window.AC && AC.limits({maxPanelHeight: \(Int(limit))})")
        }
        if !panel.isVisible { panel.orderFrontRegardless() }
        if chime && !muted {
            self.chime?.stop()
            self.chime?.play()
        }
        if isNew {
            log("showing \(state.top ?? "?") sound=\(chime && !muted) quiet=\(state.quiet) (\(state.pending) pending, \(state.urgency ?? "normal")) at \(panel.frame) on \(visible) visible=\(panel.isVisible)")
        }
    }

    // MARK: focus
    func focus(_ reason: Rules.KeyReason) {
        guard panel.isVisible else { return }
        if !NSApp.isActive { previousApp = NSWorkspace.shared.frontmostApplication }
        panel.keyReason = reason
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKey()
        panel.makeFirstResponder(webView)
        webView.evaluateJavaScript("window.AC && AC.focus(true)")
    }

    func unfocus() {
        guard panel.keyReason != .none else { return }
        panel.keyReason = .none
        webView.evaluateJavaScript("window.AC && AC.focus(false)")
        panel.resignKey()
        if let app = previousApp, app != NSRunningApplication.current { app.activate() }
        previousApp = nil
    }

    // MARK: hub reachability: the page long-polls; if the page itself failed to load, retry
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        log("[WARN] hub \(hub) not answering: \(error.localizedDescription); retrying in 10s")
        reloadTimer?.invalidate()
        reloadTimer = Timer.scheduledTimer(withTimeInterval: 10, repeats: false) { [weak self] _ in
            Task { @MainActor in self?.load() }
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        log("[OK] page loaded from \(hub)")
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        log("[WARN] web content process died; reloading")
        load()
    }

    private func log(_ text: String) {
        let stamp = ISO8601DateFormatter().string(from: Date())
        FileHandle.standardError.write("\(stamp) \(text)\n".data(using: .utf8)!)
    }
}
