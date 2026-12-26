import AppKit
import Foundation

enum Page: String, CaseIterable, Identifiable {
    case decrypt = "Decrypt", library = "Library", activity = "Activity", health = "Setup & Health"
    var id: Self { self }
    var symbol: String {
        switch self {
        case .decrypt: return "lock.open"
        case .library: return "square.grid.2x2"
        case .activity: return "clock"
        case .health: return "stethoscope"
        }
    }
}

enum StepState { case waiting, running, done, failed }

struct StepItem: Identifiable {
    var title: String
    var state: StepState
    var id: String { title }
}

/// One decryption started from the app: the engine process and what it has recorded so far.
@MainActor
final class RunSession: ObservableObject {
    typealias State = RunState

    let target: String
    let kind: TargetKind
    /// This run's label: the engine writes it into the one record this invocation creates.
    let request = Request.new()
    @Published var state: State = .running
    @Published var record: RunRecord?
    @Published var log: [String] = []
    /// The decrypted app this run delivered, once its request, its record and the file bore
    /// it out. A run can have delivered it and still not have done all that was asked (its
    /// encrypted original not kept): the state says the second, this the first.
    @Published var delivered: StoredFile?
    /// Whether the engine has exited and the app is reading the output to confirm it.
    @Published var confirming = false

    /// How long after the engine exits the app goes on reading its output (`Engine.drainLimit`).
    static let drainLimit = Engine.drainLimit

    private var process: Process?
    /// The records and run folders there before this run started; nil when that folder could
    /// not be listed then, so every one found later counts as possibly this run's.
    private var known: Set<String>?
    private var knownRuns: Set<String>?
    /// What the engine printed that bears on the result: its stop reasons and its warnings about
    /// kept files or unsettled tools, kept as they arrive, apart from the log the page shows.
    private var notes: [String] = []
    private var timer: Timer?
    private var cancelRequested = false
    private var onFinish: (() -> Void)?

    init(target: String) {
        self.target = target
        self.kind = TargetKind.guess(target)
    }

    var isRunning: Bool { state == .running }

    var title: String {
        if let record, record.app != nil { return record.displayName }
        if kind == .store { return "App Store app" }
        return URL(fileURLWithPath: target).deletingPathExtension().lastPathComponent
    }

