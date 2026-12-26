import Foundation

/// An iPhone or iPad app installed from the Mac App Store: what first setup builds the
/// decryption model from.
struct InstalledApp: Identifiable, Equatable {
    var path: String
    var name: String
    var version: String
    var itemID: Int
    var id: String { path }
    var storeLink: String { "https://apps.apple.com/app/id\(itemID)" }
}

enum InstalledApps {
    /// The same rule the engine uses: a wrapped iOS bundle that carries a Store item and version.
    static func identity(of app: URL) -> InstalledApp? {
        let metadata = app.appendingPathComponent("Wrapper/iTunesMetadata.plist")
        guard let data = try? Data(contentsOf: metadata),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
              let item = plist["itemId"] as? Int, item > 0,
              let version = plist["bundleShortVersionString"] as? String, !version.isEmpty else { return nil }
        let fallback = app.deletingPathExtension().lastPathComponent
        let raw = (plist["itemName"] as? String) ?? fallback
        let name = String(raw.unicodeScalars.filter { $0.value >= 32 && $0.value != 127 })
            .trimmingCharacters(in: .whitespaces)
        return InstalledApp(path: app.path, name: name.isEmpty ? fallback : name, version: version, itemID: item)
    }

    static func discover(in folder: URL = URL(fileURLWithPath: "/Applications")) -> [InstalledApp] {
        let entries = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
        return entries.filter { $0.pathExtension == "app" }
            .sorted { $0.lastPathComponent < $1.lastPathComponent }
            .compactMap(identity)
    }
}

/// Turns what a terminal program prints into lines: carriage returns redraw the current line,
/// colour and cursor codes are dropped, and a character split across two reads is kept whole.
struct TerminalText {
    private(set) var lines: [String] = []
    private(set) var current = ""
    /// Whether any finished line said "Recovery required", and the last "Stopped: " reason:
    /// noted as lines finish, so dropping old lines from `lines` cannot lose them.
    private(set) var recoveryRequired = false
    private(set) var lastStop: String?
    private var pending = Data()
    private var afterReturn = false
    private var escape: String?

    /// Removes an answer the terminal echoed back after its question, so what the user typed
    /// is never part of the output that is shown.
    mutating func hide(_ answer: String) -> Bool {
        guard !answer.isEmpty else { return false }
        if current.hasSuffix(answer) { current.removeLast(answer.count); return true }
        for index in lines.indices.suffix(4) where lines[index].hasSuffix(answer) {
            lines[index].removeLast(answer.count)
            return true
        }
        return false
    }

    mutating func feed(_ data: Data) {
        pending.append(data)
        // Keep an unfinished UTF-8 character for the next read.
        var cut = pending.count
        var back = 0
        while back < 3, cut - back > 0 {
            let byte = pending[pending.startIndex + cut - back - 1]
            if byte & 0xC0 == 0x80 { back += 1; continue }
            let length = byte >= 0xF0 ? 4 : byte >= 0xE0 ? 3 : byte >= 0xC0 ? 2 : 1
            if length > back + 1 { cut -= back + 1 }
            break
        }
        let text = String(decoding: pending.prefix(cut), as: UTF8.self)
        pending = Data(pending.dropFirst(cut))
        for character in text.unicodeScalars {
            if let sequence = escape {
                // Skip "ESC [ ... letter" and two-character escapes.
                if sequence.isEmpty {
                    escape = character == "[" ? "[" : nil
                } else if (0x40...0x7E).contains(character.value) {
                    escape = nil
                }
                continue
            }
            switch character {
            case "\u{1B}": escape = ""
            case "\n":
                if current.contains("Recovery required") { recoveryRequired = true }
                if current.hasPrefix("Stopped: ") { lastStop = String(current.dropFirst(9)) }
                lines.append(current)
                if lines.count > 400 { lines.removeFirst(lines.count - 400) }
                current = ""
                afterReturn = false
            case "\r": afterReturn = true
            default:
                if afterReturn { current = ""; afterReturn = false }
                if character.value >= 32 || character == "\t" { current.unicodeScalars.append(character) }
            }
        }
    }
}

