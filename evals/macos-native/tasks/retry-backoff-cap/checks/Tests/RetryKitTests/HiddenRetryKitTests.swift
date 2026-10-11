import XCTest
@testable import RetryKit

final class HiddenRetryKitTests: XCTestCase {
    func testExampleSequence() {
        let policy = RetryPolicy(baseDelay: 0.5, multiplier: 2, maximumDelay: 3, maximumAttempts: 5)
        XCTAssertEqual((1...5).map { policy.delay(beforeRetry: $0) }, [0.5, 1, 2, 3, 3])
        XCTAssertNil(policy.delay(beforeRetry: 6))
    }

    func testAttemptsBelowOne() {
        let policy = RetryPolicy(baseDelay: 1, maximumDelay: 10, maximumAttempts: 3)
        XCTAssertNil(policy.delay(beforeRetry: 0))
        XCTAssertNil(policy.delay(beforeRetry: -1))
    }

    func testLargeAttemptStaysCapped() {
        let policy = RetryPolicy(baseDelay: 1, multiplier: 10, maximumDelay: 30, maximumAttempts: 400)
        XCTAssertEqual(policy.delay(beforeRetry: 400), 30)
    }
}
