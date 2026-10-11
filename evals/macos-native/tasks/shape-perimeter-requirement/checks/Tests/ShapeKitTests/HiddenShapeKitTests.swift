import XCTest
@testable import ShapeKit

final class HiddenShapeKitTests: XCTestCase {
    func testCirclePerimeter() {
        XCTAssertEqual(Circle(radius: 2).perimeter, 4 * .pi, accuracy: 1e-12)
    }

    func testRectanglePerimeter() {
        XCTAssertEqual(Rectangle(width: 3, height: 4).perimeter, 14)
    }

    func testTotalPerimeter() {
        let shapes: [any Shape] = [Circle(radius: 1), Rectangle(width: 1, height: 1)]
        XCTAssertEqual(totalPerimeter(shapes), 2 * .pi + 4, accuracy: 1e-12)
    }

    func testRequirementStaysOnProtocol() {
        func perimeter<S: Shape>(of shape: S) -> Double { shape.perimeter }
        XCTAssertEqual(perimeter(of: Rectangle(width: 1, height: 2)), 6)
    }
}
