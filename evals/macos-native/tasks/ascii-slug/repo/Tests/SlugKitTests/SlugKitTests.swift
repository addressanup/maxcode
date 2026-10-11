import XCTest
@testable import SlugKit

final class SlugKitTests: XCTestCase {
    func testSpacesBecomeHyphens() {
        XCTAssertEqual(Slug.make("Hello World"), "hello-world")
    }
}
