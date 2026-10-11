import XCTest
@testable import Reports

final class ReportsTests: XCTestCase {
    func testRendersRows() {
        XCTAssertEqual(Report(rows: [("a", 1), ("bbb", 22)]).render(), "a   | 1\nbbb | 22")
    }
}
