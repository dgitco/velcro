import AppKit
import AVFoundation
import Carbon.HIToolbox
import Combine

/// "ctrl+alt+r" → a Carbon key code and modifier mask. Same words the Windows build reads.
struct HotKeySpec: Equatable {
    var keyCode: UInt32
    var modifiers: UInt32

    private static let keys: [String: UInt32] = [
        "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12,
        "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23,
        "9": 25, "7": 26, "8": 28, "0": 29, "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40,
        "n": 45, "m": 46,
        "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101,
        "f10": 109, "f11": 103, "f12": 111,
    ]

    /// Needs at least one modifier, so a plain letter can never take over typing.
    static func parse(_ text: String) -> HotKeySpec? {
        var mask: UInt32 = 0
        var key: UInt32?
        for word in text.lowercased().split(separator: "+").map({ $0.trimmingCharacters(in: .whitespaces) }) {
            switch word {
            case "ctrl", "control": mask |= UInt32(controlKey)
            case "alt", "opt", "option": mask |= UInt32(optionKey)
            case "shift": mask |= UInt32(shiftKey)
            case "cmd", "command": mask |= UInt32(cmdKey)
            default:
                guard key == nil, let code = keys[word] else { return nil }
                key = code
            }
        }
        guard let key, mask != 0 else { return nil }
        return HotKeySpec(keyCode: key, modifiers: mask)
    }
}

/// A global shortcut starts a recording; pressing it again stops it and uploads the file the way
/// `velcro import --files` does, so the server sees it like any recorder import.
@MainActor
final class HotkeyRecorder: ObservableObject {
    static let shared = HotkeyRecorder()

    @Published private(set) var recording = false
    @Published private(set) var elapsed = 0
    /// Why the shortcut isn't active (bad value, taken by another app), for the settings pane.
    @Published private(set) var hotkeyError = ""

    private var hotKeyRef: EventHotKeyRef?
    private var handler: EventHandlerRef?
    private var recorder: AVAudioRecorder?
    private var ticker: Timer?
    private var current = ""
    private var startedAt = Date()
    private var settled = false
    private var uploading = false
    private var registered = "\u{0}"
    private var subscription: AnyCancellable?
    private let store = Store.shared

