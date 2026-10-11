import XCTest
@testable import ShapeKit

final class ShapeKitTests: XCTestCase {
    func testAreas() {
        XCTAssertEqual(Circle(radius: 1).area, .pi, accuracy: 1e-12)
        XCTAssertEqual(Rectangle(width: 2, height: 3).area, 6)
    }
}
