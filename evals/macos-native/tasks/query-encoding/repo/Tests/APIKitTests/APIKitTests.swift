import XCTest
@testable import APIKit

final class APIKitTests: XCTestCase {
    func testSimpleQuery() {
        XCTAssertEqual(SearchURL.make(query: "swift", page: 2)?.absoluteString,
                       "https://api.example.com/search?q=swift&page=2")
    }
}
