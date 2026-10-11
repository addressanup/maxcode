import XCTest
@testable import APIKit

final class HiddenAPIKitTests: XCTestCase {
    private func items(_ url: URL?) -> [URLQueryItem] {
        guard let url, let components = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return [] }
        return components.queryItems ?? []
    }

    func testRoundTripsSpecialCharacters() {
        for query in ["swift ui", "c&d=e", "a+b", "100%", "tag#1", "ünïcödé", "a/b?c"] {
            XCTAssertEqual(items(SearchURL.make(query: query, page: 3)),
                           [URLQueryItem(name: "q", value: query), URLQueryItem(name: "page", value: "3")], query)
        }
    }

    func testEncodesSpaceAndPlus() {
        XCTAssertEqual(SearchURL.make(query: "swift ui", page: 1)?.absoluteString,
                       "https://api.example.com/search?q=swift%20ui&page=1")
        XCTAssertEqual(SearchURL.make(query: "a+b", page: 1)?.absoluteString,
                       "https://api.example.com/search?q=a%2Bb&page=1")
    }

    func testKeepsHostAndPath() {
        let url = SearchURL.make(query: "x y", page: 9)
        XCTAssertEqual(url?.scheme, "https")
        XCTAssertEqual(url?.host(), "api.example.com")
        XCTAssertEqual(url?.path(), "/search")
    }
}
