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

    private enum CodingKeys: String, CodingKey {
        case hostName = "host_name"
        case portNumber = "port_number"
        case useTLS = "use_tls"
        case retryLimit = "retry_limit"
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        hostName = try container.decode(String.self, forKey: .hostName)
        portNumber = try container.decode(Int.self, forKey: .portNumber)
        useTLS = try container.decode(Bool.self, forKey: .useTLS)
        retryLimit = try container.decodeIfPresent(Int.self, forKey: .retryLimit) ?? 3
    }
}

public enum ConfigLoader {
    public static func load(_ data: Data) throws -> ServerConfig {
        try JSONDecoder().decode(ServerConfig.self, from: data)
    }
}
