import SwiftUI

/// The Library: every decrypted app that is still on disk, with its files.
struct LibraryPage: View {
    @EnvironmentObject var model: AppModel
    @ViewState private var search = ""

    private var shown: [LibraryApp] {
        let all = model.libraryApps
        guard !search.isEmpty else { return all }
        return all.filter { app in
            app.bundleID.localizedCaseInsensitiveContains(search) || app.copies.contains { $0.displayName.localizedCaseInsensitiveContains(search) }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                TextField("Search", text: $search).textFieldStyle(.roundedBorder).frame(maxWidth: 300)
                Spacer()
                if !model.libraryRecords.isEmpty {
                    Button { Task { await model.store.check(all: model.libraryBundleIDs) } } label: {
                        Label("Check App Store Versions", systemImage: "arrow.down.app")
                    }
                    .secondaryButtonStyle()
                    .help("Asks the App Store which version of each app it lists now")
                }
                Button { model.refresh() } label: { Label("Refresh", systemImage: "arrow.clockwise") }.secondaryButtonStyle()
            }
            .padding(.horizontal, 28).padding(.top, 12)

            let problems = model.libraryProblems
            if !problems.isEmpty {
                // Could not look is not nothing there: say what the Library may be missing.
                Text("The Library may be incomplete. Not confirmed: " + problems.prefix(3).joined(separator: "; ")
                     + (problems.count > 3 ? "; and \(problems.count - 3) more." : ""))
                    .font(.small).foregroundStyle(Palette.amber).lineLimit(4)
                    .padding(.horizontal, 28).padding(.top, 8)
            }

            if model.libraryRecords.isEmpty {
                VStack(spacing: 8) {
                    Image(systemName: "square.grid.2x2").font(.system(size: 34)).foregroundStyle(Palette.muted)
                    Text(problems.isEmpty ? "No decrypted apps yet" : "No confirmed decrypted apps").font(.heading)
                    Text("Apps you decrypt appear here with their files.").foregroundStyle(Palette.muted)
                    Button("Decrypt an App") { model.page = .decrypt }.primaryButtonStyle().padding(.top, 4)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 360), spacing: 14, alignment: .top)], spacing: 14) {
                        ForEach(shown) { LibraryCard(app: $0, store: model.store) }
                    }
                    .padding(28)
                }
                Text(summary).font(.note).foregroundStyle(Palette.muted).padding(.horizontal, 28).padding(.bottom, 14)
            }
        }
    }

    private var summary: String {
        let files = model.libraryRecords.flatMap { [model.output(of: $0), model.encrypted(of: $0)].compactMap { $0 } }
        let bytes = files.reduce(Int64(0)) { $0 + $1.size }
        let apps = model.libraryApps.count
        return "\(apps) \(apps == 1 ? "app" : "apps") · \(files.count) \(files.count == 1 ? "file" : "files") · "
            + ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file) + " in your private data folder"
    }
}

/// One app: its newest decrypted version in full, then every earlier copy still on disk.
struct LibraryCard: View {
    @EnvironmentObject var model: AppModel
    var app: LibraryApp
    @ObservedObject var store: StoreVersions
    /// Whether every earlier version is listed, or only the first few.
    @ViewState private var showsAll = false
    private static let fewEarlier = 3
    /// Room for five rows and the edge of a sixth, which shows that the list goes on.
    private static let listHeight: CGFloat = 300

    var body: some View {
        let record = app.copies[0]
        VStack(alignment: .leading, spacing: 9) {
            HStack(spacing: 12) {
                LetterTile(name: record.displayName)
                VStack(alignment: .leading, spacing: 1) {
                    Text(record.displayName).font(.heading).lineLimit(1)
                    Text(["Version \(record.app?.version ?? "?")", record.startedDate?.shortLabel].compactMap { $0 }.joined(separator: " · "))
                        .font(.small).foregroundStyle(Palette.muted)
                }
                Spacer()
                if record.verified { Tag(text: "Verified", color: Palette.green) }
            }
            FileRow(title: "Encrypted (original)", file: model.encrypted(of: record),
                    missing: record.inputKind == "installed-app" ? "Not available: read from the installed app" : record.inputKind == "file" ? "Your own file, not copied" : "Not kept for this run",
                    encrypted: true)
            FileRow(title: "Decrypted", file: model.output(of: record), missing: "Removed", encrypted: false,
                    delete: { model.delete(record) })
            if app.copies.count > 1 {
                Text("Earlier versions").font(.small.weight(.semibold)).foregroundStyle(Palette.muted).padding(.top, 3).padding(.horizontal, 2)
                let earlier = Array(app.copies.dropFirst())
                if showsAll, earlier.count > Self.fewEarlier {
                    // Every earlier version, in a list that scrolls inside the card so the
                    // card stays the same height however many there are.
                    ScrollView {
                        VStack(spacing: 9) { ForEach(earlier) { EarlierRow(record: $0) } }
                    }
                    .frame(height: Self.listHeight)
                } else {
                    ForEach(earlier.prefix(Self.fewEarlier)) { EarlierRow(record: $0) }
                }
                if earlier.count > Self.fewEarlier {
                    Button(showsAll ? "Show Fewer" : "Show \(earlier.count - Self.fewEarlier) More") { showsAll.toggle() }
                        .buttonStyle(.link).font(.small).padding(.horizontal, 2)
                }
            }
            if let identity = record.app { StoreRow(app: identity, state: store.states[identity.bundleID]) }
        }
        .glassCard()
    }
}