    func start(suffix: String?, onFinish: @escaping () -> Void) {
        guard let arguments = RunArguments.make(target: target, kind: kind, suffix: suffix) else {
            state = .failed(RunArguments.refusal)
            return
        }
        guard let process = Engine.process(arguments, request: request) else {
            state = .failed("The engine is missing from this app.")
            return
        }
        self.onFinish = onFinish
        known = Store.recordNames().known
        knownRuns = Store.names([".runtime", "runs"]).known
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        let buffer = OutputBuffer()
        output.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            buffer.add(data)
            if data.isEmpty { handle.readabilityHandler = nil }
            Task { @MainActor in _ = self?.drain(buffer) }
        }
        process.terminationHandler = { [weak self] finished in
            let code = finished.terminationStatus
            Task { @MainActor in
                // The last lines, the reason for a stop among them, can arrive after the exit.
                // Read until the output ends, but not without end: a tool that lingers can
                // hold it open, and the run still has to be closed.
                let deadline = ContinuousClock.now + RunSession.drainLimit
                var complete = false
                while let session = self {
                    complete = session.drain(buffer)
                    if complete || ContinuousClock.now >= deadline { break }
                    try? await Task.sleep(for: .milliseconds(20))
                }
                output.fileHandleForReading.readabilityHandler = nil
                _ = self?.drain(buffer, all: true)
                await self?.finish(code: code, outputComplete: complete)
            }
        }
        do { try process.run() } catch {
            state = .failed("The engine could not be started: \(error.localizedDescription)")
            return
        }
        self.process = process
        timer = Timer.scheduledTimer(withTimeInterval: 0.4, repeats: true) { [weak self] _ in
            Task { @MainActor in self?.poll() }
        }
    }

    /// Asks the engine to stop the way Control-C does; it cleans up its own run.
    func cancel() {
        guard isRunning, let process, process.isRunning else { return }
        cancelRequested = true
        process.interrupt()
    }

    private static func isProgress(_ line: String) -> Bool {
        line.range(of: #"^\S+\s+\d{1,3}%"#, options: .regularExpression) != nil
    }

    /// Moves what has arrived into the log. Returns whether the output has ended.
    private func drain(_ buffer: OutputBuffer, all: Bool = false) -> Bool {
        var (text, ended) = buffer.take(all: all)
        // Once the output has ended, its last line is finished even without a line end.
        if ended, !all { text += buffer.take(all: true).text }
        if !text.isEmpty { append(text) }
        return ended
    }

    private func append(_ text: String) {
        for line in text.split(whereSeparator: \.isNewline) {
            let clean = line.trimmingCharacters(in: .whitespaces)
            guard !clean.isEmpty else { continue }
            if clean.hasPrefix("Stopped: ") || RunOutcome.warnsOfKeptFiles(clean) {
                notes.append(clean)
                if notes.count > 50 { notes.removeFirst(notes.count - 50) }
            }
            // A progress line the tool redraws in place replaces its earlier reading.
            if let last = log.last, RunSession.isProgress(clean), RunSession.isProgress(last),
               clean.prefix(while: { $0 != " " }) == last.prefix(while: { $0 != " " }) {
                log[log.count - 1] = clean
            } else {
                log.append(clean)
            }
        }
        if log.count > 400 { log.removeFirst(log.count - 400) }
    }

    /// The engine writes its record as it goes. This run's record is the one that carries
    /// this run's label, never merely a record that was not there before.
    private func poll() {
        if record == nil {
            guard case .found(let ids) = Store.recordNames() else { return }
            for id in ids.subtracting(known ?? []) {
                guard let candidate = Store.record(id) else { continue }
                if candidate.request == request { record = candidate; break }
                known?.insert(id)
            }
        } else if let id = record?.id, let fresh = Store.record(id), fresh.request == request, fresh != record {
            record = fresh
        }
    }

    private func finish(code: Int32, outputComplete: Bool) async {
        timer?.invalidate()
        timer = nil
        // What polling showed was progress. The result is decided from the disk as it is now:
        // the record with this run's label, read again, or none; the folders that would show a
        // run; and what is left in the run's own folder. Could not look is never nothing there.
        let seen = record?.id
        var final: RunRecord?
        var unlooked: [String] = []
        var others = Set<String>(), unreadable = false
        switch Store.recordNames() {
        case .unreadable(let why): unlooked.append(why)
        case .absent: break
        case .found(let ids):
            for id in ids.subtracting(known ?? []).sorted() where id != seen {
                switch Store.readRecord(id) {
                case .found(let candidate) where candidate.request == request: if seen == nil, final == nil { final = candidate }
                case .found: others.insert(id)
                case .unreadable: unreadable = true
                case .absent: break
                }
            }
        }
        if let seen {
            switch Store.readRecord(seen) {
            case .found(let fresh) where fresh.request == request: final = fresh
            case .unreadable(let why): unlooked.append(why)
            default: break
            }
        }
        if let final { record = final }
        switch Store.names([".runtime", "runs"]) {
        case .unreadable(let why): unlooked.append(why)
        case .absent: break
        case .found(let runs):
            let mine = Set([final?.id, seen].compactMap { $0 })
            if final == nil, !runs.subtracting(knownRuns ?? []).subtracting(others).subtracting(mine).isEmpty { unreadable = true }
        }
        let id = final?.id ?? seen
        let folder = id.map { Paths.runs.appendingPathComponent($0).path } ?? Paths.runs.path
        // What stands against a clean up in the run's own folder, as seen on disk.
        var leftover: String? = unlooked.first
        if let id, leftover == nil {
            switch Store.leftovers(of: id) {
            case .found(let names) where !names.isEmpty: leftover = "Its working files are still there: " + names.joined(separator: ", ")
            case .unreadable(let why): leftover = why
            default: break
            }
        }
        // The output is checked as late as it can be, by the rule for a run just finished
        // (the very file the record wrote down, of the size and with the contents it wrote
        // down, read once off the main thread); the record is read once more afterwards and
        // has to be unchanged.
        var outputExists = false, file: StoredFile?
        if let final, final.confirmed {
            confirming = true
            file = await Store.deliveredOutput(of: final)
            confirming = false
            outputExists = file != nil && Store.record(final.id) == final
        }
        if !outputComplete { log.append(RunOutcome.outputCutShort) }
        if RunOutcome.delivered(code: code, cancelRequested: cancelRequested, record: final, outputExists: outputExists) {
            delivered = file
        }
        // Exit 0 says the engine finished, not that this request produced a file.
        state = RunOutcome.decide(code: code, cancelRequested: cancelRequested, record: final,
                                  outputExists: outputExists, log: notes,
                                  recordSeen: seen != nil, outputComplete: outputComplete,
                                  unreadable: unreadable || !unlooked.isEmpty, folder: folder, leftover: leftover)
        onFinish?()
    }

    var steps: [StepItem] {
        let recorded = record?.steps ?? []
        func stage(_ name: String) -> StepState {
            guard let step = recorded.first(where: { $0.stage == name }) else { return .waiting }
            guard step.ended != nil else { return isRunning ? .running : .failed }
            return step.exitCode == 0 ? .done : .failed
        }
        let effectiveKind = record?.inputKind.flatMap(TargetKind.init(rawValue:)) ?? kind
        var items: [StepItem] = []
        switch effectiveKind {
        case .store:
            items.append(StepItem(title: "Check your App Store session", state: stage("session-check")))
            items.append(StepItem(title: "Download the encrypted IPA", state: stage("download")))
        case .file, .installedApp:
            let title = effectiveKind == .file ? "Read the IPA" : "Package the installed app"
            let state: StepState = record?.app != nil ? .done : (isRunning ? .running : .failed)
            items.append(StepItem(title: title, state: state))
        }
        let decrypt = stage("decrypt")
        items.append(StepItem(title: "Decrypt with your model", state: decrypt))
        var verify: StepState = .waiting
        if record?.verification != nil { verify = .done }
        else if decrypt == .done { verify = isRunning ? .running : .failed }
        items.append(StepItem(title: "Verify the decrypted app", state: verify))
        items.append(StepItem(title: "Save to Library", state: state == .passed || delivered != nil ? .done : .waiting))
        return items
    }

    var progress: Double {
        let all = steps
        return Double(all.filter { $0.state == .done }.count) / Double(max(all.count, 1))
    }
}

