import XCTest
@testable import SlugKit

final class HiddenSlugKitTests: XCTestCase {
    func testRemovesAccents() {
        XCTAssertEqual(Slug.make("Crème Brûlée"), "creme-brulee")
    }

    func testCollapsesSeparators() {
        XCTAssertEqual(Slug.make("  Hello, World!!  Swift_6 "), "hello-world-swift-6")
    }

    func testOnlyAllowedCharacters() {
        XCTAssertEqual(Slug.make("Ça va? Ünïcödé — 100% ✓"), "ca-va-unicode-100")
    }

    func testNothingLeft() {
        XCTAssertEqual(Slug.make("!!!"), "")
        XCTAssertEqual(Slug.make(""), "")
    }
}
