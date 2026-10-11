import XCTest
@testable import SearchKit

final class HiddenSearchKitTests: XCTestCase {
    func testValueAboveAll() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 5, in: [1, 2, 3]), 3)
    }

    func testValueBetweenElements() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 2, in: [1, 3, 5]), 1)
        XCTAssertEqual(SortedSearch.lowerBound(of: 4, in: [1, 3, 5]), 2)
    }

    func testSingleElement() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 1, in: [1]), 0)
        XCTAssertEqual(SortedSearch.lowerBound(of: 2, in: [1]), 1)
    }

    func testMatchesLinearScan() {
        let elements = [1, 1, 2, 4, 4, 4, 7, 9, 9, 12]
        for value in -1...13 {
            let expected = elements.firstIndex { $0 >= value } ?? elements.count
            XCTAssertEqual(SortedSearch.lowerBound(of: value, in: elements), expected, "value \(value)")
        }
    }

    func testStrings() {
        XCTAssertEqual(SortedSearch.lowerBound(of: "kiwi", in: ["apple", "fig", "lime", "pear"]), 2)
    }
}
