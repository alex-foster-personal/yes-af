// Rules.swift -- the pure decisions the popup makes, so --selftest can drive them with fixtures.
import Foundation

enum Rules {
    /// Floats above ordinary windows and stays under the status-bar level (25).
    static let panelWindowLevel = 23
    static let cardWidth: CGFloat = 440
    static let topMargin: CGFloat = -22   // the page pads 30 px for shadows, so the card lands 8 px under the menu bar
    static let defaultHub = "http://127.0.0.1:9475"
    static let bundleID = "io.github.alex-foster-personal.yes-af"
    /// ctrl+option+space: makes the popup key so Y/N/M/E/C, Tab (note) and 1-9 (wings) work.
    static let hotkeyDescription = "⌃⌥Space"

    /// What the page reports after every render: how big it is and where the card sits inside it.
    struct PageState: Equatable {
        var pending: Int
        var width: CGFloat
        var height: CGFloat
        var cardLeft: CGFloat
        var top: String?
        var urgency: String?
        var nodrag: [CGRect] = []
        var quiet = false
    }

    static func parse(_ body: [String: Any]) -> PageState? {
        guard body["type"] as? String == "state",
              let pending = body["pending"] as? Int,
              let width = (body["width"] as? NSNumber).map({ CGFloat($0.doubleValue) }),
              let height = (body["height"] as? NSNumber).map({ CGFloat($0.doubleValue) }),
              let cardLeft = (body["cardLeft"] as? NSNumber).map({ CGFloat($0.doubleValue) })
        else { return nil }
        let nodrag = (body["nodrag"] as? [[NSNumber]] ?? []).compactMap { r -> CGRect? in
            r.count == 4 ? CGRect(x: r[0].doubleValue, y: r[1].doubleValue, width: r[2].doubleValue, height: r[3].doubleValue) : nil
        }
        return PageState(pending: pending, width: width, height: height, cardLeft: cardLeft,
                         top: body["top"] as? String, urgency: body["urgency"] as? String, nodrag: nodrag, quiet: body["quiet"] as? Bool ?? false)
    }

    /// Where the user last dragged the card: its centre x and the panel's top edge, in screen points.
    struct Anchor: Equatable { var centreX: CGFloat; var top: CGFloat }

    /// Panel frame: the CARD stays centred under the menu bar (or where it was dragged) however many
    /// wings open either side, clamped so a wide wing never pushes the panel off the screen.
    static func frame(for state: PageState, in visible: CGRect, anchor: Anchor? = nil) -> CGRect {
        let width = min(state.width, visible.width)
        let height = min(max(state.height, 60), visible.height)
        let cardCentre = state.cardLeft + cardWidth / 2
        var x = (anchor?.centreX ?? visible.midX) - cardCentre
        x = min(max(x, visible.minX), visible.maxX - width)
        var y = (anchor?.top ?? visible.maxY - topMargin) - height
        y = min(max(y, visible.minY), visible.maxY - height - topMargin)
        return CGRect(x: x.rounded(), y: y.rounded(), width: width.rounded(), height: height.rounded())
    }

    /// The drag handle is the card's header row (page padding 30, header ~30 tall), minus its right end,
    /// where the stack arrows and the live light sit. `fromTop` is measured down from the panel's top edge.
    /// A click on the header's controls (chips, arrows, light) is a click, never a drag.
    static func inDragZone(x: CGFloat, fromTop: CGFloat, cardLeft: CGFloat, nodrag: [CGRect] = []) -> Bool {
        guard x >= cardLeft && x <= cardLeft + cardWidth && fromTop >= 30 && fromTop <= 62 else { return false }
        return !nodrag.contains { $0.contains(CGPoint(x: x, y: fromTop)) }
    }

    /// How tall the panel may grow (the note expands as the user types) before its bottom is 50 pt above the Dock.
    static let dockClearance: CGFloat = 50
    static func maxPanelHeight(panelTop: CGFloat, visible: CGRect) -> CGFloat {
        max(200, panelTop - visible.minY - dockClearance)
    }

    /// Anchor to remember after a drag ends.
    static func anchor(afterDrag frame: CGRect, cardLeft: CGFloat) -> Anchor {
        Anchor(centreX: frame.minX + cardLeft + cardWidth / 2, top: frame.maxY)
    }

    /// Whether the panel may become key. Only after the hotkey, or a click into the note box (the user
    /// asked to type). A click on a button never makes it key, so typing elsewhere is never interrupted.
    enum KeyReason { case none, hotkey, note }
    static func mayBecomeKey(_ reason: KeyReason) -> Bool { reason != .none }

    /// A new top card plays the sound; the same card re-rendering (a wing opened) does not.
    /// A quiet card never plays it, and neither does whatever is uncovered or shown
    /// straight after one: answering a quiet card must not ring the next card.
    static func shouldChime(previousTop: String?, previousQuiet: Bool = false, state: PageState) -> Bool {
        guard state.pending > 0, !state.quiet, !previousQuiet, let top = state.top else { return false }
        return top != previousTop
    }

    /// Hub URL: YES_AF_HUB, then `defaults write <bundle id> hub <url>`, then loopback.
    /// nil when a value is set but is not an http(s) URL: the app stops rather than guess.
    static func hubURL(env: [String: String], defaultsValue: String?) -> String? {
        guard let c = env["YES_AF_HUB"] ?? defaultsValue else { return defaultHub }
        guard c.hasPrefix("http://") || c.hasPrefix("https://") else { return nil }
        return c.hasSuffix("/") ? String(c.dropLast()) : c
    }
}
