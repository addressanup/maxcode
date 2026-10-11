import XCTest
@testable import VersionKit

final class VersionKitTests: XCTestCase {
    func testParsing() {
        let version = SemanticVersion("1.2.3-beta.1")
        XCTAssertEqual(version?.major, 1)
        XCTAssertEqual(version?.patch, 3)
        XCTAssertEqual(version?.prerelease, "beta.1")
    }

    func testInvalidVersions() {
        XCTAssertNil(SemanticVersion("1.2"))
        XCTAssertNil(SemanticVersion(""))
    }

    func testDescription() {
        XCTAssertEqual(SemanticVersion("2.0.1")?.description, "2.0.1")
    }
}
