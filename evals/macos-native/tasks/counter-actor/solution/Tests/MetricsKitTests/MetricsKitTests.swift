import XCTest
@testable import MetricsKit

final class MetricsKitTests: XCTestCase {
    func testRecordsCounts() async {
        let counter = RequestCounter()
        let first = await counter.record("/a")
        let second = await counter.record("/a")
        let other = await counter.count(for: "/b")
        XCTAssertEqual(first, 1)
        XCTAssertEqual(second, 2)
        XCTAssertEqual(other, 0)
    }
}
