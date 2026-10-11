import Formatting

public struct Report: Sendable {
    public var rows: [(name: String, value: Int)]

    public init(rows: [(name: String, value: Int)]) {
        self.rows = rows
    }

    public func render() -> String {
        let width = rows.map(\.name.count).max() ?? 0
        return rows.map { padded($0.name, to: width) + " | " + String($0.value) }.joined(separator: "\n")
    }
}
