import XCTest
@testable import CacheKit

final class CacheKitTests: XCTestCase {
    func testStoresValues() {
        var cache = LRUCache<String, Int>(capacity: 2)
        cache.set(1, for: "a")
        XCTAssertEqual(cache.value(for: "a"), 1)
        XCTAssertEqual(cache.count, 1)
    }

    func testCountNeverExceedsCapacity() {
        var cache = LRUCache<Int, Int>(capacity: 3)
        for number in 0..<10 {
            cache.set(number, for: number)
        }
        XCTAssertEqual(cache.count, 3)
    }
}
