import CryptoKit
import Foundation

/// Where the engine and its private data live.
enum Paths {
    /// The path of the engine's private data folder, the same one the terminal command uses,
    /// spelled as the engine spells it in its own check (`Private data: ...`).
    static let dataRootPath: String = rootPath(raw: ProcessInfo.processInfo.environment["IPA_LOOM_DATA_HOME"],
                                               home: ProcessInfo.processInfo.environment["HOME"])
    static let dataRoot = URL(fileURLWithPath: dataRootPath)

    /// Read as the engine reads it (`scripts/runtime.py`). `raw` is the setting, `home` the
    /// HOME the engine is started with: the engine takes the home folder from there, and
    /// from the user's account only when there is none. A leading "~" or "~name" is a home
    /// folder, the result has to be an absolute path, and its spelling is put in order
    /// without following any link. Where the engine would refuse to start (a setting that
    /// is not absolute, a user that does not exist), the app reads the default folder, and
    /// the engine's own check says what is wrong.
    static func rootPath(raw: String?, home: String?) -> String {
        func account(_ name: String?) -> String? {
            guard let entry = name.map({ getpwnam($0) }) ?? getpwuid(getuid()) else { return nil }
            return String(cString: entry.pointee.pw_dir)
        }
        // A folder and what follows it, joined as the engine joins them: a home folder that
        // is the root itself ("/") adds no second slash.
        func joined(_ folder: String, _ rest: Substring) -> String {
            var base = Substring(folder)
            while base.hasSuffix("/") { base = base.dropLast() }
            return String(base + rest)
        }
        let own = home ?? account(nil) ?? ""
        var path = joined(own, "/Library/Application Support/IPA Loom")
        if !path.hasPrefix("/") {
            path = FileManager.default.homeDirectoryForCurrentUser.path + "/Library/Application Support/IPA Loom"
        }
        if let raw, !raw.isEmpty {
            var given: String? = raw
            if raw.hasPrefix("~") {
                let name = raw.dropFirst().prefix { $0 != "/" }
                let folder = name.isEmpty ? own : account(String(name))
                given = folder.flatMap { folder -> String? in
                    guard folder.hasPrefix("/") else { return nil }
                    let whole = joined(folder, raw.dropFirst(1 + name.count))
                    return whole.isEmpty ? "/" : whole
                }
            }
            if let given, given.hasPrefix("/") { path = given }
        }
        return normalized(path)
    }

    /// An absolute path with its spelling put in order the way the engine does it (Python's
    /// `os.path.abspath`): no empty or "." step, ".." taken with the step before it, no slash
    /// at the end, and no link followed. Exactly two slashes at the start stay two.
    static func normalized(_ path: String) -> String {
        var steps: [Substring] = []
        for step in path.split(separator: "/", omittingEmptySubsequences: true) where step != "." {
            if step == ".." { _ = steps.popLast() } else { steps.append(step) }
        }
        let lead = path.hasPrefix("//") && !path.hasPrefix("///") ? "//" : "/"
        return lead + steps.joined(separator: "/")
    }
    static var records: URL { dataRoot.appendingPathComponent("records") }
    static var runs: URL { dataRoot.appendingPathComponent(".runtime/runs") }
    /// Every decrypted IPA by app, each a second name for a run's output; the engine keeps it.
    static var apps: URL { dataRoot.appendingPathComponent("Apps") }

