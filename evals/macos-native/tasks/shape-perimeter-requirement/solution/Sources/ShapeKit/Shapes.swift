public protocol Shape: Sendable {
    var area: Double { get }
    var perimeter: Double { get }
}

public struct Circle: Shape {
    public var radius: Double

    public init(radius: Double) {
        self.radius = radius
    }

    public var area: Double { .pi * radius * radius }
    public var perimeter: Double { 2 * .pi * radius }
}

public struct Rectangle: Shape {
    public var width: Double
    public var height: Double

    public init(width: Double, height: Double) {
        self.width = width
        self.height = height
    }

    public var area: Double { width * height }
    public var perimeter: Double { 2 * (width + height) }
}

public func totalPerimeter(_ shapes: [any Shape]) -> Double {
    shapes.reduce(0) { $0 + $1.perimeter }
}
