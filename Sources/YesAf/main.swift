// yes-af popup -- see README.md. The hub is a separate process: `python3 yes_af.py serve`.
//
//   (no flag)    run the popup
//   --focus      make the running popup take the keyboard (what the hotkey does)
//   --selftest   check the pure rules
import AppKit
import Foundation

let focusNotification = Notification.Name("\(Rules.bundleID).focus")

func fail(_ text: String, _ code: Int32 = 1) -> Never {
    FileHandle.standardError.write("[ERROR] \(text)\n".data(using: .utf8)!)
    exit(code)
}

func configuredHub() -> String {
    let env = ProcessInfo.processInfo.environment
    let stored = UserDefaults.standard.string(forKey: "hub")
    guard let hub = Rules.hubURL(env: env, defaultsValue: stored), URL(string: hub) != nil else {
        fail("the hub setting '\(env["YES_AF_HUB"] ?? stored ?? "")' is not an http(s) URL. "
             + "Fix YES_AF_HUB, or run: defaults delete \(Rules.bundleID) hub")
    }
    return hub
}

// MARK: - selftest
func runSelftest() -> Int32 {
    var failed = 0
    func check(_ what: String, _ ok: Bool) {
        print("\(ok ? "[OK]  " : "[FAIL]") \(what)")
        if !ok { failed += 1 }
    }
    func state(pending: Int = 1, width: CGFloat = 500, height: CGFloat = 320, cardLeft: CGFloat = 30,
               top: String? = "a", urgency: String? = nil) -> Rules.PageState {
        Rules.PageState(pending: pending, width: width, height: height, cardLeft: cardLeft, top: top, urgency: urgency)
    }
    let screen = CGRect(x: 0, y: 0, width: 1728, height: 1080)
    let bare = state()
    let f = Rules.frame(for: bare, in: screen)
    check("a card alone is centred on the screen", abs((f.minX + 30 + Rules.cardWidth / 2) - screen.midX) <= 1)
    check("the card itself lands 8 pt under the top edge (page padding 30)", f.maxY - 30 == screen.maxY - 8)
    let g = Rules.frame(for: state(width: 1250, height: 440, cardLeft: 396), in: screen)
    check("opening a left wing keeps the card where it was", abs((g.minX + 396 + Rules.cardWidth / 2) - screen.midX) <= 1)
    let h = Rules.frame(for: state(width: 1700, height: 440, cardLeft: 1200), in: screen)
    check("a wide wing never pushes the panel off screen", h.minX >= screen.minX && h.maxX <= screen.maxX)
    let moved = Rules.frame(for: bare, in: screen, anchor: Rules.Anchor(centreX: 400, top: 700))
    check("a dragged card comes back where it was put", abs((moved.minX + 30 + Rules.cardWidth / 2) - 400) <= 1 && moved.maxY == 700)
    let off = Rules.frame(for: bare, in: screen, anchor: Rules.Anchor(centreX: 99_999, top: 99_999))
    check("a remembered spot off this screen is pulled back on", off.maxX <= screen.maxX && off.maxY <= screen.maxY - Rules.topMargin)
    let a = Rules.anchor(afterDrag: CGRect(x: 100, y: 200, width: 500, height: 300), cardLeft: 30)
    check("the anchor saved after a drag round-trips",
          Rules.frame(for: state(height: 300), in: screen, anchor: a).origin == CGPoint(x: 100, y: 200))
    check("the header drags the card", Rules.inDragZone(x: 60, fromTop: 40, cardLeft: 30))
    let links = [CGRect(x: 200, y: 34, width: 60, height: 20)]
    check("a control in the header is a click, not a drag", !Rules.inDragZone(x: 220, fromTop: 44, cardLeft: 30, nodrag: links))
    check("empty header space beside a control still drags", Rules.inDragZone(x: 120, fromTop: 44, cardLeft: 30, nodrag: links))
    check("the page's nodrag rects parse", Rules.parse(["type": "state", "pending": 1, "width": 500, "height": 300, "cardLeft": 30, "nodrag": [[1, 2, 3, 4]]])?.nodrag == [CGRect(x: 1, y: 2, width: 3, height: 4)])
    check("the answer buttons are not a drag handle", !Rules.inDragZone(x: 60, fromTop: 200, cardLeft: 30))
    check("the note may grow until 50 pt above the Dock", Rules.maxPanelHeight(panelTop: 1000, visible: CGRect(x: 0, y: 90, width: 100, height: 910)) == 860)
    check("a click alone never makes the panel key", !Rules.mayBecomeKey(.none))
    check("the hotkey and the note box may make it key", Rules.mayBecomeKey(.hotkey) && Rules.mayBecomeKey(.note))
    check("a new card chimes", Rules.shouldChime(previousTop: "a", state: state(top: "b")))
    check("the same card re-rendering does not chime", !Rules.shouldChime(previousTop: "b", state: state(top: "b")))
    var hush = state(top: "b", urgency: "now")
    hush.quiet = true
    check("a quiet card never chimes, even urgent", !Rules.shouldChime(previousTop: nil, state: hush))
    hush.quiet = false
    check("the card uncovered by a quiet one does not chime", !Rules.shouldChime(previousTop: "q", previousQuiet: true, state: hush))
    check("the same card does chime when nothing is quiet", Rules.shouldChime(previousTop: "q", state: hush))
    check("quiet survives parsing", Rules.parse(["type": "state", "pending": 1, "width": 1, "height": 1, "cardLeft": 0, "quiet": true])?.quiet == true)
    check("an empty queue never chimes", !Rules.shouldChime(previousTop: nil, state: state(pending: 0, top: nil)))
    check("env hub wins over defaults", Rules.hubURL(env: ["YES_AF_HUB": "http://x:1/"], defaultsValue: "http://y:2") == "http://x:1")
    check("no setting means the loopback hub", Rules.hubURL(env: [:], defaultsValue: nil) == Rules.defaultHub)
    check("a non-http hub value is an error, not a guess", Rules.hubURL(env: ["YES_AF_HUB": "ftp://x"], defaultsValue: nil) == nil)
    check("the page state message parses", Rules.parse(["type": "state", "pending": 2, "width": 452, "height": 300, "cardLeft": 6, "top": "x"])?.pending == 2)
    check("a non-state message does not parse as state", Rules.parse(["type": "open", "pending": 2]) == nil)
    check("the panel stays under the status-bar level", Rules.panelWindowLevel < 25)
    print(failed == 0 ? "[OK] selftest passed" : "[FAIL] \(failed) check(s) failed")
    return failed == 0 ? 0 : 1
}

