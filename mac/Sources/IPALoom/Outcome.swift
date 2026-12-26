import Foundation

/// How the app reads what the engine reported. Kept apart from the windows and the processes
/// so each decision can be checked on its own: an exit code alone never means an output exists.

/// The state of a decryption or a setup the app started.
enum RunState: Equatable { case running, passed, failed(String), cancelled }

enum Request {
    /// A label for one engine invocation. The engine writes it into the record that invocation
    /// creates (`IPA_LOOM_REQUEST`), which is how the app tells its own result from any other.
    static func new() -> String {
        UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased()
    }
}

enum RunArguments {
    static let refusal = "Enter an App Store link, an App ID, an IPA or an installed app. Options are not accepted here."

    /// The engine's arguments for decrypting one target, or nil for text that is not a target.
    /// The target field is for an app, never for an option: anything shaped like one is
    /// refused, and the target goes after `--` so the engine cannot read it as one either.
    static func make(target: String, kind: TargetKind, suffix: String?) -> [String]? {
        let target = target.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !target.isEmpty, !target.hasPrefix("-") else { return nil }
        var arguments: [String] = []
        // Only an App Store download has an encrypted original the user does not already hold.
        if kind == .store { arguments.append("--keep-encrypted") }
        if let suffix, !suffix.isEmpty { arguments += ["--suffix", suffix] }
        return arguments + ["--", target]
    }
}

enum RunOutcome {
    static let unconfirmed = "The engine finished, but the app could not confirm a verified output for this request. See the engine output below, and check the Library before decrypting again."
    static let outputCutShort = "The engine's last output could not be read in full: a tool it started kept the output open."

    /// What a finished decryption amounts to. `record` is the record carrying this request's
    /// label as it is on disk after the engine exited, or nil when there is none to read;
    /// `recordSeen` is whether one was seen while it ran; `outputExists` is whether the
    /// record's output is confirmed (`Store.lookOutput`). `log` holds what the engine printed
    /// that bears on the result (its stop reasons and its warnings about kept files),
    /// gathered as it arrived and not cut to what the page shows. `unreadable` is whether this
    /// invocation left signs of a run that cannot be read (a new record that does not decode,
    /// a new run folder with no record), or a folder that tells could not be looked at;
    /// `folder` is where that run's files would be. `leftover` is what was seen on disk that
    /// stands against a clean up (working files still in the run's folder, or that folder
    /// could not be looked at), nil when the run's folder was seen clear.
    static func decide(code: Int32, cancelRequested: Bool, record: RunRecord?, outputExists: Bool, log: [String],
                       recordSeen: Bool = false, outputComplete: Bool = true,
                       unreadable: Bool = false, folder: String? = nil, leftover: String? = nil) -> RunState {
        let stopped = log.last { $0.hasPrefix("Stopped: ") }.map { String($0.dropFirst(9)) }
        if code != 0 {
            if cancelRequested {
                // Asking to stop is not the engine saying it cleaned up. That is claimed only
                // when the run's record says so, its folder holds no working files and nothing
                // the engine printed says otherwise; "not started" only when every folder
                // that would show a run was looked at and shows none, and nothing was printed
                // about kept files.
                let warning = stopped ?? log.last(where: warnsOfKeptFiles)
                if let record {
                    return record.cleanedUp && warning == nil && leftover == nil
                        ? .cancelled : .failed(cancelUnconfirmed(warning, folder: folder, seen: leftover))
                }
                if recordSeen { return .failed(cancelUnconfirmed(warning, folder: folder, seen: leftover)) }
                if unreadable { return .failed(cancelUnknown(warning, folder: folder, seen: leftover)) }
                if let stopped { return .failed(stopped) }
                if let warning { return .failed(cancelUnconfirmed(warning, folder: folder)) }
                return .cancelled
            }
            // The engine saved and verified the decrypted app, then could not keep the
            // encrypted original: said as that, only when the record and the file bear out
            // the delivery by the same rule as a success.
            if let record, record.confirmed, record.encryptedErrorNoted, outputExists {
                return .failed(originalNotKept(stopped))
            }
            // The engine says the app was saved, but the app could not confirm that file:
            // its words are not repeated as the result.
            if let record, record.passed, record.encryptedErrorNoted { return .failed(unconfirmed) }
            if let stopped { return .failed(stopped) }
            return .failed("The engine stopped with exit code \(code)." + (outputComplete ? "" : " " + outputCutShort))
        }
        guard let record, record.confirmed, outputExists else { return .failed(unconfirmed) }
        // Exit 0 with a record that says the encrypted original was not kept: the decrypted
        // app is delivered, and not everything that was asked for was done.
        if record.encryptedErrorNoted { return .failed(originalNotKept(stopped)) }
        return .passed
    }