/// An earlier decrypted copy of an app, on one line.
struct EarlierRow: View {
    @EnvironmentObject var model: AppModel
    var record: RunRecord

    var body: some View {
        let file = model.output(of: record)
        HStack(spacing: 10) {
            Image(systemName: "doc.zipper").font(.section).foregroundStyle(Palette.green).frame(width: 26)
            VStack(alignment: .leading, spacing: 1) {
                Text("Version \(record.app?.version ?? "?")").font(.note)
                Text([record.startedDate?.shortLabel, file.map { ByteCountFormatter.string(fromByteCount: $0.size, countStyle: .file) }]
                        .compactMap { $0 }.joined(separator: " · "))
                    .font(.small).foregroundStyle(Palette.muted).lineLimit(1)
            }
            Spacer(minLength: 8)
            if let original = model.encrypted(of: record) {
                RevealButton(file: original, encrypted: true)
            }
            if let file {
                RevealButton(file: file)
                DeleteButton { model.delete(record) }
            }
        }
        .padding(.horizontal, 10).padding(.vertical, 8)
        .background(Palette.ink.opacity(0.05), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
    }
}

/// The App Store's current version of a Library app, and a way to decrypt it when the
/// Library does not hold it yet.
struct StoreRow: View {
    @EnvironmentObject var model: AppModel
    var app: AppIdentity
    var state: StoreVersions.State?

    var body: some View {
        HStack(spacing: 10) {
            switch state {
            case nil:
                Spacer(minLength: 0)
                checkButton("Check App Store Version")
            case .checking:
                ProgressView().controlSize(.small)
                Text("Asking the App Store…").font(.small).foregroundStyle(Palette.muted)
                Spacer(minLength: 0)
            case .listed(let listing):
                if model.isMissing(listing, of: app.bundleID) {
                    Text("Version \(listing.version) is on the App Store").font(.small).foregroundStyle(Palette.amber).lineLimit(1)
                    Spacer(minLength: 8)
                    Button("Decrypt \(listing.version)") { model.start(target: listing.appID) }
                        .primaryButtonStyle().buttonBorderShape(.capsule).controlSize(.small).disabled(!model.canDecrypt)
                        .help(model.canDecrypt ? "Downloads and decrypts the App Store's current version" : "Available when setup is ready and no other run is in progress")
                } else {
                    Text(StoreLookup.isNewer(listing.version, than: app.version)
                         ? "Version \(listing.version), the App Store's current one, is in your Library"
                         : "This is the App Store's current version")
                        .font(.small).foregroundStyle(Palette.muted).lineLimit(1)
                    Spacer(minLength: 8)
                    checkButton("Check Again")
                }
            case .notListed:
                Text("Not found on the App Store").font(.small).foregroundStyle(Palette.muted)
                Spacer(minLength: 8)
                checkButton("Check Again")
            case .failed:
                Text("The App Store could not be reached").font(.small).foregroundStyle(Palette.muted)
                Spacer(minLength: 8)
                checkButton("Try Again")
            }
        }
        .padding(.horizontal, 2)
    }

    private func checkButton(_ title: String) -> some View {
        Button(title) { Task { await model.store.check(app.bundleID) } }.buttonStyle(.link).font(.small)
    }
}

/// Every run the engine has recorded, passed or not.
struct ActivityPage: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        if model.records.isEmpty {
            Text(model.recordProblems.isEmpty ? "No runs yet" : "The runs could not be read: " + model.recordProblems.joined(separator: "; "))
                .foregroundStyle(model.recordProblems.isEmpty ? Palette.muted : Palette.amber).frame(maxWidth: .infinity, maxHeight: .infinity)
        } else {
            ScrollView {
                VStack(spacing: 0) {
                    ForEach(model.records) { record in
                        HStack(spacing: 12) {
                            Image(systemName: record.passed ? "checkmark.circle.fill" : "xmark.circle.fill")
                                .foregroundStyle(record.passed ? Palette.green : Palette.red)
                            VStack(alignment: .leading, spacing: 1) {
                                Text(record.displayName)
                                Text(detail(record)).font(.small).foregroundStyle(Palette.muted)
                            }
                            Spacer()
                            Text(record.startedDate?.shortLabel ?? "").font(.small).foregroundStyle(Palette.muted)
                        }
                        .padding(.vertical, 9)
                        if record.id != model.records.last?.id { Divider() }
                    }
                }
                .glassCard(padding: 14)
                .padding(28)
            }
        }
    }

    private func detail(_ record: RunRecord) -> String {
        var parts = [record.kindLabel]
        if let version = record.app?.version { parts.append("Version \(version)") }
        if record.passed {
            if let start = record.startedDate, let end = record.endedDate {
                parts.append(String(format: "%.0f s", max(end.timeIntervalSince(start), 1)))
            }
            if model.output(of: record) == nil, record.outputFilename != nil { parts.append("file removed") }
        } else {
            parts.append(record.status == "failed" ? "Failed" : record.status.capitalized)
        }
        return parts.joined(separator: " · ")
    }
}