/// First setup, run by the engine on a terminal of its own that the app stands in front of.
/// The app picks the model app, shows the engine's phases, and passes on what the user types
/// when the engine's tools ask (Apple sign-in, the administrator password). It keeps nothing.
@MainActor
final class SetupSession: ObservableObject {
    typealias State = RunState
    static let phases = ["Prepare tools", "Choose an app", "Sign in to Apple",
                         "Build the model", "Verify and finish"]

    let app: InstalledApp
    /// This setup's label, which the engine writes into its journal and its first record.
    let request = Request.new()
    @Published var state: State = .running
    /// What is known about the chosen app's decrypted IPA, the first result. Setup can end
    /// ready without it.
    @Published var firstApp: FirstApp = .unconfirmed(listed: false)
    /// Whether this setup's own journal recorded the verified model.
    @Published var modelVerified = false
    /// Whether the first result was saved, as the journal, its record and the file agree.
    var firstAppSaved: Bool { firstApp == .saved }
    /// Whether the engine noted that the first app's encrypted original could not be kept.
    @Published var originalNotKept = false

    /// What the page says once setup has ended.
    var resultText: String {
        switch state {
        case .running: return status
        case .passed: return SetupOutcome.message(app: app.name, first: firstApp, verified: modelVerified, originalNotKept: originalNotKept)
        case .cancelled: return SetupOutcome.cancelledClean
        case .failed(let reason): return reason
        }
    }
    @Published var phase = 0
    @Published var text = TerminalText()
    /// What the engine's tool is asking, while it waits for a typed answer.
    @Published var prompt: String?
    /// Whether typed characters are shown: off while a tool reads a password.
    @Published var echo = true
    /// The questions shown so far, without the answers (for the debug self-check).
    private(set) var asked: [String] = []

    /// What a waiting tool wants, so the app can show a proper form for the ones it knows.
    enum Question: Hashable { case appleAccount, applePassword, verificationCode, adminPassword, other(String) }

    var question: Question? {
        guard let prompt else { return nil }
        let line = prompt.lowercased()
        if line.hasPrefix("enter apple id") { return .appleAccount }
        if line.hasPrefix("enter password") { return .applePassword }
        if line.hasPrefix("enter 2fa") { return .verificationCode }
        if line.hasPrefix("password:") || line.hasPrefix("sorry, try again") { return .adminPassword }
        return .other(prompt)
    }

    /// The Apple password typed together with the Apple ID, held only until the sign-in tool
    /// asks for it a moment later, then dropped.
    private var heldPassword: String?

    /// Answers the Apple ID question and keeps the password for the question that follows.
    func signIn(appleID: String, password: String) {
        heldPassword = password.isEmpty ? nil : password
        send(appleID)
    }

    private var process: Process?
    private var input: FileHandle?
    private var generation = 0
    private var answeredApp = false
    private var answeredLink = false
    private var cancelRequested = false
    /// An answer sent while the terminal was echoing, until its echo has been removed.
    private var echoed: String?
    private var passwordWaits = 0
    /// Cancel was asked for while a tool that must not be interrupted is working: setup stops
    /// at its next question instead.
    @Published private(set) var stopping = false
    private var onFinish: (() -> Void)?

    init(app: InstalledApp) { self.app = app }

    var isRunning: Bool { state == .running }