    /// Whether the run delivered its decrypted app, whatever else it could not do: the two
    /// results above that say the app is in the Library. `outputExists` as in `decide`.
    static func delivered(code: Int32, cancelRequested: Bool, record: RunRecord?, outputExists: Bool) -> Bool {
        guard let record, record.confirmed, outputExists else { return false }
        return code == 0 || (!cancelRequested && record.encryptedErrorNoted)
    }

    /// A run that delivered its verified decrypted app but did not keep the encrypted original.
    static func originalNotKept(_ stopped: String?) -> String {
        "The decrypted app passed verification and is in your Library, but its encrypted original was not kept."
            + (stopped.map { " The engine said: " + ($0.hasSuffix(".") ? $0 : $0 + ".") } ?? "")
    }

    /// A line in which the engine says it left files in place, or that a tool it started may
    /// not have ended.
    static func warnsOfKeptFiles(_ line: String) -> Bool {
        let lower = line.lowercased()
        return lower.contains("preserv") || lower.contains("kept") || lower.contains("may still be running")
            || lower.contains("unresolved child") || lower.contains("recovery required")
    }

    /// `seen` is what the app itself found on disk, when that is what stands against a clean up.
    static func cancelUnconfirmed(_ stopped: String?, folder: String? = nil, seen: String? = nil) -> String {
        var lead = "Cancelled, but the engine did not confirm that it cleaned up this run, so its files may still be there."
        if let folder { lead += " They would be in \(folder)." }
        if let seen { lead += " " + sentence(seen) }
        return lead + said(stopped)
    }

    /// A cancel after which it is not known whether a run started or what is left of it: this
    /// invocation left signs of a run the app cannot read, or a folder that would tell could
    /// not be looked at.
    static func cancelUnknown(_ stopped: String?, folder: String?, seen: String? = nil) -> String {
        var lead = "Cancelled, but it could not be confirmed whether the engine started a run or cleaned it up."
        if let seen { lead += " " + sentence(seen) }
        if let folder { lead += " Any files it left are in \(folder)." }
        return lead + said(stopped)
    }

    private static func sentence(_ text: String) -> String {
        let first = text.prefix(1).uppercased() + text.dropFirst()
        return first.hasSuffix(".") ? first : first + "."
    }

    private static func said(_ stopped: String?) -> String {
        guard let stopped else { return " Open Setup & Health and check again before decrypting." }
        return " The engine said: " + (stopped.hasSuffix(".") ? stopped : stopped + ".")
    }

    /// What to say about a cancelled run: `hadRun` is whether the engine had recorded one.
    static func cancelled(hadRun: Bool) -> String {
        hadRun ? "Cancelled. The engine cleaned up its run." : "Cancelled before the engine started a run."
    }
}

/// The engine's journal of the latest setup (`setup.json`), as far as the app reads it.
struct SetupJournal: Decodable, Equatable {
    struct FirstOutput: Decodable, Equatable {
        var run: String
        var file: String
    }
    var request: String?
    var status: String?
    var firstOutput: FirstOutput?
    /// Set by the engine when saving the first decrypted app failed.
    var firstOutputError: String?
    /// Whether the engine noted that the first app's encrypted original could not be kept
    /// (`encrypted_error`), whatever it wrote there.
    var encryptedErrorNoted = false
    enum CodingKeys: String, CodingKey {
        case request, status, firstOutput = "first_output", firstOutputError = "first_output_error"
        case encryptedError = "encrypted_error"
    }