@MainActor
final class AppModel: ObservableObject {
    @Published var page: Page = .decrypt
    @Published var health: Health = .checking
    @Published var healthDetail = ""
    /// Why the engine would refuse to clean up an unfinished setup, when its check says so.
    @Published var setupBlocked: String?
    /// Why the last Clean Up did not finish. Cleared by the next check the user asks for.
    @Published var recoveryProblem: String?
    @Published var records: [RunRecord] = []
    /// What could not be read when the records were last listed: the records folder or a
    /// record. The Library and Activity say so rather than look empty or complete.
    @Published var recordProblems: [String] = []
    @Published var session: RunSession?
    @Published var setup: SetupSession?
    @Published var installedApps: [InstalledApp] = []
    let updater = Updater()
    let store = StoreVersions()
    /// Sample data for the layout pictures a debug build draws; never set in the real app.
    var sampleFiles = false

    /// The Library: the records that `Store.listed` accepts, with the output `Store.lookOutput`
    /// confirms: where the file is and which file it is, as for a run just finished, but
    /// without that run's reading of its contents and without asking for a recorded size.
    var libraryRecords: [RunRecord] {
        records.filter { Store.listed($0, outputConfirmed: output(of: $0) != nil) }
    }

    /// What keeps the Library from being known to be complete: records that could not be read,
    /// passed runs whose record contradicts itself, and passed runs whose output could not be
    /// confirmed.
    var libraryProblems: [String] {
        if sampleFiles { return [] }
        return recordProblems + records.compactMap { record in
            guard record.passed, record.app != nil else { return nil }
            if !record.settledPass {
                return Paths.records.appendingPathComponent(record.id + ".json").path
                    + " says passed, but also that the run did not finish cleanly"
            }
            guard case .unreadable(let why) = Store.lookOutput(of: record) else { return nil }
            return why
        }
    }

