import XCTest
@testable import LogKit

final class LogKitTests: XCTestCase {
    func testRejectsEmptyLine() {
        XCTAssertNil(LogParser.parse(""))
    }
}
