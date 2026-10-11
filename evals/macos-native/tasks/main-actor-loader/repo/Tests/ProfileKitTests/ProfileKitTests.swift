import XCTest
@testable import ProfileKit

final class ProfileKitTests: XCTestCase {
    @MainActor
    func testApplyTrimsName() {
        let model = ProfileViewModel()
        model.beginLoading()
        model.apply(name: "  Grace Hopper ")
        XCTAssertEqual(model.displayName, "Grace Hopper")
        XCTAssertFalse(model.isLoading)
    }
}