    /// The Library by app: one entry for each bundle identifier, in the order of its latest
    /// run, holding every decrypted copy still on disk with the newest version first.
    var libraryApps: [LibraryApp] {
        var order: [String] = [], copies: [String: [RunRecord]] = [:]
        for record in libraryRecords {
            guard let id = record.app?.bundleID else { continue }
            if copies[id] == nil { order.append(id) }
            copies[id, default: []].append(record)
        }
        return order.map { id in
            LibraryApp(bundleID: id, copies: (copies[id] ?? []).sorted { a, b in
                let x = a.app?.version ?? "", y = b.app?.version ?? ""
                if x != y, StoreLookup.isNewer(x, than: y) != StoreLookup.isNewer(y, than: x) { return StoreLookup.isNewer(x, than: y) }
                return (a.startedDate ?? .distantPast) > (b.startedDate ?? .distantPast)
            })
        }
    }

    func output(of record: RunRecord) -> StoredFile? {
        if sampleFiles, let name = record.outputFilename {
            return StoredFile(url: URL(fileURLWithPath: "/sample/" + name), size: 64_500_000)
        }
        return Store.output(of: record)
    }

    func encrypted(of record: RunRecord) -> StoredFile? {
        if sampleFiles { return nil }
        return Store.encrypted(of: record)
    }

    func boot() {
        refresh()
        Task {
            await checkHealth()
            // A Mac that was never set up opens on setup: nothing else works before it.
            if health == .setupRequired, session == nil { page = .health }
        }
        updater.busy = { [weak self] in self?.session?.isRunning == true || self?.setup?.isRunning == true }
        updater.schedule()
    }

    func refresh() {
        (records, recordProblems) = Store.listRecords()
    }

    func checkHealth() async {
        health = .checking
        setupBlocked = nil
        recoveryProblem = nil
        guard Paths.engineRoot != nil else { health = .engineMissing; return }
        guard await Engine.developerToolsInstalled() else { health = .toolsMissing; return }
        guard let reading = await Engine.doctor() else { health = .engineMissing; return }
        healthDetail = reading.detail
        setupBlocked = reading.blocked
        health = reading.health
    }

    func start(target: String) {
        let trimmed = target.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, session?.isRunning != true else { return }
        let run = RunSession(target: trimmed)
        session = run
        page = .decrypt
        run.start(suffix: nil) { [weak self] in
            self?.refresh()
            Task { await self?.checkHealth() }
        }
    }

    /// Whether a decryption can start now.
    var canDecrypt: Bool { health == .ready && session?.isRunning != true && setup?.isRunning != true }

    /// The bundle identifiers in the Library, each once, in the Library's order.
    var libraryBundleIDs: [String] {
        var seen = Set<String>()
        return libraryRecords.compactMap { $0.app?.bundleID }.filter { seen.insert($0).inserted }
    }