    /// The folder that holds `scripts/entry.py`: the copy inside the app, or the source
    /// checkout when a debug build runs straight from it.
    static let engineRoot: URL? = {
        func holdsEngine(_ url: URL) -> Bool {
            FileManager.default.fileExists(atPath: url.appendingPathComponent("scripts/entry.py").path)
        }
        if let bundled = Bundle.main.resourceURL?.appendingPathComponent("engine"), holdsEngine(bundled) {
            return bundled
        }
        #if DEBUG
        var url = URL(fileURLWithPath: #filePath)
        for _ in 0..<5 {
            url.deleteLastPathComponent()
            if holdsEngine(url) { return url }
        }
        #endif
        return nil
    }()
}

struct AppIdentity: Decodable, Equatable {
    var bundleID: String
    var version: String
    var build: String
    enum CodingKeys: String, CodingKey {
        case bundleID = "CFBundleIdentifier", version = "CFBundleShortVersionString", build = "CFBundleVersion"
    }
}

struct RunStep: Decodable, Equatable {
    var stage: String
    var ended: String?
    var exitCode: Int?
    enum CodingKeys: String, CodingKey { case stage, ended, exitCode = "exit_code" }
}

struct Verification: Decodable, Equatable {
    var plaintextVerified: Bool?
    var complete: Bool?
    enum CodingKeys: String, CodingKey { case plaintextVerified = "plaintext_verified", complete }
}

/// One app in the Library with every decrypted copy of it, the newest version first.
struct LibraryApp: Identifiable, Equatable {
    var bundleID: String
    var copies: [RunRecord]
    var id: String { bundleID }
}

/// One run, as the engine records it in `records/<id>.json`.
struct RunRecord: Decodable, Identifiable, Equatable {
    var id: String
    var status: String
    var started: String?
    var ended: String?
    var inputKind: String?
    var app: AppIdentity?
    var outputFilename: String?
    var verification: Verification?
    var steps: [RunStep]?
    var failureType: String?
    /// The label of the invocation that wrote this record, when its caller gave one.
    var request: String?
    /// How far the engine got in removing the run's working files.
    var cleanup: String?
    /// Set while a tool of this run is running, or when the engine could not tell that it ended.
    var processState: String?
    /// The tool the engine started for this run. The engine removes it once that tool has
    /// ended, so any value left means the tool's end was not settled. Present, even as null,
    /// counts.
    var activeChild: AnyValue?
    /// Whether `process_state` is in the record at all, whatever its value.
    var processStateNoted = false
    /// What the record wrote down about the very file it verified (`output_file`).
    var outputFile: RecordedFile = .none

    enum CodingKeys: String, CodingKey {
        case id, status, started, ended, app, verification, steps, request, cleanup
        case encryptedError = "encrypted_error"
        case inputKind = "input_kind", outputFilename = "output_filename", failureType = "failure_type"
        case processState = "process_state", activeChild = "active_child", outputFile = "output_file"
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        status = try c.decode(String.self, forKey: .status)
        started = try c.decodeIfPresent(String.self, forKey: .started)
        ended = try c.decodeIfPresent(String.self, forKey: .ended)
        inputKind = try c.decodeIfPresent(String.self, forKey: .inputKind)
        app = try c.decodeIfPresent(AppIdentity.self, forKey: .app)
        outputFilename = try c.decodeIfPresent(String.self, forKey: .outputFilename)
        verification = try c.decodeIfPresent(Verification.self, forKey: .verification)
        steps = try c.decodeIfPresent([RunStep].self, forKey: .steps)
        failureType = try c.decodeIfPresent(String.self, forKey: .failureType)
        request = try c.decodeIfPresent(String.self, forKey: .request)
        cleanup = try c.decodeIfPresent(String.self, forKey: .cleanup)
        processState = try c.decodeIfPresent(String.self, forKey: .processState)
        processStateNoted = c.contains(.processState)
        activeChild = c.contains(.activeChild) ? AnyValue() : nil
        encryptedErrorNoted = c.contains(.encryptedError)
        // Present but not two whole numbers is not the absence of an older record: it is a
        // record that does not say which file it verified.
        outputFile = c.contains(.outputFile) ? ((try? c.decode(RecordedFile.self, forKey: .outputFile)) ?? .malformed) : .none
    }

    /// Whether the engine noted that the run's encrypted original could not be kept
    /// (`encrypted_error`). The decrypted app can still have been delivered.
    var encryptedErrorNoted = false

    /// A run the engine closed as failed after removing its working files, with no tool of
    /// it left in doubt: what a cancelled run looks like once it has been cleaned up.
    var cleanedUp: Bool {
        status == "failed" && cleanup == "transients-removed" && !processStateNoted && activeChild == nil
    }