    static var folder: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("velcro/hotkey", isDirectory: true)
    }
    /// Recordings stay here until an import accepts them, so a failed one is tried again.
    static var pending: URL { folder.appendingPathComponent("pending", isDirectory: true) }

    func start() {
        installHandler()
        subscription = store.$settings.receive(on: DispatchQueue.main).sink { [weak self] _ in self?.register(); self?.settleOnce() }
    }

    var hotkeyText: String { store.setting("record.hotkey") }

    // MARK: Shortcut

    private func installHandler() {
        var spec = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(GetApplicationEventTarget(), { _, _, _ in
            Task { @MainActor in HotkeyRecorder.shared.toggle() }
            return noErr
        }, 1, &spec, nil, &handler)
    }

    private func register() {
        let text = hotkeyText
        guard text != registered else { return }
        registered = text
        if let ref = hotKeyRef { UnregisterEventHotKey(ref); hotKeyRef = nil }
        guard !text.isEmpty else { hotkeyError = ""; return }
        guard let spec = HotKeySpec.parse(text) else {
            hotkeyError = "Use modifiers plus one key, like ctrl+alt+r"
            return
        }
        let id = EventHotKeyID(signature: OSType(0x56454C43), id: 1)  // 'VELC'
        let status = RegisterEventHotKey(spec.keyCode, spec.modifiers, id, GetApplicationEventTarget(), 0, &hotKeyRef)
        hotkeyError = status == noErr ? "" : "Another app already uses \(text)"
        NSLog("velcro hotkey \(text): \(status == noErr ? "registered" : "failed \(status)")")
    }

    // MARK: Recording

    func toggle() { recording ? stop() : begin() }

    private func begin() {
        guard !store.setting("import.dest").isEmpty else {
            Notifier.post("Choose where recordings go first (Settings → Import → Folder)")
            SettingsWindow.show(tab: .imports)
            return
        }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized: record()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { ok in
                // Don't start here: the prompt can be answered days later, by someone who never pressed the shortcut.
                Task { @MainActor in
                    Notifier.post(ok ? "Microphone allowed. Press \(HotkeyRecorder.shared.hotkeyText) again to start recording."
                                     : "velcro can't use the microphone. Allow it in System Settings → Privacy & Security → Microphone.")
                }
            }
        default:
            Notifier.post("velcro can't use the microphone. Allow it in System Settings → Privacy & Security → Microphone.")
        }
    }

    private func record() {
        try? FileManager.default.createDirectory(at: Self.pending, withIntermediateDirectories: true)
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.dateFormat = "yyyyMMddHHmmss"
        let url = Self.pending.appendingPathComponent(f.string(from: Date()) + ".m4a")
        let settings: [String: Any] = [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: 16000, AVNumberOfChannelsKey: 1,
            AVEncoderAudioQualityKey: AVAudioQuality.high.rawValue,
        ]
        guard let r = try? AVAudioRecorder(url: url, settings: settings), r.record() else {
            Notifier.post("Couldn't start recording")
            return
        }
        recorder = r
        current = url.path
        startedAt = Date()
        elapsed = 0
        recording = true
        let timer = Timer(timeInterval: 1, repeats: true) { _ in
            Task { @MainActor in HotkeyRecorder.shared.tick() }
        }
        RunLoop.main.add(timer, forMode: .common)  // keeps counting while a menu or file panel is open
        ticker = timer
    }

    private func tick() {
        if let recorder { elapsed = Int(recorder.currentTime) }
    }

    func stop() {
        guard recording else { return }
        finishFile()
        // A double tap isn't a recording. Not the recorder's own time: that reads 0 if it stopped by itself (a full disk).
        guard Date().timeIntervalSince(startedAt) >= 1 else {
            try? FileManager.default.removeItem(atPath: current)
            return
        }
        uploadPending()
    }

    /// Closes the file so it can be played; an m4a left open is unreadable. On quit this is all there is
    /// time for, and the next launch uploads it.
    func finishFile() {
        guard let recorder else { return }
        ticker?.invalidate()
        ticker = nil
        recorder.stop()
        self.recorder = nil
        recording = false
    }

    /// An import already running (a recorder just plugged in) finishes first; the files stay put meanwhile.
    private func uploadPending() {
        guard !uploading else { return }
        if Importer.shared.running {
            uploading = true
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
                HotkeyRecorder.shared.uploading = false
                HotkeyRecorder.shared.uploadPending()
            }
            return
        }
        let names = (try? FileManager.default.contentsOfDirectory(atPath: Self.pending.path)) ?? []
        let files = names.filter { $0.hasSuffix(".m4a") }.sorted().map { Self.pending.appendingPathComponent($0) }
            .filter { !(recording && $0.path == current) }
        guard !files.isEmpty else { return }
        Importer.shared.run(files: files.map(\.path)) { imported in
            guard imported else { return }
            for file in files {
                try? FileManager.default.moveItem(at: file, to: Self.folder.appendingPathComponent(file.lastPathComponent))
            }
        }
    }

    var elapsedText: String { String(format: "%d:%02d", elapsed / 60, elapsed % 60) }

    /// Once the settings are known: upload what an earlier run couldn't, and drop old local copies.
    private func settleOnce() {
        guard !settled, !store.setting("import.dest").isEmpty else { return }
        settled = true
        uploadPending()
        prune()
    }

    /// Imported copies go after a week, but only the ones the import folder's list already shows.
    private func prune() {
        let limit = Date().addingTimeInterval(-7 * 86400)
        let old = ((try? FileManager.default.contentsOfDirectory(at: Self.folder, includingPropertiesForKeys: [.contentModificationDateKey])) ?? [])
            .filter { url in
                guard url.pathExtension == "m4a",
                      let d = try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate else { return false }
                return d < limit
            }
        guard !old.isEmpty else { return }
        let dest = (store.setting("import.dest") as NSString).expandingTildeInPath
        let listed = (try? String(contentsOfFile: dest + "/.velcro-import.jsonl", encoding: .utf8)) ?? ""
        for url in old where listed.contains("\"original\":\"\(url.lastPathComponent)\"") {
            try? FileManager.default.removeItem(at: url)
        }
    }
}