    /// The line to show as the current status: the unfinished line, or the last finished one.
    var status: String {
        let line = text.current.trimmingCharacters(in: .whitespaces)
        if !line.isEmpty, prompt == nil { return SetupSession.plain(line) }
        return text.lines.last { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
            .map { SetupSession.plain($0.trimmingCharacters(in: .whitespaces)) } ?? "Starting"
    }

    /// A progress line without its moving bar.
    private static func plain(_ line: String) -> String {
        var result = line
        if result.hasPrefix("> ") { result.removeFirst(2) }
        if let bar = result.range(of: #"\s*\[[.#]+\]\s*$"#, options: .regularExpression) { result.removeSubrange(bar) }
        return result
    }

    func start(onFinish: @escaping () -> Void) {
        guard let root = Paths.engineRoot else {
            state = .failed("The engine is missing from this app.")
            return
        }
        self.onFinish = onFinish
        let python = "/usr/bin/python3"
        let command = [python, "-B", root.appendingPathComponent("scripts/entry.py").path, "--setup"]
        let process = Process()
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", root.appendingPathComponent("scripts/terminal_bridge.py").path] + command
        process.currentDirectoryURL = root
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        environment["TERM"] = "dumb"
        environment["IPA_LOOM_REQUEST"] = request
        process.environment = environment
        let stdin = Pipe(), stdout = Pipe(), stderr = Pipe()
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = stderr
        stdout.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            Task { @MainActor in self?.received(data) }
        }
        stderr.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let notes = String(decoding: handle.availableData, as: UTF8.self)
            guard !notes.isEmpty else { return }
            Task { @MainActor in
                for note in notes.split(separator: "\n") {
                    if note == "echo=0" { self?.echo = false }
                    if note == "echo=1" { self?.echo = true }
                }
            }
        }
        process.terminationHandler = { [weak self] finished in
            let code = finished.terminationStatus
            stdout.fileHandleForReading.readabilityHandler = nil
            stderr.fileHandleForReading.readabilityHandler = nil
            let rest = stdout.fileHandleForReading.readDataToEndOfFile()
            Task { @MainActor in self?.finished(code: code, rest: rest) }
        }
        do {
            try process.run()
        } catch {
            state = .failed("The engine could not be started: \(error.localizedDescription)")
            return
        }
        self.process = process
        self.input = stdin.fileHandleForWriting
    }

    /// Types an answer to the waiting tool. The text is written to the tool's terminal and
    /// not kept anywhere.
    func send(_ answer: String) {
        guard isRunning, let input else { return }
        // One line of plain text: a control character would edit the line or signal the tool.
        let line = String(String.UnicodeScalarView(answer.unicodeScalars.filter { $0.value >= 32 && $0.value != 127 }).prefix(512))
        prompt = nil
        generation += 1
        echoed = echo ? line : nil
        try? input.write(contentsOf: Data((line + "\n").utf8))
    }

    /// Whether Cancel can act now. Once a sign-in or system tool is working, interrupting it
    /// would leave the engine unsure it stopped, so setup can only stop at a question.
    var cancelsNow: Bool { phase <= 2 || prompt != nil }

    /// Stops setup so the engine rolls back what it staged. Before any sign-in or system tool
    /// has started, that is Control-C. A tool waiting for an answer is told there is none (end
    /// of input), which it reports as an ordinary failure. A tool that is working is left
    /// alone, and setup stops at the next question.
    func cancel() {
        guard isRunning, let process else { return }
        cancelRequested = true
        if phase <= 2 {
            prompt = nil
            process.interrupt()
        } else if prompt != nil {
            prompt = nil
            generation += 1
            try? input?.write(contentsOf: Data([0x04]))
        } else {
            stopping = true
        }
    }

