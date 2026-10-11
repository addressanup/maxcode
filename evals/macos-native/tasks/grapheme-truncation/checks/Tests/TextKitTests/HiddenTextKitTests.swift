import XCTest
@testable import TextKit

final class HiddenTextKitTests: XCTestCase {
    func testEmojiIsNotSplit() {
        XCTAssertEqual(TextTruncation.truncate("👍🏽👍🏽👍🏽", limit: 2), "👍🏽…")
    }

    func testCombiningAccentStaysWhole() {
        XCTAssertEqual(TextTruncation.truncate("e\u{301}e\u{301}e\u{301}", limit: 2), "e\u{301}…")
    }

    func testFlagsCountAsOneCharacter() {
        XCTAssertEqual(TextTruncation.truncate("🇩🇪🇫🇷", limit: 2), "🇩🇪🇫🇷")
    }

    func testResultHasExactLimit() {
        XCTAssertEqual(TextTruncation.truncate("abcdef", limit: 4).count, 4)
    }

    func testNonPositiveLimit() {
        XCTAssertEqual(TextTruncation.truncate("abc", limit: 0), "")
        XCTAssertEqual(TextTruncation.truncate("abc", limit: -1), "")
    }
}
