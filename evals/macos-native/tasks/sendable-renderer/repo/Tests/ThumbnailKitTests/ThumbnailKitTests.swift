import XCTest
@testable import ThumbnailKit

final class ThumbnailKitTests: XCTestCase {
    func testRendersOneSize() {
        XCTAssertEqual(ThumbnailRenderer(scale: 2).render(4), 8)
    }
}