    init(request: String? = nil, status: String? = nil, firstOutput: FirstOutput? = nil, firstOutputError: String? = nil,
         encryptedErrorNoted: Bool = false) {
        (self.request, self.status, self.firstOutput) = (request, status, firstOutput)
        (self.firstOutputError, self.encryptedErrorNoted) = (firstOutputError, encryptedErrorNoted)
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        request = try c.decodeIfPresent(String.self, forKey: .request)
        status = try c.decodeIfPresent(String.self, forKey: .status)
        firstOutput = try c.decodeIfPresent(FirstOutput.self, forKey: .firstOutput)
        firstOutputError = try c.decodeIfPresent(String.self, forKey: .firstOutputError)
        encryptedErrorNoted = c.contains(.encryptedError)
    }
}

/// What is known about the first decrypted app a setup was to save.
enum FirstApp: Equatable {
    /// The journal, the run's record and the file agree: it is in the Library.
    case saved
    /// This setup's journal says saving it failed, and the Library holds nothing from this setup.
    case notSaved
    /// Neither can be confirmed. `listed` is whether the Library shows a copy this setup made.
    case unconfirmed(listed: Bool)
}

enum SetupOutcome {
    /// Whether the journal is this setup's own and says it finished: only then did the
    /// engine record a verified model for this setup.
    static func verified(journal: SetupJournal?, request: String) -> Bool {
        journal?.request == request && journal?.status == "passed"
    }

    /// The run and file this setup's journal names as its first decrypted app, or nil when the
    /// journal is of another setup or names none. Setup being ready and its first file being
    /// saved are two facts: the engine exits 0 for the first even when the second failed.
    static func first(journal: SetupJournal?, request: String) -> SetupJournal.FirstOutput? {
        guard let journal, verified(journal: journal, request: request) else { return nil }
        return journal.firstOutput
    }

    /// Whether the record and the file bear out a saved first app: the journal, the record
    /// and the disk have to agree on the request, the run and the file name. `outputExists`
    /// is whether `Store.deliveredOutput` confirms the record's file.
    static func delivered(first: SetupJournal.FirstOutput?, record: RunRecord?, request: String, outputExists: Bool) -> Bool {
        guard let first, let record, record.id == first.run, record.request == request,
              record.outputFilename == first.file, record.confirmed else { return false }
        return outputExists
    }

    /// The first app, from the journal, every record and the files. "Not saved" is said only
    /// when this setup's journal says so and the Library would not show a copy from it;
    /// `complete` is whether every record could be read, without which that is not known.
    /// `outputExists` is the rule for a run just finished (`Store.deliveredOutput`), `inLibrary`
    /// the Library's own (`Store.output`).
    static func firstApp(journal: SetupJournal?, request: String, records: [RunRecord],
                         outputExists: (RunRecord) -> Bool, inLibrary: ((RunRecord) -> Bool)? = nil,
                         complete: Bool = true) -> FirstApp {
        let first = first(journal: journal, request: request)
        if let first, let record = records.first(where: { $0.id == first.run }),
           delivered(first: first, record: record, request: request, outputExists: outputExists(record)) {
            return .saved
        }
        // The Library's own rule, for the records this setup labelled.
        let listed = records.contains { $0.request == request && Store.listed($0, outputConfirmed: inLibrary?($0) ?? outputExists($0)) }
        if !listed, complete, verified(journal: journal, request: request), journal?.firstOutput == nil, journal?.firstOutputError != nil {
            return .notSaved
        }
        return .unconfirmed(listed: listed)
    }

    static let cancelledClean = "Nothing was installed. You can start again when you are ready."
    static let cancelledLeftovers = "Setup was cancelled, but what it had staged is still in the data folder. Open Setup & Health to see what to do before starting again."
    static let cancelledInstalled = "Setup was cancelled after the installation was already in place. Open Setup & Health to check it."

