import Foundation

@MainActor
public final class ProfileViewModel {
    public private(set) var displayName = ""
    public private(set) var isLoading = false

    public init() {}

    public func beginLoading() {
        isLoading = true
    }

    public func apply(name: String) {
        displayName = name.trimmingCharacters(in: .whitespacesAndNewlines)
        isLoading = false
    }

    public func fail() {
        isLoading = false
    }
}

public struct ProfileLoader: Sendable {
    public var fetchName: @Sendable () async throws -> String

    public init(fetchName: @escaping @Sendable () async throws -> String) {
        self.fetchName = fetchName
    }

    /// Fetches the profile name and shows it in the view model.
    public func load(into model: ProfileViewModel) async throws {
        await model.beginLoading()
        do {
            let name = try await fetchName()
            await model.apply(name: name)
        } catch {
            await model.fail()
            throw error
        }
    }
}
