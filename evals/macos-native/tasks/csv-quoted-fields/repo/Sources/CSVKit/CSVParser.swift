/// Parses comma-separated values.
public enum CSVParser {
    /// Splits one line into its fields.
    public static func parseLine(_ line: String) -> [String] {
        line.split(separator: ",", omittingEmptySubsequences: false).map(String.init)
    }
}
