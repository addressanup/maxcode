import XCTest
@testable import ProfileKit

private struct Offline: Error {}

private actor Gate {
    private var seenLoading = false

    func record(_ loading: Bool) {
        seenLoading = seenLoading || loading
    }

    var sawLoading: Bool { seenLoading }
}

final class HiddenProfileKitTests: XCTestCase {
    func testLoadShowsTrimmedName() async throws {
        let model = await ProfileViewModel()
        try await ProfileLoader(fetchName: { "  Ada Lovelace \n" }).load(into: model)
        let name = await model.displayName
        let loading = await model.isLoading
        XCTAssertEqual(name, "Ada Lovelace")
        XCTAssertFalse(loading)
    }

    func testLoadingIsTrueWhileFetching() async throws {
        let model = await ProfileViewModel()
        let gate = Gate()
        try await ProfileLoader(fetchName: {
            await gate.record(await model.isLoading)
            return "Linus"
        }).load(into: model)
        let sawLoading = await gate.sawLoading
        XCTAssertTrue(sawLoading)
    }

    func testFailureRethrowsAndClearsLoading() async {
        let model = await ProfileViewModel()
        do {
            try await ProfileLoader(fetchName: { throw Offline() }).load(into: model)
            XCTFail("load(into:) should throw")
        } catch {
            XCTAssertTrue(error is Offline)
        }
        let loading = await model.isLoading
        let name = await model.displayName
        XCTAssertFalse(loading)
        XCTAssertEqual(name, "")
    }
}