    var passed: Bool { status == "passed" }
    /// Passed with nothing in the record that says otherwise: no tool of the run left in
    /// doubt (`process_state` or `active_child` present, whatever their value), no failure
    /// type, no unfinished clean up. A record that says passed and also any of these is
    /// contradictory and is not taken as a success anywhere. Keys that describe the
    /// encrypted original (`encrypted_error`, `encrypted_leftover`, `planned`) do not.
    var settledPass: Bool {
        passed && !processStateNoted && activeChild == nil && failureType == nil
            && (cleanup == nil || cleanup == "transients-removed")
    }
    var verified: Bool { passed && verification?.plaintextVerified == true }
    /// Passed and settled, with the engine's complete plaintext verification and a full app
    /// identity.
    var confirmed: Bool {
        guard verified, settledPass, verification?.complete == true, let app else { return false }
        // As the engine has it: a field of nothing but spaces is not an identity.
        func blank(_ text: String?) -> Bool { text?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty != false }
        return !blank(app.bundleID) && !blank(app.version) && !blank(app.build) && !blank(outputFilename)
    }

    /// The app's name: the output file is named `Name_Version_label.ipa`.
    var displayName: String {
        if let file = outputFilename, let version = app?.version,
           let cut = file.range(of: "_" + version + "_", options: .backwards) {
            return String(file[file.startIndex..<cut.lowerBound])
        }
        return app?.bundleID ?? (inputKind == "login" ? "Apple sign-in" : "Unknown app")
    }

    var startedDate: Date? { started.flatMap(RunRecord.parse) }
    var endedDate: Date? { ended.flatMap(RunRecord.parse) }

    private static func parse(_ text: String) -> Date? {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: text) ?? ISO8601DateFormatter().date(from: text)
    }

    var kindLabel: String {
        switch inputKind {
        case "store": return "App Store"
        case "file": return "Local IPA"
        case "installed-app": return "Installed app"
        case "login": return "Sign-in"
        default: return "Run"
        }
    }
}

/// A field whose presence matters and whose value the app does not read.
struct AnyValue: Decodable, Equatable {
    init() {}
    init(from decoder: Decoder) throws {}
}

/// What a record says about the file it verified, as the engine writes it (`output_file`:
/// `{"device": <int>, "inode": <int>, "size": <int>, "sha256": <hex>}`; `size` and `sha256`
/// are absent in records from before them, and other keys are ignored).
enum RecordedFile: Decodable, Equatable {
    /// No `output_file` at all: a record from an engine that did not write it down.
    case none
    /// Present, but not a device and an inode that are both whole numbers, or with a size
    /// that is not one.
    case malformed
    /// `sha256` is the SHA-256 of the file's contents as 64 lowercase hexadecimal digits,
    /// nil when the record has none written that way.
    case file(device: Int64, inode: UInt64, size: Int64?, sha256: String?)

    private enum Keys: String, CodingKey { case device, inode, size, sha256 }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: Keys.self)
        // A size that is there has to be a whole number too (null is not).
        let size = c.contains(.size) ? try c.decode(Int64.self, forKey: .size) : nil
        var sha256 = try? c.decode(String.self, forKey: .sha256)
        if let text = sha256, text.utf8.count != 64 || !text.utf8.allSatisfy({ (0x30...0x39).contains($0) || (0x61...0x66).contains($0) }) {
            sha256 = nil
        }
        self = .file(device: try c.decode(Int64.self, forKey: .device), inode: try c.decode(UInt64.self, forKey: .inode),
                     size: size, sha256: sha256)
    }

    /// Whether the record's text writes the device, the inode and any size as whole numbers,
    /// as the engine requires (`type(...) is int`): a decoder alone also reads 1.0, 1e2 or true.
    static func wholeNumbers(in data: Data) -> Bool {
        guard let top = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let item = top["output_file"] as? [String: Any] else { return false }
        return ["device", "inode", "size"].filter { $0 != "size" || item[$0] != nil }.allSatisfy { key in
            guard let number = item[key] as? NSNumber else { return false }
            return CFGetTypeID(number) != CFBooleanGetTypeID() && !CFNumberIsFloatType(number)
        }
    }
}

