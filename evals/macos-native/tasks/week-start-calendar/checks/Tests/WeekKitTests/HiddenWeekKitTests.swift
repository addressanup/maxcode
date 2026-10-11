import XCTest
@testable import WeekKit

final class HiddenWeekKitTests: XCTestCase {
    private func date(_ text: String) -> Date {
        ISO8601DateFormatter().date(from: text)!
    }

    private func calendar(_ identifier: Calendar.Identifier, _ zone: String) -> Calendar {
        var calendar = Calendar(identifier: identifier)
        calendar.timeZone = TimeZone(identifier: zone)!
        return calendar
    }

    func testISOWeekStartsMondayInLocalTime() {
        let week = WeekRange.week(containing: date("2026-10-14T15:30:00Z"),
                                  calendar: calendar(.iso8601, "Europe/Berlin"))
        XCTAssertEqual(week.start, date("2026-10-11T22:00:00Z"))
        XCTAssertEqual(week.duration, 7 * 24 * 3600)
    }

    func testWeekAcrossDaylightSavingEnd() {
        let week = WeekRange.week(containing: date("2026-10-21T12:00:00Z"),
                                  calendar: calendar(.iso8601, "Europe/Berlin"))
        XCTAssertEqual(week.start, date("2026-10-18T22:00:00Z"))
        XCTAssertEqual(week.end, date("2026-10-25T23:00:00Z"))
        XCTAssertEqual(week.duration, 169 * 3600)
    }

    func testSundayEndsTheISOWeek() {
        let week = WeekRange.week(containing: date("2026-10-18T09:00:00Z"), calendar: calendar(.iso8601, "UTC"))
        XCTAssertEqual(week.start, date("2026-10-12T00:00:00Z"))
    }

    func testDateIsInsideItsWeek() {
        let moment = date("2026-12-31T23:59:59Z")
        let week = WeekRange.week(containing: moment, calendar: calendar(.iso8601, "Asia/Tokyo"))
        XCTAssertTrue(week.start <= moment && moment < week.end)
    }
}
