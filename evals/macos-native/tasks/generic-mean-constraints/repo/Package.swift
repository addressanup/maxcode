// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "StatsKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "StatsKit", targets: ["StatsKit"])],
    targets: [
        .target(name: "StatsKit"),
        .testTarget(name: "StatsKitTests", dependencies: ["StatsKit"]),
    ]
)
