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
        guard let value = values[key] else { return nil }
        markUsed(key)
        return value
    }

    public mutating func set(_ value: Value, for key: Key) {
        if values.updateValue(value, forKey: key) == nil {
            order.append(key)
        } else {
            markUsed(key)
        }
        if values.count > capacity {
            let evicted = order.removeFirst()
            values[evicted] = nil
        }
    }

    private mutating func markUsed(_ key: Key) {
        if let index = order.firstIndex(of: key) {
            order.remove(at: index)
            order.append(key)
        }
    }
}
