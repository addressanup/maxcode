import Foundation

public struct ServerConfig: Decodable, Equatable, Sendable {
    public var hostName: String
    public var portNumber: Int
    public var useTLS: Bool
    public var retryLimit: Int

    public init(hostName: String, portNumber: Int, useTLS: Bool, retryLimit: Int = 3) {
        self.hostName = hostName
        self.portNumber = portNumber
        self.useTLS = useTLS
        self.retryLimit = retryLimit
    }
}

public enum ConfigLoader {
    public static func load(_ data: Data) throws -> ServerConfig {
        try JSONDecoder().decode(ServerConfig.self, from: data)
    }
}
