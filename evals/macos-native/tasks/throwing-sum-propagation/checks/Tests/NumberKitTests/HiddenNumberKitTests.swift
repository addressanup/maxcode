import XCTest
@testable import NumberKit

final class HiddenNumberKitTests: XCTestCase {
    func testSumsValidInput() throws {
        XCTAssertEqual(try NumberFile.sum("1\n2\n\n  3 \n"), 6)
    }

    func testReportsTheBadLine() {
        XCTAssertThrowsError(try NumberFile.sum("1\n2\nx\n4")) { error in
            XCTAssertEqual(error as? ParseError, .invalidNumber(line: 3))
        }
    }

    func testBlankLinesStillCount() {
        XCTAssertThrowsError(try NumberFile.sum("\n\n7\noops")) { error in
            XCTAssertEqual(error as? ParseError, .invalidNumber(line: 4))
        }
    }

    func testEmptyInput() throws {
        XCTAssertEqual(try NumberFile.sum(""), 0)
    }
}