    /// What a cancelled setup left, from what is in the data folder afterwards: `staged` and
    /// `installed` are what was seen there, `unlooked` what could not be looked at.
    static func cancelled(staged: Bool, installed: Bool, unlooked: String? = nil) -> RunState {
        if staged { return .failed(cancelledLeftovers) }
        if installed { return .failed(cancelledInstalled) }
        if let unlooked {
            return .failed("Setup was cancelled, but the app could not see what it left in the data folder: \(unlooked). Open Setup & Health to check it before starting again.")
        }
        return .cancelled
    }

    static func message(app: String, delivered: Bool) -> String {
        message(app: app, first: delivered ? .saved : .notSaved, verified: true)
    }

    /// Whether this setup's own journal, or the record of the run it names as its first app,
    /// notes that the encrypted original of that app could not be kept. A third fact, apart
    /// from readiness and from the first app being saved.
    static func originalNotKept(journal: SetupJournal?, request: String, records: [RunRecord]) -> Bool {
        guard let journal, journal.request == request else { return false }
        if journal.encryptedErrorNoted { return true }
        guard let run = journal.firstOutput?.run else { return false }
        return records.contains { $0.id == run && $0.request == request && $0.encryptedErrorNoted }
    }

    /// What is known about the first app, said on its own, apart from readiness.
    /// `originalNotKept` adds what the engine noted about its encrypted original.
    static func firstAppText(app: String, first: FirstApp, originalNotKept: Bool = false) -> String {
        let text: String
        switch first {
        case .saved:
            text = "\(app) is in your Library as the first decrypted app."
        case .notSaved:
            text = "\(app) was not saved to your Library; decrypt it from the Decrypt page to get it."
        case .unconfirmed(listed: true):
            text = "The app could not confirm whether \(app) was saved as the first decrypted app, but the Library shows a copy this setup made. Check it there before decrypting it again."
        case .unconfirmed(listed: false):
            text = "The app could not confirm whether \(app) was saved as the first decrypted app. Check the Library before decrypting it again."
        }
        guard originalNotKept else { return text }
        return text + (first == .saved
            ? " Its encrypted original was not kept; decrypt it again from the Decrypt page if you want one."
            : " The engine also noted that its encrypted original was not kept.")
    }

    /// What a setup that ended ready says: readiness, then the first app. `verified` is whether
    /// this setup's own journal recorded the verified model; without it the app says only that
    /// IPA Loom is ready.
    static func message(app: String, first: FirstApp, verified: Bool, originalNotKept: Bool = false) -> String {
        (verified ? "The model is verified and IPA Loom is ready. " : "IPA Loom is ready. ")
            + firstAppText(app: app, first: first, originalNotKept: originalNotKept)
    }

    /// A setup that exited without an error while the engine's own check did not give its
    /// ready answer: readiness, then the first app. `reading` is that check, nil when it could
    /// not be run. A problem the reading names is said as it is; otherwise the check's first
    /// line is quoted.
    static func notReady(_ reading: HealthReading?, app: String, first: FirstApp, originalNotKept: Bool = false) -> String {
        var text = "Setup ended without reporting an error, but IPA Loom is not ready to decrypt until the engine's own check confirms it. "
        if case .problem(let why) = reading?.health {
            text += why.hasSuffix(".") ? why : why + "."
        } else if let line = reading?.detail.split(whereSeparator: \.isNewline).first {
            text += "The check says \"\(line)\"."
        } else {
            text += "The check could not be run."
        }
        return text + " " + firstAppText(app: app, first: first, originalNotKept: originalNotKept) + " Open Setup & Health to check it."
    }
}

struct HealthReading: Equatable {
    var health: Health
    var detail: String
    /// Why the engine would refuse to clean up an unfinished setup right now, when it says so.
    var blocked: String?

    static let noAnswer = "The engine's check gave no answer."
    static let cutShort = "The engine's check did not give its usual ready answer in full."
    static let noAnswerInTime = "The engine's check did not answer within \(Engine.checkLimit.components.seconds) seconds and was stopped."

