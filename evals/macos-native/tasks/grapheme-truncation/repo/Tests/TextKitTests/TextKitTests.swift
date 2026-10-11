import XCTest
@testable import TextKit

final class TextKitTests: XCTestCase {
    func testShortensASCII() {
        XCTAssertEqual(TextTruncation.truncate("hello world", limit: 5), "hell…")
    }

    func testKeepsShortText() {
        XCTAssertEqual(TextTruncation.truncate("hi", limit: 5), "hi")
    }
}
