import Foundation

public struct LineItem: Sendable {
    public var name: String
    public var unitPrice: Decimal
    public var quantity: Int

    public init(name: String, unitPrice: Decimal, quantity: Int) {
        self.name = name
        self.unitPrice = unitPrice
        self.quantity = quantity
    }
}

public enum Invoice {
    public static func total(_ items: [LineItem]) -> Decimal {
        items.reduce(Decimal(0)) { $0 + $1.unitPrice * Decimal($1.quantity) }
    }

    public static func formattedTotal(_ items: [LineItem]) -> String {
        var exact = total(items)
        var rounded = Decimal()
        NSDecimalRound(&rounded, &exact, 2, .plain)
        let formatter = NumberFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.numberStyle = .decimal
        formatter.usesGroupingSeparator = false
        formatter.minimumFractionDigits = 2
        formatter.maximumFractionDigits = 2
        formatter.minimumIntegerDigits = 1
        return formatter.string(from: rounded as NSDecimalNumber) ?? "0.00"
    }
}
