import XCTest
@testable import Reports

final class HiddenReportsTests: XCTestCase {
    func testEmptyReport() {
        XCTAssertEqual(Report(rows: []).render(), "")
    }

    func testSingleRow() {
        XCTAssertEqual(Report(rows: [("total", 5)]).render(), "total | 5")
    }

    func testAlignsToLongestName() {
        let lines = Report(rows: [("x", 1), ("longer", 2), ("mid", 3)]).render().split(separator: "\n")
        XCTAssertEqual(lines, ["x      | 1", "longer | 2", "mid    | 3"])
    }
}