struct StoredFile: Equatable {
    var url: URL
    var size: Int64
    var name: String { url.lastPathComponent }
}

/// What looking at something in the data folder found. Could not look is never nothing there.
enum Look<Value> {
    /// Nothing is there: the look itself succeeded.
    case absent
    /// Something is there that the app could not look at or read, or would have to follow a
    /// link to reach. The text names the path and why.
    case unreadable(String)
    case found(Value)
}

extension Look where Value == Set<String> {
    /// The names, when the folder was listed; an absent folder holds none.
    var known: Set<String>? {
        switch self {
        case .absent: return []
        case .unreadable: return nil
        case .found(let names): return names
        }
    }
}

/// Read-only access to what the engine has written. The app never writes there.
enum Store {
    /// What is at a path below the data folder, without following a link: every step from the
    /// data folder to it has to be a real folder, not a link.
    static func entry(_ parts: [String]) -> Look<stat> {
        var path = Paths.dataRoot.path
        for (index, part) in parts.enumerated() {
            path += "/" + part
            var info = stat()
            guard lstat(path, &info) == 0 else {
                let error = errno
                return error == ENOENT ? .absent : .unreadable("\(path) could not be looked at: " + String(cString: strerror(error)))
            }
            if index == parts.count - 1 { return .found(info) }
            let type = info.st_mode & S_IFMT
            guard type == S_IFDIR else { return .unreadable("\(path) is \(type == S_IFLNK ? "a link" : "not a folder")") }
        }
        return .unreadable("\(path) is the data folder itself")
    }

