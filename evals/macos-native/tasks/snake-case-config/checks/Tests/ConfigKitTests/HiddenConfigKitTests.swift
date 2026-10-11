import XCTest
@testable import ConfigKit

final class HiddenConfigKitTests: XCTestCase {
    func testSnakeCaseFile() throws {
        let json = #"{"host_name": "example.org", "port_number": 8443, "use_tls": true, "retry_limit": 5}"#
        XCTAssertEqual(try ConfigLoader.load(Data(json.utf8)),
                       ServerConfig(hostName: "example.org", portNumber: 8443, useTLS: true, retryLimit: 5))
    }

    func testRetryLimitDefaultsToThree() throws {
        let json = #"{"host_name": "a", "port_number": 1, "use_tls": false}"#
        XCTAssertEqual(try ConfigLoader.load(Data(json.utf8)).retryLimit, 3)
    }

    func testMissingRequiredKeyThrows() {
        XCTAssertThrowsError(try ConfigLoader.load(Data(#"{"port_number": 1, "use_tls": false}"#.utf8)))
        XCTAssertThrowsError(try ConfigLoader.load(Data(#"{"host_name": "a", "port_number": 1}"#.utf8)))
    }
}
