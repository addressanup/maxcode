import XCTest
@testable import MetricsKit

final class HiddenMetricsKitTests: XCTestCase {
    func testIsAnActor() {
        func requireActor<T: Actor>(_: T.Type) {}
        requireActor(RequestCounter.self)
    }

    func testConcurrentRecordsAreNotLost() async {
        let counter = RequestCounter()
        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<1000 {
                group.addTask { _ = await counter.record("/a") }
            }
        }
        let total = await counter.count(for: "/a")
        XCTAssertEqual(total, 1000)
    }

    func testSharedInstanceIsReused() async {
        let first = await RequestCounter.shared.record("/shared")
        let second = await RequestCounter.shared.record("/shared")
        XCTAssertEqual(second, first + 1)
    }
}
