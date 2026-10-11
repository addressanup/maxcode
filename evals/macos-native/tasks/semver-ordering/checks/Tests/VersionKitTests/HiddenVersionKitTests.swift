import XCTest
@testable import VersionKit

final class HiddenVersionKitTests: XCTestCase {
    private func version(_ text: String) -> SemanticVersion {
        SemanticVersion(text)!
    }

    func testNumericComponents() {
        XCTAssertLessThan(version("1.9.0"), version("1.10.0"))
        XCTAssertLessThan(version("1.2.3"), version("2.0.0"))
        XCTAssertLessThan(version("0.0.9"), version("0.0.10"))
    }

    func testPrereleaseSortsFirst() {
        XCTAssertLessThan(version("1.0.0-alpha"), version("1.0.0"))
        XCTAssertFalse(version("1.0.0") < version("1.0.0-alpha"))
    }

    func testSpecificationOrder() {
        let ordered = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
                       "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0"].map(version)
        XCTAssertEqual(ordered.reversed().sorted(), ordered)
        XCTAssertEqual([ordered[3], ordered[0], ordered[7], ordered[5]].sorted(),
                       [ordered[0], ordered[3], ordered[5], ordered[7]])
    }

    func testEqualVersionsAreNotLess() {
        XCTAssertFalse(version("1.2.3") < version("1.2.3"))
        XCTAssertFalse(version("1.2.3-rc.1") < version("1.2.3-rc.1"))
    }
}
