public struct ThumbnailRenderer: Sendable {
    public let scale: Double

    public init(scale: Double) {
        self.scale = scale
    }

    public func render(_ size: Int) -> Int {
        Int((Double(size) * scale).rounded())
    }
}

public enum BatchRenderer {
    /// Renders every size concurrently, keeping the input order.
    public static func renderAll(_ sizes: [Int], scale: Double) async -> [Int] {
        let renderer = ThumbnailRenderer(scale: scale)
        return await withTaskGroup(of: (Int, Int).self) { group in
            for (index, size) in sizes.enumerated() {
                group.addTask { (index, renderer.render(size)) }
            }
            var results = Array(repeating: 0, count: sizes.count)
            for await (index, value) in group {
                results[index] = value
            }
            return results
        }
    }
}
