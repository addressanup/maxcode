/// Counts requests per endpoint for the whole process.
public actor RequestCounter {
    public static let shared = RequestCounter()
    private var counts: [String: Int] = [:]

    public init() {}

    public func record(_ endpoint: String) -> Int {
        counts[endpoint, default: 0] += 1
        return counts[endpoint, default: 0]
    }

    public func count(for endpoint: String) -> Int {
        counts[endpoint, default: 0]
    }
}
