import XCTest
@testable import CacheKit

final class HiddenCacheKitTests: XCTestCase {
    func testEvictsLeastRecentlyUsed() {
        var cache = LRUCache<String, Int>(capacity: 2)
        cache.set(1, for: "a")
        cache.set(2, for: "b")
        cache.set(3, for: "c")
        XCTAssertNil(cache.value(for: "a"))
        XCTAssertEqual(cache.value(for: "b"), 2)
        XCTAssertEqual(cache.value(for: "c"), 3)
    }

    func testReadingRefreshesRecency() {
        var cache = LRUCache<String, Int>(capacity: 2)
        cache.set(1, for: "a")
        cache.set(2, for: "b")
        _ = cache.value(for: "a")
        cache.set(3, for: "c")
        XCTAssertEqual(cache.value(for: "a"), 1)
        XCTAssertNil(cache.value(for: "b"))
    }

    func testUpdatingRefreshesRecency() {
        var cache = LRUCache<String, Int>(capacity: 2)
        cache.set(1, for: "a")
        cache.set(2, for: "b")
        cache.set(10, for: "a")
        cache.set(3, for: "c")
        XCTAssertEqual(cache.value(for: "a"), 10)
        XCTAssertNil(cache.value(for: "b"))
        XCTAssertEqual(cache.count, 2)
    }

    func testMissDoesNotChangeOrder() {
        var cache = LRUCache<String, Int>(capacity: 2)
        cache.set(1, for: "a")
        cache.set(2, for: "b")
        XCTAssertNil(cache.value(for: "z"))
        cache.set(3, for: "c")
        XCTAssertNil(cache.value(for: "a"))
    }
}
