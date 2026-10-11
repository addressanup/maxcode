public enum Statistics {
    /// The arithmetic mean of integers, or nil for an empty array.
    public static func mean<Value: BinaryInteger>(_ values: [Value]) -> Double? {
        guard !values.isEmpty else { return nil }
        return values.reduce(0.0) { $0 + Double($1) } / Double(values.count)
    }

    /// The arithmetic mean of floating-point values, or nil for an empty array.
    public static func mean<Value: BinaryFloatingPoint>(_ values: [Value]) -> Double? {
        guard !values.isEmpty else { return nil }
        return values.reduce(0.0) { $0 + Double($1) } / Double(values.count)
    }
}
