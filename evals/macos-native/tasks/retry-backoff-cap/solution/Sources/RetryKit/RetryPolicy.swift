import Foundation

/// Exponential backoff between retries of a failed request.
public struct RetryPolicy: Sendable {
    public var baseDelay: Double
    public var multiplier: Double
    public var maximumDelay: Double
    public var maximumAttempts: Int

    public init(baseDelay: Double, multiplier: Double = 2, maximumDelay: Double, maximumAttempts: Int) {
        self.baseDelay = baseDelay
        self.multiplier = multiplier
        self.maximumDelay = maximumDelay
        self.maximumAttempts = maximumAttempts
    }

    /// Seconds to wait before retry number `attempt` (1 is the first retry),
    /// or nil when no retry remains.
    public func delay(beforeRetry attempt: Int) -> Double? {
        guard attempt >= 1, attempt <= maximumAttempts else { return nil }
        return min(baseDelay * pow(multiplier, Double(attempt - 1)), maximumDelay)
    }
}
