import Foundation

public enum ParseError: Error, Equatable {
    case invalidNumber(line: Int)
}

public enum NumberFile {
    static func parseNumber(_ text: String, line: Int) throws -> Int {
        guard let value = Int(text.trimmingCharacters(in: .whitespaces)) else {
            throw ParseError.invalidNumber(line: line)
        }
        return value
    }

    /// Sums one integer per line, skipping blank lines.
    public static func sum(_ contents: String) throws -> Int {
        var total = 0
        for (index, line) in contents.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
            if line.trimmingCharacters(in: .whitespaces).isEmpty {
                continue
            }
            total += try parseNumber(String(line), line: index + 1)
        }
        return total
    }
}