    private func received(_ data: Data) {
        text.feed(data)
        if let answer = echoed, text.hide(answer) { echoed = nil }
        for line in text.lines.suffix(12) {
            if let match = line.range(of: #"^\[(\d)/5\] "#, options: .regularExpression),
               let number = Int(line[match].dropFirst().prefix(1)) {
                phase = max(phase, number)
            }
        }
        prompt = nil
        generation += 1
        let seen = generation
        // A tool that has stopped mid-line is asking for something.
        Task { @MainActor [weak self] in
            try? await Task.sleep(for: .milliseconds(500))
            guard let self, self.generation == seen, self.isRunning else { return }
            self.waiting()
        }
    }

    private func waiting() {
        let line = text.current.trimmingCharacters(in: .whitespaces)
        guard !line.isEmpty, !line.hasPrefix("> ") else { return }
        // The two questions the app has already answered by letting the user pick an app.
        if line.contains("installed .app path") || line.hasPrefix("Installed .app path"), !answeredApp {
            answeredApp = true
            send(app.path)
        } else if line.contains("Matching App Store link or IPA"), !answeredLink {
            answeredLink = true
            send(app.storeLink)
        } else if stopping {
            stopping = false
            generation += 1
            try? input?.write(contentsOf: Data([0x04]))
        } else if line.lowercased().hasPrefix("enter password"), let password = heldPassword {
            // Only once the tool has switched echo off, so the password cannot be echoed back.
            if echo, passwordWaits < 10 {
                passwordWaits += 1
                let seen = generation
                Task { @MainActor [weak self] in
                    try? await Task.sleep(for: .milliseconds(300))
                    guard let self, self.generation == seen, self.isRunning else { return }
                    self.waiting()
                }
                return
            }
            heldPassword = nil
            asked.append(line)
            if echo { prompt = line } else { send(password) }
        } else if !echo || [":", "?", ">"].contains(where: line.hasSuffix) {
            asked.append(line)
            prompt = line
        }
    }

    private func finished(code: Int32, rest: Data) {
        if !rest.isEmpty { text.feed(rest) }
        if let answer = echoed { _ = text.hide(answer) }
        echoed = nil
        prompt = nil
        heldPassword = nil
        stopping = false
        input = nil
        process = nil
        if text.recoveryRequired || text.current.contains("Recovery required") {
            state = .failed("Setup was interrupted while a system tool was working, so its files were kept for inspection. See \"Setup was interrupted\" in docs/OPERATIONS.md before trying again.")
        } else if code == 0 {
            // Exit 0 alone is not a ready installation: ask the engine's own check, then read
            // what this setup's journal, its records and the files bear out.
            // The check is bounded in time, and only its whole ready answer counts as ready
            // (`HealthReading.read`). The first app is judged apart from it.
            Task { @MainActor in
                let reading = await Engine.doctor()
                let journal = Store.setupJournal()
                let listing = Store.listRecords()
                // The first app's file is read against its record once, off the main thread,
                // for the one run this setup's journal names; the record has to be unchanged
                // afterwards.
                var confirmed: String?
                if let first = SetupOutcome.first(journal: journal, request: request),
                   let record = listing.records.first(where: { $0.id == first.run }), record.request == request, record.confirmed,
                   await Store.deliveredOutput(of: record) != nil, Store.record(record.id) == record {
                    confirmed = record.id
                }
                firstApp = SetupOutcome.firstApp(journal: journal, request: request, records: listing.records,
                                                 outputExists: { $0.id == confirmed },
                                                 inLibrary: { Store.output(of: $0) != nil }, complete: listing.problems.isEmpty)
                originalNotKept = SetupOutcome.originalNotKept(journal: journal, request: request, records: listing.records)
                if reading?.health == .ready {
                    modelVerified = SetupOutcome.verified(journal: journal, request: request)
                    phase = SetupSession.phases.count + 1
                    state = .passed
                } else {
                    state = .failed(SetupOutcome.notReady(reading, app: app.name, first: firstApp, originalNotKept: originalNotKept))
                }
                onFinish?()
                onFinish = nil
            }
            return
        } else if cancelRequested {
            // Cancelled is what was asked; what it left is read from the data folder, and a
            // place that could not be looked at is not taken as empty.
            var seen: [Bool] = [], unlooked: String?
            for name in [".setup", ".local"] {
                switch Store.entry([name]) {
                case .found: seen.append(true)
                case .absent: seen.append(false)
                case .unreadable(let why): seen.append(false); unlooked = unlooked ?? why
                }
            }
            state = SetupOutcome.cancelled(staged: seen[0], installed: seen[1], unlooked: unlooked)
        } else {
            let stopped = text.current.hasPrefix("Stopped: ") ? String(text.current.dropFirst(9)) : text.lastStop
            state = .failed(stopped ?? "Setup stopped with exit code \(code).")
        }
        onFinish?()
        onFinish = nil
    }
}
