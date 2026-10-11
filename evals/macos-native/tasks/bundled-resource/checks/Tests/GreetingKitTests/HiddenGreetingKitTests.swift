import XCTest
@testable import GreetingKit

final class HiddenGreetingKitTests: XCTestCase {
    func testKnownLanguages() {
        XCTAssertEqual(Greetings.greeting(for: "de"), "Hallo")
        XCTAssertEqual(Greetings.greeting(for: "es"), "Hola")
        XCTAssertEqual(Greetings.greeting(for: "ja"), "こんにちは")
    }

    func testUnknownLanguage() {
        XCTAssertNil(Greetings.greeting(for: "xx"))
    }
}
