// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "ConfigKit",
    platforms: [.macOS(.v14)],
    products: [.library(name: "ConfigKit", targets: ["ConfigKit"])],
    targets: [
        .target(name: "ConfigKit"),
        .testTarget(name: "ConfigKitTests", dependencies: ["ConfigKit"]),
    ]
)
