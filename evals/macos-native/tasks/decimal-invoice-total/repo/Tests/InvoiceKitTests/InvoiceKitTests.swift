import XCTest
@testable import InvoiceKit

final class InvoiceKitTests: XCTestCase {
    func testSimpleTotal() {
        let items = [LineItem(name: "pen", unitPrice: 2.5, quantity: 2)]
        XCTAssertEqual(Invoice.formattedTotal(items), "5.00")
    }
}
