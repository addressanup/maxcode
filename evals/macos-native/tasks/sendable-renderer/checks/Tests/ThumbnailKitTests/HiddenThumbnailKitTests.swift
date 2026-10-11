import XCTest
@testable import ThumbnailKit

final class HiddenThumbnailKitTests: XCTestCase {
    func testRendererIsSendable() {
        func requireSendable<T: Sendable>(_: T.Type) {}
        requireSendable(ThumbnailRenderer.self)
    }

    func testKeepsInputOrder() async {
        let result = await BatchRenderer.renderAll([10, 20, 30, 40], scale: 1.5)
        XCTAssertEqual(result, [15, 30, 45, 60])
    }

    func testManySizes() async {
        let sizes = Array(1...200)
        let result = await BatchRenderer.renderAll(sizes, scale: 3)
        XCTAssertEqual(result, sizes.map { $0 * 3 })
    }

    func testEmptyInput() async {
        let result = await BatchRenderer.renderAll([], scale: 2)
        XCTAssertEqual(result, [])
    }

    func testHalvesRoundAwayFromZero() {
        XCTAssertEqual(ThumbnailRenderer(scale: 0.5).render(3), 2)
    }
}
