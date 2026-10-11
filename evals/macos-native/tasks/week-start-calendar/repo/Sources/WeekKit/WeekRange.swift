import Foundation

public enum WeekRange {
    /// The half-open interval of the week that contains `date`.
    public static func week(containing date: Date, calendar: Calendar) -> DateInterval {
        var gregorian = Calendar(identifier: .gregorian)
        gregorian.timeZone = TimeZone(identifier: "UTC")!
        let weekday = gregorian.component(.weekday, from: date)
        let start = gregorian.date(byAdding: .day, value: 1 - weekday, to: gregorian.startOfDay(for: date))!
        let end = gregorian.date(byAdding: .day, value: 7, to: start)!
        return DateInterval(start: start, end: end)
    }
}