    /// The names in a real folder below the data folder. A listing that fails part way is not
    /// a short list.
    static func names(_ parts: [String]) -> Look<Set<String>> {
        let path = ([Paths.dataRoot.path] + parts).joined(separator: "/")
        switch entry(parts) {
        case .absent: return .absent
        case .unreadable(let why): return .unreadable(why)
        case .found(let info):
            guard info.st_mode & S_IFMT == S_IFDIR else { return .unreadable("\(path) is \(info.st_mode & S_IFMT == S_IFLNK ? "a link" : "not a folder")") }
            let fd = open(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
            guard fd >= 0 else { return .unreadable("\(path) could not be listed: " + String(cString: strerror(errno))) }
            var opened = stat()
            guard fstat(fd, &opened) == 0, opened.st_dev == info.st_dev, opened.st_ino == info.st_ino,
                  let folder = fdopendir(fd) else {
                close(fd)
                return .unreadable("\(path) changed while it was being listed")
            }
            defer { closedir(folder) }
            var found = Set<String>()
            while true {
                errno = 0
                guard let item = readdir(folder) else {
                    if errno != 0 { return .unreadable("\(path) could not be listed: " + String(cString: strerror(errno))) }
                    break
                }
                let name = withUnsafeBytes(of: item.pointee.d_name) { String(decoding: $0.prefix(Int(item.pointee.d_namlen)), as: UTF8.self) }
                if name != ".", name != ".." { found.insert(name) }
            }
            return .found(found)
        }
    }

    /// The run IDs of the records in the records folder.
    static func recordNames() -> Look<Set<String>> {
        switch names(["records"]) {
        case .found(let all): return .found(Set(all.filter { $0.hasSuffix(".json") }.map { String($0.dropLast(5)) }))
        case .absent: return .absent
        case .unreadable(let why): return .unreadable(why)
        }
    }

    /// The bytes of a regular file below the data folder, reached without any link.
    static func contents(_ parts: [String]) -> Look<Data> {
        let path = ([Paths.dataRoot.path] + parts).joined(separator: "/")
        switch entry(parts) {
        case .absent: return .absent
        case .unreadable(let why): return .unreadable(why)
        case .found(let info):
            guard info.st_mode & S_IFMT == S_IFREG else { return .unreadable("\(path) is not a regular file") }
            let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
            guard fd >= 0 else { return .unreadable("\(path) could not be read: " + String(cString: strerror(errno))) }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
            var opened = stat()
            guard fstat(fd, &opened) == 0, opened.st_dev == info.st_dev, opened.st_ino == info.st_ino else {
                return .unreadable("\(path) changed while it was being read")
            }
            do { return .found(try handle.readToEnd() ?? Data()) } catch { return .unreadable("\(path) could not be read") }
        }
    }

    /// One record: a regular file, reached without a link, that decodes and names the run its
    /// file name says, as the engine requires.
    static func readRecord(_ id: String) -> Look<RunRecord> {
        let name = id + ".json"
        guard isFileName(name) else { return .unreadable("\(name) is not a record name") }
        let path = Paths.records.appendingPathComponent(name).path
        switch contents(["records", name]) {
        case .absent: return .absent
        case .unreadable(let why): return .unreadable(why)
        case .found(let data):
            guard var record = try? JSONDecoder().decode(RunRecord.self, from: data) else {
                return .unreadable("\(path) could not be decoded")
            }
            if case .file = record.outputFile, !RecordedFile.wholeNumbers(in: data) { record.outputFile = .malformed }
            return record.id == id ? .found(record) : .unreadable("\(path) names another run")
        }
    }

    static func record(_ id: String) -> RunRecord? {
        if case .found(let record) = readRecord(id) { return record }
        return nil
    }

    /// Whether a setup left its staging folder, and whether an installation is in place, only
    /// when that was seen; `entry` tells nothing there from could not look.
    static var setupStaged: Bool { if case .found = entry([".setup"]) { return true } else { return false } }
    static var installed: Bool { if case .found = entry([".local"]) { return true } else { return false } }

    /// The engine's journal of the latest setup, read by the same rule as a record.
    static func setupJournal() -> SetupJournal? {
        guard case .found(let data) = contents(["setup.json"]) else { return nil }
        return try? JSONDecoder().decode(SetupJournal.self, from: data)
    }

    /// Every run, newest first, and what could not be read: the records folder, or a record.
    static func listRecords() -> (records: [RunRecord], problems: [String]) {
        var records: [RunRecord] = [], problems: [String] = []
        switch recordNames() {
        case .absent: break
        case .unreadable(let why): problems.append(why)
        case .found(let ids):
            for id in ids {
                switch readRecord(id) {
                case .found(let record): records.append(record)
                case .unreadable(let why): problems.append(why)
                case .absent: break
                }
            }
        }
        return (records.sorted { ($0.started ?? "") > ($1.started ?? "") }, problems.sorted())
    }

    /// Every run that could be read, newest first.
    static func records() -> [RunRecord] { listRecords().records }

    /// What is left in a run's own folder (`.runtime/runs/<id>`) besides its private logs,
    /// which the engine keeps after cleaning up. Found and empty means confirmed clear.
    static func leftovers(of id: String) -> Look<[String]> {
        guard isRunID(id) else { return .unreadable("\(id) is not a run ID") }
        switch names([".runtime", "runs", id]) {
        case .absent: return .found([])
        case .unreadable(let why): return .unreadable(why)
        case .found(let all): return .found(all.subtracting(["private-logs"]).sorted())
        }
    }

    /// A run ID as the engine makes them: 32 lowercase hexadecimal digits.
    static func isRunID(_ id: String) -> Bool {
        id.utf8.count == 32 && id.utf8.allSatisfy { (0x30...0x39).contains($0) || (0x61...0x66).contains($0) }
    }

    /// One plain file name: nothing that leads into another folder.
    static func isFileName(_ name: String) -> Bool {
        !name.isEmpty && name != "." && name != ".." && !name.contains("/") && !name.contains("\0")
    }

    /// The run's decrypted IPA, as far as it can be confirmed: a regular file, not a link,
    /// directly in that run's own output folder (every step from the data folder a real
    /// folder), under the plain file name its record gives, not empty, the very file (device
    /// and inode) the record wrote down in `output_file` when it has one, with no more names
    /// than the engine gives it (its own and one in the Apps folder), and not the same file
    /// as anything in the run's encrypted or input folder. Such a folder that cannot be looked
    /// at leaves the output unconfirmed. A record whose `output_file` is there but malformed
    /// confirms no file. One with no `output_file` at all, from an engine that did not write
    /// it down, is confirmed by the other checks for the Library's older runs. With `fresh`,
    /// for a run or a setup the app just watched, the record has to say all of it, as the
    /// engine now does: the very file, its size and the SHA-256 of its contents (which
    /// `deliveredOutput` then reads the file against).
    static func lookOutput(of record: RunRecord, fresh: Bool = false) -> Look<StoredFile> {
        guard let name = record.outputFilename, isFileName(name), isRunID(record.id) else { return .absent }
        let parts = [".runtime", "runs", record.id, "output", name]
        let path = ([Paths.dataRoot.path] + parts).joined(separator: "/")
        let info: stat
        switch entry(parts) {
        case .absent: return .absent
        case .unreadable(let why): return .unreadable(why)
        case .found(let seen): info = seen
        }
        guard info.st_mode & S_IFMT == S_IFREG else { return .unreadable("\(path) is not a regular file") }
        guard info.st_size > 0 else { return .unreadable("\(path) is empty") }
        switch record.outputFile {
        case .file(let device, let inode, let size, let sha256):
            guard Int64(info.st_dev) == device, UInt64(info.st_ino) == inode else {
                return .unreadable("\(path) is not the file the run verified")
            }
            if let size, Int64(info.st_size) != size {
                return .unreadable("\(path) is not the size the run verified")
            }
            if fresh, size == nil || sha256 == nil {
                return .unreadable("\(path): the run's record does not say the size and the contents of the file it verified")
            }
        case .malformed:
            return .unreadable("\(path): the run's record does not say clearly which file it verified")
        case .none:
            guard !fresh else { return .unreadable("\(path): the run's record does not say which file it verified") }
        }
        guard info.st_nlink <= 2 else { return .unreadable("\(path) has \(info.st_nlink) names, more than the engine gives it") }
        for folder in ["encrypted", "input"] {
            switch names([".runtime", "runs", record.id, folder]) {
            case .absent: continue
            case .unreadable(let why): return .unreadable(why)
            case .found(let all):
                for other in all {
                    switch entry([".runtime", "runs", record.id, folder, other]) {
                    case .absent: continue
                    case .unreadable(let why): return .unreadable(why)
                    case .found(let kept):
                        if kept.st_dev == info.st_dev, kept.st_ino == info.st_ino {
                            return .unreadable("\(path) is the same file as the run's \(folder)/\(other)")
                        }
                    }
                }
            }
        }
        return .found(StoredFile(url: URL(fileURLWithPath: path), size: Int64(info.st_size)))
    }

    /// The run's output by the Library's rule (`lookOutput`, older records allowed).
    static func output(of record: RunRecord) -> StoredFile? {
        if case .found(let file) = lookOutput(of: record) { return file }
        return nil
    }

    /// The output of a run or a setup the app has just watched the engine finish: the same
    /// checks, the record has to name the very file it verified with its size and the SHA-256
    /// of its contents, as the engine does, and the file has to hold exactly that. The file
    /// is read once, here, off the main thread; the Library does not read it again.
    static func deliveredOutput(of record: RunRecord) async -> StoredFile? {
        guard case .found(let file) = lookOutput(of: record, fresh: true),
              case .file(let device, let inode, let size?, let sha256?) = record.outputFile else { return nil }
        let path = file.url.path
        let found: String? = await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(returning: contentsHash(path, device: device, inode: inode, size: size))
            }
        }
        // Looked at again after the reading: still that file, that size, under that name.
        guard found == sha256, case .found(let after) = lookOutput(of: record, fresh: true), after == file else { return nil }
        return file
    }

    /// The SHA-256 of a regular file's contents as lowercase hexadecimal digits, read through
    /// one descriptor: nil unless what was opened is the very file (device and inode) of that
    /// size, and neither its size nor its time of last change moved while it was read.
    static func contentsHash(_ path: String, device: Int64, inode: UInt64, size: Int64) -> String? {
        let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var before = stat()
        guard fstat(fd, &before) == 0, before.st_mode & S_IFMT == S_IFREG, Int64(before.st_dev) == device,
              UInt64(before.st_ino) == inode, Int64(before.st_size) == size else { return nil }
        var hash = SHA256(), total: Int64 = 0
        var buffer = [UInt8](repeating: 0, count: 1 << 20)
        while true {
            let count = buffer.withUnsafeMutableBytes { read(fd, $0.baseAddress, $0.count) }
            if count < 0 {
                if errno == EINTR { continue }
                return nil
            }
            if count == 0 { break }
            total += Int64(count)
            guard total <= size else { return nil }
            buffer.withUnsafeBytes { hash.update(bufferPointer: UnsafeRawBufferPointer(rebasing: $0.prefix(count))) }
        }
        var after = stat()
        guard total == size, fstat(fd, &after) == 0, after.st_size == before.st_size,
              after.st_mtimespec.tv_sec == before.st_mtimespec.tv_sec,
              after.st_mtimespec.tv_nsec == before.st_mtimespec.tv_nsec,
              after.st_ctimespec.tv_sec == before.st_ctimespec.tv_sec,
              after.st_ctimespec.tv_nsec == before.st_ctimespec.tv_nsec else { return nil }
        return hash.finalize().map { String(format: "%02x", $0) }.joined()
    }

    /// The Library's rule, the same for every page that lists or counts it: a record read by
    /// `readRecord`, status passed with nothing in it that says otherwise, naming an app,
    /// whose output `lookOutput` confirms. It does not ask for complete verification, a
    /// request label or `output_file`, so an earlier run is listed too.
    static func listed(_ record: RunRecord, outputConfirmed: Bool) -> Bool {
        record.settledPass && record.app != nil && outputConfirmed
    }

    /// The still-encrypted IPA the run started from, when the engine kept one: a regular file,
    /// not a link, in that run's own encrypted folder.
    static func encrypted(of record: RunRecord) -> StoredFile? {
        guard isRunID(record.id), case .found(let all) = names([".runtime", "runs", record.id, "encrypted"]),
              let name = all.sorted().first(where: { $0.hasSuffix(".ipa") && isFileName($0) }),
              case .found(let info) = entry([".runtime", "runs", record.id, "encrypted", name]),
              info.st_mode & S_IFMT == S_IFREG else { return nil }
        return StoredFile(url: Paths.runs.appendingPathComponent(record.id).appendingPathComponent("encrypted").appendingPathComponent(name),
                          size: Int64(info.st_size))
    }

    /// The same file under its app's name in the Apps folder, when the engine listed it there.
    static func listedCopy(of url: URL) -> URL? {
        guard let identity = try? url.resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier else { return nil }
        let folders = (try? FileManager.default.contentsOfDirectory(at: Paths.apps, includingPropertiesForKeys: nil)) ?? []
        for folder in folders {
            let listed = folder.appendingPathComponent(url.lastPathComponent)
            if let other = try? listed.resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier, other.isEqual(identity) {
                return listed
            }
        }
        return nil
    }
}

