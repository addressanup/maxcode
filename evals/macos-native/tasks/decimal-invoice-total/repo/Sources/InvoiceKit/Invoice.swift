import Foundation

public struct LineItem: Sendable {
    public var name: String
    public var unitPrice: Double
    public var quantity: Int

    public init(name: String, unitPrice: Double, quantity: Int) {
        self.name = name
        self.unitPrice = unitPrice
        self.quantity = quantity
    }
}

public enum Invoice {
    public static func total(_ items: [LineItem]) -> Double {
        items.reduce(0) { $0 + $1.unitPrice * Double($1.quantity) }
    }

    public static func formattedTotal(_ items: [LineItem]) -> String {
        String(format: "%.2f", total(items))
    }
}
