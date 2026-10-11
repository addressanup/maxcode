import XCTest
@testable import StatsKit

final class StatsKitTests: XCTestCase {
    func testEmptyIntegers() {
        XCTAssertNil(Statistics.mean([Int]()))
    }
}