// MARK: - entry
let arguments = Array(CommandLine.arguments.dropFirst())
switch arguments.first {
case nil:
    break
case "--selftest":
    exit(runSelftest())
case "--focus":
    // object = the hub: a popup watching another hub ignores it
    let hub = configuredHub()
    DistributedNotificationCenter.default().postNotificationName(focusNotification, object: hub,
                                                                userInfo: nil, deliverImmediately: true)
    print("[OK] asked the popup for \(hub) to take focus")
    exit(0)
case "--help":
    print("""
    yes-af popup: agent questions in a floating card that does not take your keyboard.
      (no flag)  run the popup
      --focus    make the running popup take the keyboard (what \(Rules.hotkeyDescription) does)
      --selftest check the pure rules
    The hub and the asking side are yes_af.py (see README.md).
    """)
    exit(0)
default:
    fail("unknown argument '\(arguments[0])' -- see --help", 2)
}

let hub = configuredHub()
let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let popup = MainActor.assumeIsolated {
    PopupController(hub: hub, muted: UserDefaults.standard.bool(forKey: "mute"))
}
let hotkey = HotKey { MainActor.assumeIsolated { popup.focus(.hotkey) } }
DistributedNotificationCenter.default().addObserver(forName: focusNotification, object: hub, queue: .main) { _ in
    MainActor.assumeIsolated { popup.focus(.hotkey) }
}
FileHandle.standardError.write("[OK] popup up, hub \(hub), hotkey \(hotkey == nil ? "NOT registered" : Rules.hotkeyDescription)\n".data(using: .utf8)!)
app.run()
