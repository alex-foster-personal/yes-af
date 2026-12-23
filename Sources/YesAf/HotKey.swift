// HotKey.swift -- one global hotkey through Carbon's RegisterEventHotKey, which needs no TCC grant
// (an event tap would need Input Monitoring).
import Carbon
import Foundation

final class HotKey {
    private var ref: EventHotKeyRef?
    private var handler: EventHandlerRef?
    private let action: () -> Void

    /// keyCode 49 = space; modifiers controlKey | optionKey.
    init?(keyCode: UInt32 = 49, modifiers: UInt32 = UInt32(controlKey | optionKey), action: @escaping () -> Void) {
        self.action = action
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let me = Unmanaged.passUnretained(self).toOpaque()
        let installed = InstallEventHandler(GetApplicationEventTarget(), { _, _, user in
            guard let user else { return noErr }
            Unmanaged<HotKey>.fromOpaque(user).takeUnretainedValue().action()
            return noErr
        }, 1, &spec, me, &handler)
        let id = EventHotKeyID(signature: OSType(0x5945_5341), id: 1)   // 'YESA'
        let registered = RegisterEventHotKey(keyCode, modifiers, id, GetApplicationEventTarget(), 0, &ref)
        guard installed == noErr, registered == noErr else {
            FileHandle.standardError.write("[ERROR] hotkey \(Rules.hotkeyDescription) not registered (\(registered)): another app holds it\n".data(using: .utf8)!)
            return nil
        }
    }

    deinit {
        if let ref { UnregisterEventHotKey(ref) }
        if let handler { RemoveEventHandler(handler) }
    }
}
