import XCTest
@testable import InvoiceKit

final class HiddenInvoiceKitTests: XCTestCase {
    private func price(_ text: String) -> Decimal {
        Decimal(string: text, locale: Locale(identifier: "en_US_POSIX"))!
    }

    func testExactTotal() {
        let items = [LineItem(name: "a", unitPrice: price("0.10"), quantity: 3)]
        XCTAssertEqual(Invoice.total(items), price("0.30"))
    }

    func testHalfRoundsAwayFromZero() {
        XCTAssertEqual(Invoice.formattedTotal([LineItem(name: "a", unitPrice: price("1.005"), quantity: 1)]), "1.01")
        XCTAssertEqual(Invoice.formattedTotal([LineItem(name: "a", unitPrice: price("2.675"), quantity: 1)]), "2.68")
    }

    func testTwoDigitsWithoutGrouping() {
        let items = [LineItem(name: "a", unitPrice: price("617.25"), quantity: 2)]
        XCTAssertEqual(Invoice.formattedTotal(items), "1234.50")
    }

    func testEmptyInvoice() {
        XCTAssertEqual(Invoice.total([]), 0)
        XCTAssertEqual(Invoice.formattedTotal([]), "0.00")
    }
}
