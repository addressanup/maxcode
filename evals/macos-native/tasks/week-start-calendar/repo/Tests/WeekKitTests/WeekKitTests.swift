import XCTest
@testable import WeekKit

final class WeekKitTests: XCTestCase {
    func testSundayWeekInUTC() {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "UTC")!
        let wednesday = ISO8601DateFormatter().date(from: "2026-10-14T15:30:00Z")!
        let week = WeekRange.week(containing: wednesday, calendar: calendar)
        XCTAssertEqual(week.start, ISO8601DateFormatter().date(from: "2026-10-11T00:00:00Z")!)
        XCTAssertEqual(week.duration, 7 * 24 * 3600)
    }
}
