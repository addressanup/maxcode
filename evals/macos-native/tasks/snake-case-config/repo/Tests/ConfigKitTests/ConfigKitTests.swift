import XCTest
@testable import ConfigKit

final class ConfigKitTests: XCTestCase {
    func testEmptyObjectThrows() {
        XCTAssertThrowsError(try ConfigLoader.load(Data("{}".utf8)))
    }

    func testDefaultRetryLimit() {
        XCTAssertEqual(ServerConfig(hostName: "a", portNumber: 1, useTLS: false).retryLimit, 3)
    }
}
