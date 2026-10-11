import XCTest
@testable import StatsKit

final class HiddenStatsKitTests: XCTestCase {
    func testIntegers() {
        XCTAssertEqual(Statistics.mean([1, 2, 3, 4]), 2.5)
    }

    func testSmallIntegerTypeDoesNotOverflow() {
        XCTAssertEqual(Statistics.mean([UInt8(250), 250, 250]), 250)
    }

    func testFloatingPoint() {
        XCTAssertEqual(Statistics.mean([0.5, 1.5]), 1.0)
        XCTAssertEqual(Statistics.mean([Float(1), 2]), 1.5)
    }

    func testEmptyArrays() {
        XCTAssertNil(Statistics.mean([Int]()))
        XCTAssertNil(Statistics.mean([Double]()))
    }

    func testLargeIntegersDoNotOverflow() {
        XCTAssertEqual(Statistics.mean([Int.max, Int.max]), Double(Int.max))
    }
}
