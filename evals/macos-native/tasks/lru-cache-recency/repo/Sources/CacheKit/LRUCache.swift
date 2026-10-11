/// A fixed-capacity cache that evicts the least recently used key.
public struct LRUCache<Key: Hashable, Value> {
    public let capacity: Int
    private var values: [Key: Value] = [:]
    /// Keys from least to most recently used.
    private var order: [Key] = []

    public init(capacity: Int) {
        self.capacity = max(1, capacity)
    }

    public var count: Int { values.count }

    public mutating func value(for key: Key) -> Value? {
        values[key]
    }

    public mutating func set(_ value: Value, for key: Key) {
        if values[key] == nil {
            order.append(key)
        }
        values[key] = value
        if values.count > capacity {
            let evicted = order.removeLast()
            values[evicted] = nil
        }
    }
}
