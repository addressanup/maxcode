import XCTest
@testable import MetricsKit

final class MetricsKitTests: XCTestCase {
    func testRecordsCounts() {
        let counter = RequestCounter()
        XCTAssertEqual(counter.record("/a"), 1)
        XCTAssertEqual(counter.record("/a"), 2)
        XCTAssertEqual(counter.count(for: "/b"), 0)
    }
}
