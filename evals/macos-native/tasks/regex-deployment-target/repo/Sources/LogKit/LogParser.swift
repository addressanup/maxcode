public struct LogEntry: Equatable, Sendable {
    public var level: String
    public var message: String
}

public enum LogParser {
    /// Parses a line such as "[ERROR] Disk full".
    public static func parse(_ line: String) -> LogEntry? {
        guard let match = line.wholeMatch(of: /\[(?<level>[A-Z]+)\] (?<message>.+)/) else { return nil }
        return LogEntry(level: String(match.level), message: String(match.message))
    }
}