/// What the engine prints, gathered off the main thread in the order it arrives and handed
/// on a whole line at a time, so a line or a character that comes in two reads stays one.
final class OutputBuffer: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    private var ended = false

    /// An empty chunk is the end of the output.
    func add(_ chunk: Data) {
        lock.lock()
        if chunk.isEmpty { ended = true } else { data.append(chunk) }
        lock.unlock()
    }

    /// The finished lines received so far, and whether the output has ended. With `all`, the
    /// unfinished last line too.
    func take(all: Bool = false) -> (text: String, ended: Bool) {
        lock.lock()
        defer { lock.unlock() }
        var cut = data.count
        if !all {
            cut = data.lastIndex { $0 == 0x0A || $0 == 0x0D }.map { $0 - data.startIndex + 1 } ?? 0
        }
        let text = String(decoding: data.prefix(cut), as: UTF8.self)
        data = Data(data.dropFirst(cut))
        return (text, ended)
    }
}

/// Starting the engine. The app passes a target and reads the result. First setup, which
/// asks questions, goes through `SetupSession` instead.
enum Engine {
    static func process(_ arguments: [String], script: String = "entry.py", request: String? = nil) -> Process? {
        guard let root = Paths.engineRoot else { return nil }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = ["-B", root.appendingPathComponent("scripts").appendingPathComponent(script).path] + arguments
        process.currentDirectoryURL = root
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONUNBUFFERED"] = "1"
        // Never pass on a label this app did not make for this invocation.
        environment["IPA_LOOM_REQUEST"] = request
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        return process
    }

