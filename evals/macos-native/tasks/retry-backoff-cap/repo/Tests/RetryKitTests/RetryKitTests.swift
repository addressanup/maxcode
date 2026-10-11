import XCTest
@testable import RetryKit

final class RetryKitTests: XCTestCase {
    func testNoRetryAfterLimit() {
        let policy = RetryPolicy(baseDelay: 1, maximumDelay: 10, maximumAttempts: 5)
        XCTAssertNil(policy.delay(beforeRetry: 6))
    }

    func testConstantMultiplier() {
        let policy = RetryPolicy(baseDelay: 1, multiplier: 1, maximumDelay: 10, maximumAttempts: 3)
        XCTAssertEqual(policy.delay(beforeRetry: 2), 1)
    }
}
