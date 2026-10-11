import XCTest
@testable import NumberKit

final class NumberKitTests: XCTestCase {
    func testParsesOneNumber() throws {
        XCTAssertEqual(try NumberFile.parseNumber(" 42 ", line: 1), 42)
    }
}
