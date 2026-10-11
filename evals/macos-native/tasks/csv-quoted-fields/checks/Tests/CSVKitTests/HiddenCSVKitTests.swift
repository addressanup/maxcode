import XCTest
@testable import CSVKit

final class HiddenCSVKitTests: XCTestCase {
    func testQuotedComma() {
        XCTAssertEqual(CSVParser.parseLine("a,\"b,c\",d"), ["a", "b,c", "d"])
    }

    func testEscapedQuotes() {
        XCTAssertEqual(CSVParser.parseLine("\"say \"\"hi\"\"\",x"), ["say \"hi\"", "x"])
    }

    func testQuotedEmptyField() {
        XCTAssertEqual(CSVParser.parseLine("\"\",b"), ["", "b"])
    }

    func testPlainFieldsStillWork() {
        XCTAssertEqual(CSVParser.parseLine("x,,y"), ["x", "", "y"])
    }
}
