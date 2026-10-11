import XCTest
@testable import CSVKit

final class CSVKitTests: XCTestCase {
    func testPlainFields() {
        XCTAssertEqual(CSVParser.parseLine("a,b,c"), ["a", "b", "c"])
    }

    func testEmptyFields() {
        XCTAssertEqual(CSVParser.parseLine("a,,c,"), ["a", "", "c", ""])
    }
}
