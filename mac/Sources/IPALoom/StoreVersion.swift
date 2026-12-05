import Foundation

/// What the App Store lists for an app now.
struct StoreListing: Equatable {
    /// The numeric App ID, which the engine takes as a target.
    let appID: String
    let version: String
}

enum StoreLookup {
    /// Apple's public lookup for one bundle identifier in one country's store. Only a plain
    /// bundle identifier and a two-letter country make an address.
    static func address(bundleID: String, country: String) -> URL? {
        guard !bundleID.isEmpty, bundleID.count <= 155,
              bundleID.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == ".") }),
              country.count == 2, country.allSatisfy({ $0.isASCII && $0.isLetter }) else { return nil }
        var parts = URLComponents(string: "https://itunes.apple.com/lookup")
        parts?.queryItems = [
            URLQueryItem(name: "bundleId", value: bundleID),
            URLQueryItem(name: "country", value: country.lowercased()),
            URLQueryItem(name: "entity", value: "software"),
            URLQueryItem(name: "limit", value: "1"),
        ]
        return parts?.url
    }

    /// The listing in a lookup answer, only when it is for `bundleID` itself.
    static func listing(in json: Data, bundleID: String) -> StoreListing? {
        guard let answer = try? JSONSerialization.jsonObject(with: json) as? [String: Any],
              let results = answer["results"] as? [[String: Any]],
              let app = results.first(where: { $0["bundleId"] as? String == bundleID }),
              let id = app["trackId"] as? Int, id > 0,
              let version = app["version"] as? String else { return nil }
        let clean = version.trimmingCharacters(in: .whitespaces)
        guard !clean.isEmpty, clean.count <= 40 else { return nil }
        return StoreListing(appID: String(id), version: clean)
    }

    /// Whether the store's version comes after the one held. Versions that are not plain
    /// numbers count as newer when they differ.
    static func isNewer(_ store: String, than held: String) -> Bool {
        if let a = ReleaseVersion(store), let b = ReleaseVersion(held) { return a > b }
        return store != held
    }
}

/// Asks the App Store which version of a decrypted app it lists now, when the user asks.
/// A check sends the app's bundle identifier and a country to Apple's public lookup; it
/// carries no account, model or file, and nothing is downloaded until the user starts a run.
@MainActor
final class StoreVersions: ObservableObject {
    enum State: Equatable {
        case checking
        case listed(StoreListing)
        case notListed
        case failed
    }

    /// By bundle identifier; an app that was never checked has no entry.
    @Published var states: [String: State] = [:]

    /// The Mac's own region first: most accounts shop in the store of the country they are
    /// in. The United States store is tried when that one does not list the app.
    private var countries: [String] {
        var list: [String] = []
        if let region = Locale.current.region?.identifier, region.count == 2 { list.append(region.lowercased()) }
        if !list.contains("us") { list.append("us") }
        return list
    }

    func check(_ bundleID: String) async {
        guard states[bundleID] != .checking else { return }
        states[bundleID] = .checking
        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        var reached = false
        for country in countries {
            guard let address = StoreLookup.address(bundleID: bundleID, country: country) else { continue }
            let request = URLRequest(url: address, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20)
            guard let (data, response) = try? await session.data(for: request),
                  (response as? HTTPURLResponse)?.statusCode == 200, data.count <= 2_000_000 else { continue }
            reached = true
            if let listing = StoreLookup.listing(in: data, bundleID: bundleID) {
                states[bundleID] = .listed(listing)
                return
            }
        }
        states[bundleID] = reached ? .notListed : .failed
    }

    /// One app after another. Apple's lookup allows only so many questions a minute, so a
    /// long Library is asked slowly.
    func check(all bundleIDs: [String]) async {
        for (index, id) in bundleIDs.enumerated() {
            if index > 0, bundleIDs.count > 10 { try? await Task.sleep(for: .seconds(3)) }
            await check(id)
        }
    }
}
