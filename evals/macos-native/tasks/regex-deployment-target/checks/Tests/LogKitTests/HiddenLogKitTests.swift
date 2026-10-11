import XCTest
@testable import LogKit

final class HiddenLogKitTests: XCTestCase {
    func testParsesLevelAndMessage() {
        XCTAssertEqual(LogParser.parse("[ERROR] Disk full"), LogEntry(level: "ERROR", message: "Disk full"))
        XCTAssertEqual(LogParser.parse("[INFO] Started in 2 s"), LogEntry(level: "INFO", message: "Started in 2 s"))
    }

    func testRejectsOtherLines() {
        XCTAssertNil(LogParser.parse("ERROR Disk full"))
        XCTAssertNil(LogParser.parse("[error] lower case"))
        XCTAssertNil(LogParser.parse("[WARN]"))
    }
}