    /// Runs a short engine command and returns its exit code and combined output.
    static func capture(_ arguments: [String], script: String = "entry.py") async -> (code: Int32, output: String)? {
        guard let process = process(arguments, script: script) else { return nil }
        return await run(process)
    }

    static func run(_ process: Process) async -> (code: Int32, output: String)? {
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        return await withCheckedContinuation { continuation in
            DispatchQueue.global().async {
                do { try process.run() } catch { continuation.resume(returning: nil); return }
                let data = pipe.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                continuation.resume(returning: (process.terminationStatus, String(decoding: data, as: UTF8.self)))
            }
        }
    }

    /// How long after the engine exits the app goes on reading its output. A tool the engine
    /// started can hold the output open; the app does not wait for it without end.
    static let drainLimit: Duration = .seconds(2)

    /// How long the app waits for the engine's own check before it stops waiting.
    static let checkLimit: Duration = .seconds(20)

    /// The engine's own check (`--doctor`), bounded in time: a check that does not end within
    /// `checkLimit` is stopped and read as no answer. Nil when the engine could not be started.
    @MainActor
    static func doctor() async -> HealthReading? {
        guard let process = process(["--doctor"]) else { return nil }
        let pipe = Pipe()
        process.standardOutput = pipe
        process.standardError = pipe
        let buffer = OutputBuffer()
        pipe.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            buffer.add(data)
            if data.isEmpty { handle.readabilityHandler = nil }
        }
        do { try process.run() } catch {
            pipe.fileHandleForReading.readabilityHandler = nil
            return nil
        }
        let deadline = ContinuousClock.now + checkLimit
        while process.isRunning, ContinuousClock.now < deadline { try? await Task.sleep(for: .milliseconds(25)) }
        if process.isRunning {
            process.terminate()
            pipe.fileHandleForReading.readabilityHandler = nil
            return HealthReading(health: .problem(HealthReading.noAnswerInTime), detail: "")
        }
        // The rest of its output, for as long as a decryption's output is waited for.
        var output = ""
        let drained = ContinuousClock.now + drainLimit
        while true {
            let part = buffer.take()
            output += part.text
            if part.ended || ContinuousClock.now >= drained { break }
            try? await Task.sleep(for: .milliseconds(20))
        }
        pipe.fileHandleForReading.readabilityHandler = nil
        output += buffer.take(all: true).text
        return HealthReading.read(code: process.terminationStatus, output: output)
    }

    /// Apple's developer tools supply python3 and the Swift compiler the engine needs.
    /// `xcode-select -p` answers without opening the system's install window.
    static func developerToolsInstalled() async -> Bool {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        process.arguments = ["-p"]
        process.standardInput = FileHandle.nullDevice
        return await run(process)?.code == 0
    }
}

enum Health: Equatable {
    case checking
    case ready
    case setupRequired
    /// A setup was interrupted and left staged files to clean up.
    case pendingSetup
    case toolsMissing
    case engineMissing
    case problem(String)
}

enum TargetKind: String {
    case store, file, installedApp = "installed-app"

    static func guess(_ target: String) -> TargetKind {
        let lower = target.lowercased()
        if lower.hasSuffix(".app") || lower.hasSuffix(".app/") { return .installedApp }
        if lower.hasPrefix("http") || target.allSatisfy(\.isNumber) { return .store }
        return .file
    }
}