    /// Whether the store's version is newer than every copy of that app in the Library.
    func isMissing(_ listing: StoreListing, of bundleID: String) -> Bool {
        !libraryRecords.contains { $0.app?.bundleID == bundleID && !StoreLookup.isNewer(listing.version, than: $0.app?.version ?? "") }
    }

    /// Shows a file in Finder, in the Apps folder when it is listed there.
    func reveal(_ file: StoredFile) {
        NSWorkspace.shared.activateFileViewerSelecting([Store.listedCopy(of: file.url) ?? file.url])
    }

    /// Asks first, then has the engine remove one run's files: the decrypted IPA, its name in
    /// the Apps folder, a kept encrypted original and the run's private logs. The run stays
    /// in Activity. What the engine kept under Apps and said so is shown afterwards.
    func delete(_ record: RunRecord) {
        guard session?.isRunning != true, setup?.isRunning != true else { return }
        let ask = NSAlert()
        ask.alertStyle = .warning
        ask.messageText = "Delete \(record.displayName) \(record.app?.version ?? "")?"
        ask.informativeText = "This removes this run's decrypted IPA with its name in the Apps folder, a kept encrypted original and the run's private logs. A name in the Apps folder that the engine cannot show to be its own is kept, and you are told where it is. The run's entry stays in Activity. This cannot be undone."
        ask.addButton(withTitle: "Delete").hasDestructiveAction = true
        ask.addButton(withTitle: "Cancel")
        guard ask.runModal() == .alertFirstButtonReturn else { return }
        Task {
            let result = await Engine.capture([record.id, "--apply"], script: "clean_run.py")
            refresh()
            if result?.code != 0 {
                let failed = NSAlert()
                failed.messageText = "Deleting did not finish"
                failed.informativeText = result?.output.split(whereSeparator: \.isNewline).last.map(String.init) ?? "The engine could not be started."
                failed.runModal()
            } else if let output = result?.output, case let kept = Self.said(in: output), !kept.isEmpty {
                let note = NSAlert()
                note.messageText = "Deleted, and something was kept in your Apps folder"
                note.informativeText = kept.joined(separator: "\n\n")
                note.addButton(withTitle: "OK")
                note.addButton(withTitle: "Show Apps Folder")
                if note.runModal() == .alertSecondButtonReturn { NSWorkspace.shared.open(Paths.apps) }
            }
        }
    }

    /// What the engine said beside the one line of JSON a deletion always prints. After a
    /// deletion that ended well, that is what it kept under Apps and where.
    static func said(in output: String) -> [String] {
        output.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty && !$0.hasPrefix("{") }
    }

    func showDataFolder() {
        NSWorkspace.shared.open(Paths.dataRoot)
    }

    /// Rolls back a setup that was interrupted before it finished.
    func recoverSetup() async {
        health = .checking
        let result = await Engine.capture(["--recover"])
        await checkHealth()
        // The check that follows only says a setup is still pending; keep why this stopped.
        recoveryProblem = Recovery.problem(result)
        // When the check itself reports a problem, the reason clean up gave is the one to show.
        if let reason = recoveryProblem, case .problem = health { health = .problem(reason) }
    }

    func findInstalledApps() {
        if sampleFiles { return }
        installedApps = InstalledApps.discover()
    }

    /// Starts first setup with the app the user picked to build the model from.
    func startSetup(with app: InstalledApp) {
        guard setup?.isRunning != true, session?.isRunning != true else { return }
        let run = SetupSession(app: app)
        setup = run
        run.start { [weak self] in
            self?.refresh()
            Task { await self?.checkHealth() }
        }
    }

    /// The same setup in Terminal, for anyone who prefers it there.
    func openTerminalSetup() {
        guard let command = Paths.engineRoot?.appendingPathComponent("ipa-loom.command") else { return }
        let terminal = URL(fileURLWithPath: "/System/Applications/Utilities/Terminal.app")
        NSWorkspace.shared.open([command], withApplicationAt: terminal, configuration: NSWorkspace.OpenConfiguration())
    }
}