    /// Reads `--doctor`. Ready only on the engine's whole positive answer: exit 0, and the
    /// lines that are not blank are exactly `Ready` and then `Private data: ` followed by
    /// `root`, the data folder this app reads, spelled as the engine spells it. Anything else
    /// (no output, another line before, between or after, any other text, no folder or
    /// another folder named) is not a confirmed ready. The folder the answer names is only
    /// compared as text: nothing is looked at there. The same reading decides Setup's end
    /// and Setup & Health.
    static func read(code: Int32, output: String, root: String = Paths.dataRootPath) -> HealthReading {
        let lines = output.split(whereSeparator: \.isNewline).map(String.init)
        var reading = HealthReading(health: .ready, detail: lines.joined(separator: "\n"), blocked: nil)
        if code == 0 {
            let said = lines.filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
            let expected: [(String) -> Bool] = [{ $0 == "Ready" }, { $0.hasPrefix("Private data: ") }]
            if said.count == expected.count, zip(said, expected).allSatisfy({ $1($0) }) {
                // The engine answered for the folder it uses. Ready is said only when that is
                // the folder this app shows, or the app would be showing another one's state.
                let named = String(said[1].dropFirst("Private data: ".count))
                if named == root { return reading }
                reading.health = .problem(named.trimmingCharacters(in: .whitespaces).isEmpty
                    ? "The engine's check did not say which data folder it answered for, so it is not known to be the one this app reads (\(root))."
                    : "The engine's check answered for another data folder (\(named)) than the one this app reads (\(root)).")
                return reading
            }
            if said.isEmpty {
                reading.health = .problem(noAnswer)
            } else if let index = said.indices.first(where: { $0 >= expected.count || !expected[$0](said[$0]) }) {
                reading.health = .problem("The engine's check did not give its usual ready answer. It said \"\(said[index])\".")
            } else {
                reading.health = .problem(cutShort)
            }
            return reading
        }
        if lines.first?.hasPrefix("Pending setup") == true {
            reading.health = .pendingSetup
            if lines.first == "Pending setup: blocked" {
                reading.blocked = lines.dropFirst().first ?? "A tool from that setup may still be running."
            }
        } else if lines.first == "Setup required" {
            reading.health = .setupRequired
        } else {
            // A reason the engine gave; otherwise what it said, never taken for an answer.
            let first = lines.first { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
            let message = lines.first { $0.hasPrefix("Stopped: ") }.map { String($0.dropFirst(9)) }
                ?? first.map { "The check stopped with exit code \(code). It said \"\($0)\"." }
            reading.health = .problem(message ?? "The check stopped with exit code \(code).")
        }
        return reading
    }
}

enum Recovery {
    /// Why cleaning up an unfinished setup did not finish, or nil when it did. The reason
    /// outlives the health check that follows, which only says a setup is still pending.
    static func problem(_ result: (code: Int32, output: String)?) -> String? {
        guard let result else { return "The engine could not be started." }
        if result.code == 0 { return nil }
        let lines = result.output.split(whereSeparator: \.isNewline).map(String.init)
        if let stopped = lines.last(where: { $0.hasPrefix("Stopped: ") }) { return String(stopped.dropFirst(9)) }
        return "Clean up stopped with exit code \(result.code) and gave no reason."
    }

    /// The reason to show while a setup is pending: a clean up that just failed, or what the
    /// engine says stands in its way.
    static func reason(problem: String?, blocked: String?) -> String? { problem ?? blocked }

    /// Clean Up is offered only while nothing is known to stand in its way: pressing it again
    /// would be refused for the same reason. Check Again asks afresh.
    static func offersCleanUp(problem: String?, blocked: String?) -> Bool { problem == nil && blocked == nil }

    static func explanation(problem: String?, blocked: String?) -> String {
        guard let reason = reason(problem: problem, blocked: blocked) else {
            return "Clean up what it left behind, then start setup again."
        }
        let sentence = reason.hasSuffix(".") ? reason : reason + "."
        // A clean up that was tried and stopped, or one the engine says cannot start yet.
        let lead = problem != nil ? "Clean up did not finish: " : "Clean up cannot run yet: "
        return lead + "\(sentence) What that setup left was kept. See \"Setup was interrupted\" in docs/OPERATIONS.md, then check again."
    }
}
