import Foundation

public enum WeekRange {
    /// The half-open interval of the week that contains `date`, using the
    /// calendar's first weekday and time zone.
    public static func week(containing date: Date, calendar: Calendar) -> DateInterval {
        calendar.dateInterval(of: .weekOfYear, for: date) ?? DateInterval(start: date, duration: 0)
    }
}
