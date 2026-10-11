import XCTest
@testable import SearchKit

final class SearchKitTests: XCTestCase {
    func testFindsFirstDuplicate() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 2, in: [1, 2, 2, 2, 3]), 1)
    }

    func testEmptyArray() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 0, in: [Int]()), 0)
    }

    func testValueBelowAll() {
        XCTAssertEqual(SortedSearch.lowerBound(of: 0, in: [1, 2]), 0)
    }
}
