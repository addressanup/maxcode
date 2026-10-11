import XCTest
@testable import GreetingKit

final class GreetingKitTests: XCTestCase {
    func testEnglish() {
        XCTAssertEqual(Greetings.greeting(for: "en"), "Hello")
    }
}
