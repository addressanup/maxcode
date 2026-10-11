public enum Statistics {
    /// The arithmetic mean, or nil for an empty array.
    public static func mean<Value>(_ values: [Value]) -> Double? {
        guard !values.isEmpty else { return nil }
        let sum = values.reduce(0, +)
        return Double(sum) / Double(values.count)
    }
}
